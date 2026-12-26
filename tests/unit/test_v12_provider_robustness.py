"""P0 provider robustness: Retry-After parsing, cooldowns, and eval classification."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from forge.config import ForgeConfig
from forge.errors import ProviderError, is_provider_unavailable
from forge.eval.runner import run_eval_suite
from forge.gateway.base import (
    classify_provider_error,
    parse_retry_after,
    parse_token_limit_from_413,
)
from forge.gateway.cooldown import ProviderCooldown
from forge.gateway.groq import GroqProvider
from forge.gateway.openrouter import OpenRouterProvider
from forge.gateway.router import ModelGateway
from forge.types import Message, VerdictStatus
from forge.verify.runner import looks_like_verification_command


def _ok_response(text: str = "ok", provider: str = "groq") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "model": "m",
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        },
        request=httpx.Request("POST", f"https://{provider}.invalid/chat/completions"),
    )


def test_parse_retry_after_header_and_body_hints() -> None:
    req = httpx.Request("POST", "https://api.invalid/chat/completions")
    assert (
        parse_retry_after(httpx.Response(429, headers={"Retry-After": "12.5"}, request=req)) == 12.5
    )
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    parsed = parse_retry_after(httpx.Response(429, headers={"Retry-After": future}, request=req))
    assert parsed is not None and 25.0 <= parsed <= 31.0
    groq_body = (
        '{"error":{"message":"Rate limit reached, Please try again in 16.2s. '
        'Need more tokens? Upgrade to Dev Tier today."}}'
    )
    assert parse_retry_after(httpx.Response(429, text=groq_body, request=req)) == 16.2
    gemini_body = '{"error":{"message":"Resource exhausted","status":"RESOURCE_EXHAUSTED"},"retryDelay":"17s"}'
    assert parse_retry_after(httpx.Response(429, text=gemini_body, request=req)) == 17.0
    assert parse_retry_after(httpx.Response(500, text="internal error", request=req)) is None


def test_classify_provider_error() -> None:
    assert classify_provider_error(429, "quota exceeded") == "quota"
    assert classify_provider_error(429, "Rate limit exceeded: free-models-per-day") == "quota"
    assert classify_provider_error(429, "Rate limit reached on tokens per day (TPD)") == "quota"
    assert classify_provider_error(413, "Request too large Limit 8000") == "request_too_large"
    assert parse_token_limit_from_413("on TPM: Limit 8000, Requested 13178") == 8000
    assert parse_token_limit_from_413("no numeric limit here") is None
    assert classify_provider_error(429, "rate limit reached") == "rate_limit"
    assert classify_provider_error(404, "model not found for account") == "model_not_found"
    assert classify_provider_error(401, "unauthorized") == "auth"
    assert classify_provider_error(503, "unavailable") == "server_error"


def test_router_shrinks_prompt_on_413_without_mutating_fallback() -> None:
    import json

    seen_lens: list[tuple[str, int]] = []

    def groq_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_len = len(body["messages"][-1]["content"])
        seen_lens.append(("groq", user_len))
        if user_len > 20000:
            return httpx.Response(
                413,
                text=(
                    '{"error":{"message":"Request too large for model `openai/gpt-oss-120b` '
                    'on tokens per minute (TPM): Limit 8000, Requested 13178."}}'
                ),
                request=request,
            )
        return _ok_response("shrunk-ok", provider="groq")

    groq = GroqProvider(
        api_key="k1", client=httpx.Client(transport=httpx.MockTransport(groq_handler))
    )
    gw = ModelGateway({"groq": groq}, provider_order=("groq",), max_retries=0)
    big_msg = "HEAD_INFO " + ("x" * 35000) + " TAIL_ERROR"
    resp, _ = gw.complete_with_tools(
        [Message(role="system", content="sys"), Message(role="user", content=big_msg)],
        [],
    )
    assert resp.text == "shrunk-ok"
    assert len(seen_lens) == 2
    assert seen_lens[0][1] > 35000
    assert seen_lens[1][1] < 20000
    gw.close()


def test_router_honors_retry_after_and_caps_backoff() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "60"},
                text="rate limited",
                request=request,
            )
        return _ok_response("recovered")

    groq = GroqProvider(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    gw = ModelGateway(
        {"groq": groq},
        provider_order=("groq",),
        max_retries=2,
        max_backoff_seconds=20.0,
        sleep_fn=sleeps.append,
    )
    resp = gw.complete([Message(role="user", content="hi")])
    assert resp.text == "recovered"
    assert len(sleeps) == 1
    assert 20.0 <= sleeps[0] <= 20.3  # capped plus small jitter


def test_router_falls_back_on_429_and_applies_provider_cooldown() -> None:
    groq_calls = 0
    or_calls = 0

    def groq_handler(request: httpx.Request) -> httpx.Response:
        nonlocal groq_calls
        groq_calls += 1
        return httpx.Response(
            429,
            text='{"error":{"message":"try again in 16.2s"}}',
            request=request,
        )

    def or_handler(request: httpx.Request) -> httpx.Response:
        nonlocal or_calls
        or_calls += 1
        return _ok_response("from-fallback", provider="openrouter")

    groq = GroqProvider(
        api_key="k1", client=httpx.Client(transport=httpx.MockTransport(groq_handler))
    )
    openrouter = OpenRouterProvider(
        api_key="k2", client=httpx.Client(transport=httpx.MockTransport(or_handler))
    )
    cooldown = ProviderCooldown()
    gw = ModelGateway(
        {"groq": groq, "openrouter": openrouter},
        provider_order=("groq", "openrouter"),
        max_retries=2,
        sleep_fn=lambda _: None,
        cooldown=cooldown,
    )

    first = gw.complete([Message(role="user", content="hi")])
    assert first.provider == "openrouter"
    assert groq_calls == 2  # one retry on 429, then fallback
    assert cooldown.is_cooling("groq")

    before = groq_calls
    second = gw.complete([Message(role="user", content="again")])
    assert second.provider == "openrouter"
    assert groq_calls == before  # cooled-down provider skipped entirely


def test_model_specific_404_cooldown_does_not_block_other_models() -> None:
    cooldown = ProviderCooldown()
    cooldown.mark("groq", model="bad-model", seconds=120.0, reason="model_not_found")
    assert cooldown.is_cooling("groq", "bad-model")
    assert not cooldown.is_cooling("groq", "good-model")
    assert "groq:bad-model" in cooldown.snapshot()


def test_model_suggested_verify_command_must_be_a_real_check() -> None:
    assert looks_like_verification_command("python -m pytest -q")
    assert looks_like_verification_command("mypy src")
    assert looks_like_verification_command("npm test")
    assert not looks_like_verification_command("cat greeter.py")
    assert not looks_like_verification_command("Get-Content greeter.py")
    assert not looks_like_verification_command("echo ok")


def test_provider_unavailable_classification() -> None:
    assert is_provider_unavailable(ProviderError("groq returned HTTP 429", provider="groq"))
    assert is_provider_unavailable(ProviderError("All configured providers failed: ..."))
    assert not is_provider_unavailable(ValueError("bad patch"))
    assert not is_provider_unavailable(None)


class _FakeVerdict(BaseModel):
    status: VerdictStatus = VerdictStatus.VERIFIED_PASS
    reason: str = ""
    wall_time_seconds: float = 1.0
    repairs_used: int = 0
    total_tokens: int = 10
    cost_usd: float | None = None
    provider_unavailable: bool = False


class _FakeRunner:
    outcomes: list[Any] = []

    def __init__(self, **kwargs: Any) -> None:
        del kwargs

    def run(self, *args: Any, **kwargs: Any) -> _FakeVerdict:
        del args, kwargs
        outcome = _FakeRunner.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self) -> None:
        return


def test_eval_retries_only_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixture = tmp_path / "repo_fixture"
    fixture.mkdir()
    (fixture / "app.py").write_text("x = 1\n", encoding="utf-8")
    suite = tmp_path / "task.yaml"
    suite.write_text(
        "id: sample_task\nrepo_fixture: repo_fixture\ntask: fix it\nverify_command: python -m pytest -q\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("forge.eval.runner.AgentRunner", _FakeRunner)
    config = ForgeConfig(eval_provider_error_retries=2)

    _FakeRunner.outcomes = [
        ProviderError("All configured providers failed: groq HTTP 429", provider="router"),
        _FakeVerdict(status=VerdictStatus.VERIFIED_PASS),
    ]
    report = run_eval_suite(suite, base_config=config, base_dir=tmp_path, keep_traces=False)
    assert report.passed == 1
    assert report.provider_unavailable == 0
    assert report.results[0].provider_retries == 1

    # A real task failure is never retried.
    _FakeRunner.outcomes = [
        _FakeVerdict(status=VerdictStatus.FAILED, reason="Verification failed: 1 failed")
    ]
    report = run_eval_suite(suite, base_config=config, base_dir=tmp_path, keep_traces=False)
    assert report.failed == 1
    assert report.provider_unavailable == 0
    assert report.results[0].provider_retries == 0
    assert report.results[0].failure_category == "task"

    # Exhausted provider outage is classified as provider_unavailable, not task failure.
    _FakeRunner.outcomes = [
        ProviderError("All configured providers failed: 429", provider="router"),
        ProviderError("All configured providers failed: 429", provider="router"),
        ProviderError("All configured providers failed: 429", provider="router"),
    ]
    report = run_eval_suite(suite, base_config=config, base_dir=tmp_path, keep_traces=False)
    assert report.failed == 1
    assert report.provider_unavailable == 1
    assert report.results[0].provider_retries == 2
    assert report.results[0].failure_category == "provider_unavailable"
