"""Unit tests for model gateway retry, fallback, and budget choke point (mocked HTTP)."""

from __future__ import annotations

import httpx
import pytest

from forge.errors import BudgetExceededError, ProviderError
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.gateway.groq import GroqProvider
from forge.gateway.openrouter import OpenRouterProvider
from forge.gateway.router import ModelGateway
from forge.types import Message


def test_gateway_retries_transient_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "llama-3.3-70b-versatile",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    groq = GroqProvider(api_key="test_key_placeholder", client=client)
    sleeps: list[float] = []
    gw = ModelGateway(
        {"groq": groq}, provider_order=("groq",), max_retries=2, sleep_fn=sleeps.append
    )

    resp = gw.complete([Message(role="user", content="hi")])
    assert resp.text == "ok"
    assert attempts == 2
    assert len(sleeps) == 1
    assert resp.cost_usd is None  # never fabricated


def test_gateway_does_not_retry_401_and_falls_back() -> None:
    groq_calls = 0
    or_calls = 0

    def groq_handler(request: httpx.Request) -> httpx.Response:
        nonlocal groq_calls
        groq_calls += 1
        return httpx.Response(401, text="unauthorized")

    def or_handler(request: httpx.Request) -> httpx.Response:
        nonlocal or_calls
        or_calls += 1
        return httpx.Response(
            200,
            json={
                "id": "or-1",
                "model": "meta-llama/llama-3.3-70b-instruct:free",
                "choices": [{"message": {"content": "from-fallback"}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
            },
        )

    groq = GroqProvider(
        api_key="bad_key", client=httpx.Client(transport=httpx.MockTransport(groq_handler))
    )
    openrouter = OpenRouterProvider(
        api_key="ok_key", client=httpx.Client(transport=httpx.MockTransport(or_handler))
    )
    gw = ModelGateway(
        {"groq": groq, "openrouter": openrouter},
        provider_order=("groq", "openrouter"),
        max_retries=2,
        sleep_fn=lambda _: None,
    )

    resp = gw.complete([Message(role="user", content="hello")])
    assert resp.provider == "openrouter"
    assert resp.text == "from-fallback"
    assert groq_calls == 1  # no retry on 401
    assert or_calls == 1


def test_gateway_budget_choke_point_blocks_before_http() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    groq = GroqProvider(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    guard = BudgetGuard(
        "s1",
        BudgetLimits(
            max_steps=10,
            max_repairs=2,
            max_wall_time_seconds=60,
            max_tokens_per_run=5,
            max_prompt_tokens=5,
            max_completion_tokens=5,
            max_cost_usd=0.0,
        ),
    )
    gw = ModelGateway({"groq": groq}, provider_order=("groq",), budget_guard=guard)

    with pytest.raises(BudgetExceededError):
        gw.complete([Message(role="user", content="this message exceeds five estimated tokens")])
    assert not called


def test_gateway_all_failed_raises_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    groq = GroqProvider(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    gw = ModelGateway(
        {"groq": groq}, provider_order=("groq",), max_retries=2, sleep_fn=lambda _: None
    )
    with pytest.raises(ProviderError):
        gw.complete([Message(role="user", content="hi")])


def test_gateway_fallback_uses_fallback_provider_default_model() -> None:
    seen_models: dict[str, str] = {}

    def groq_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        seen_models["groq"] = body["model"]
        return httpx.Response(429, text="rate limited")

    def or_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        seen_models["openrouter"] = body["model"]
        return httpx.Response(
            200,
            json={
                "id": "or-2",
                "model": body["model"],
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    groq = GroqProvider(
        api_key="k1", client=httpx.Client(transport=httpx.MockTransport(groq_handler))
    )
    openrouter = OpenRouterProvider(
        api_key="k2", client=httpx.Client(transport=httpx.MockTransport(or_handler))
    )
    gw = ModelGateway(
        {"groq": groq, "openrouter": openrouter},
        provider_order=("groq", "openrouter"),
        default_model="llama-3.3-70b-versatile",
        max_retries=0,
        sleep_fn=lambda _: None,
    )
    resp = gw.complete([Message(role="user", content="hi")])
    assert resp.provider == "openrouter"
    assert seen_models["groq"] == "llama-3.3-70b-versatile"
    assert seen_models["openrouter"] == openrouter.default_model
    assert seen_models["openrouter"] != "llama-3.3-70b-versatile"


def test_gateway_strips_provider_slash_prefix() -> None:
    seen_models: dict[str, str] = {}

    def groq_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        seen_models["groq"] = body["model"]
        return httpx.Response(404, text="model not found")

    def or_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        seen_models["openrouter"] = body["model"]
        return httpx.Response(
            200,
            json={
                "id": "or-3",
                "model": body["model"],
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    groq = GroqProvider(
        api_key="k1", client=httpx.Client(transport=httpx.MockTransport(groq_handler))
    )
    openrouter = OpenRouterProvider(
        api_key="k2", client=httpx.Client(transport=httpx.MockTransport(or_handler))
    )
    gw = ModelGateway(
        {"groq": groq, "openrouter": openrouter},
        provider_order=("groq", "openrouter"),
        default_model="groq/openai/gpt-oss-120b",
        max_retries=0,
        sleep_fn=lambda _: None,
    )
    resp = gw.complete([Message(role="user", content="hi")])
    assert resp.provider == "openrouter"
    assert seen_models["groq"] == "openai/gpt-oss-120b"
    assert seen_models["openrouter"] == openrouter.default_model
