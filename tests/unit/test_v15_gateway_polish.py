"""Unit tests for Phase 4: tokenizer, Anthropic prompt caching, SSE tool deltas, retry dedup."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.anthropic import AnthropicProvider
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.gateway.tokenizer import count_tokens, reset_tokenizer_cache
from forge.types import Message, ModelResponse


def test_tokenizer_stdlib_fallback_estimates_honestly(monkeypatch: Any) -> None:
    reset_tokenizer_cache()
    import importlib

    real_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> Any:
        if name == "tiktoken":
            raise ImportError("not installed")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    assert count_tokens("") == (0, False)
    count, estimated = count_tokens("def compute_tax(amount: float) -> float: return amount * 0.1")
    assert count > 0
    assert estimated is True
    reset_tokenizer_cache()


def test_anthropic_prompt_caching_and_streaming_tool_deltas() -> None:
    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        sse_events = [
            {"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 42}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Checking file."},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_9", "name": "read_file"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"path": '},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '"app.py"}'},
            },
            {"type": "message_delta", "usage": {"output_tokens": 18}},
            {"type": "message_stop"},
        ]
        stream_body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=stream_body.encode("utf-8"),
        )

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    prov = AnthropicProvider(api_key="test-key", client=client, enable_prompt_caching=True)
    deltas: list[str] = []
    resp, calls = prov.complete_stream_with_tools(
        [
            Message(role="system", content="You are Forge."),
            Message(role="user", content="Read app.py"),
        ],
        [{"name": "read_file", "description": "Read", "input_schema": {"type": "object"}}],
        on_delta=deltas.append,
    )
    assert captured_payloads[0]["system"] == [
        {"type": "text", "text": "You are Forge.", "cache_control": {"type": "ephemeral"}}
    ]
    assert "".join(deltas) == "Checking file."
    assert resp.text == "Checking file."
    assert resp.total_tokens == 60
    assert len(calls) == 1
    assert calls[0].id == "toolu_9"
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "app.py"}


class _FlakyStreamProvider(ModelProvider):
    name = "flaky"
    default_model = "flaky-1"

    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    def is_configured(self) -> bool:
        return True

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        raise NotImplementedError

    def complete_stream(
        self,
        messages: Sequence[Message],
        *,
        on_delta: Callable[[str], None] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        self.attempts += 1
        if self.attempts == 1:
            if on_delta is not None:
                on_delta("partial-bad-")
            raise ProviderError("connection reset", provider=self.name, retryable=True)
        if on_delta is not None:
            on_delta("clean-final")
        return ModelResponse(
            text="clean-final",
            provider=self.name,
            model=self.default_model,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            cost_usd=None,
            latency_ms=10,
        )


def test_router_stream_retry_deduplicates_partial_deltas() -> None:
    # With on_reset callback: resets buffer and streams clean retry output.
    prov = _FlakyStreamProvider()
    gw = ModelGateway(
        {"flaky": prov},
        provider_order=("flaky",),
        max_retries=1,
        sleep_fn=lambda _: None,
    )
    buf: list[str] = []
    resets = 0

    def _reset() -> None:
        nonlocal resets
        resets += 1
        buf.clear()

    resp = gw.complete_stream(
        [Message(role="user", content="hi")],
        on_delta=buf.append,
        on_reset=_reset,
    )
    assert resp.text == "clean-final"
    assert resets == 1
    assert "".join(buf) == "clean-final"

    # Without on_reset callback: suppresses duplicate partial text on retry.
    prov2 = _FlakyStreamProvider()
    gw2 = ModelGateway(
        {"flaky": prov2},
        provider_order=("flaky",),
        max_retries=1,
        sleep_fn=lambda _: None,
    )
    buf2: list[str] = []
    resp2 = gw2.complete_stream([Message(role="user", content="hi")], on_delta=buf2.append)
    assert resp2.text == "clean-final"
    assert "".join(buf2) == "partial-bad-"


def test_format_cost_display_never_fabricates_billed_cost() -> None:
    from forge.gateway.pricing import format_cost_display

    assert "provider-reported" in format_cost_display(0.0123, model="gpt-4o-mini")
    est = format_cost_display(None, model="gpt-4o-mini", prompt_tokens=1000, completion_tokens=500)
    assert "estimated" in est and "not billed" in est
    assert format_cost_display(None, model="unknown-free-model") == "not measured"
