"""OpenRouter provider adapter (OpenAI-compatible chat completions API)."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import ModelProvider, count_tokens_estimate
from forge.gateway.native_tools import (
    complete_openai_with_tools,
    stream_openai_provider_with_tools,
)
from forge.gateway.sse import stream_openai_compatible
from forge.gateway.tools import ToolCall
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterProvider(ModelProvider):
    name = "openrouter"
    default_model = "nvidia/nemotron-3.5-lightning:free"
    fast_model = "nvidia/nemotron-3.5-lightning:free"

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = OPENROUTER_BASE_URL,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(client=client)
        self._api_key = (api_key or "").strip()
        self._base_url = base_url.rstrip("/")

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(
                "OPENROUTER_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OPENROUTER_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        payload = {
            "model": chosen_model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": "forge-agent",
        }

        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(
                f"{self._base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=timeout_seconds,
            )
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise ProviderError(
                f"openrouter request failed: {redact_text(str(exc))}",
                provider=self.name,
                retryable=True,
            ) from exc
        finally:
            if should_close:
                client.close()

        latency_ms = int((time.perf_counter() - start) * 1000)
        if resp.status_code >= 400:
            self._raise_http_error(resp)

        try:
            data = resp.json()
            text = str(data["choices"][0]["message"].get("content") or "")
        except Exception as exc:
            raise ProviderError(
                f"openrouter returned malformed response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or 0)
        raw_cost = usage.get("cost")
        cost_usd = (
            float(raw_cost)
            if (
                not isinstance(raw_cost, bool)
                and isinstance(raw_cost, int | float)
                and raw_cost >= 0
            )
            else None
        )

        estimated = False
        if total_tokens == 0:
            prompt_tokens = count_tokens_estimate(
                "\n".join(m.content for m in messages), chosen_model
            )
            completion_tokens = count_tokens_estimate(text, chosen_model)
            total_tokens = prompt_tokens + completion_tokens
            estimated = True

        return ModelResponse(
            text=text,
            provider=self.name,
            model=str(data.get("model") or chosen_model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            raw_id=str(data["id"]) if data.get("id") else None,
            tokens_estimated=estimated,
        )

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
        if not self.is_configured():
            raise ProviderError(
                "OPENROUTER_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OPENROUTER_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        payload = {
            "model": chosen_model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": "forge-agent",
        }
        client, _ = self._get_client(timeout_seconds)
        return stream_openai_compatible(
            provider_name=self.name,
            url=f"{self._base_url}/chat/completions",
            headers=headers,
            payload=payload,
            messages=list(messages),
            chosen_model=chosen_model,
            timeout_seconds=timeout_seconds,
            on_delta=on_delta,
            client=client,
            raise_http_error=self._raise_http_error,
        )

    def complete_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        if not self.is_configured():
            raise ProviderError(
                "OPENROUTER_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OPENROUTER_API_KEY in .env or environment.",
            )
        client, _ = self._get_client(timeout_seconds)
        return complete_openai_with_tools(
            provider_name=self.name,
            api_key=self._api_key,
            base_url=self._base_url,
            messages=messages,
            tool_specs=tool_specs,
            model=model or self.default_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            client=client,
            raise_http_error=self._raise_http_error,
            extra_headers={"X-Title": "forge-agent"},
        )

    def complete_stream_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        on_delta: Callable[[str], None] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        if not self.is_configured():
            raise ProviderError(
                "OPENROUTER_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OPENROUTER_API_KEY in .env or environment.",
            )
        client, _ = self._get_client(timeout_seconds)
        return stream_openai_provider_with_tools(
            provider_name=self.name,
            api_key=self._api_key,
            base_url=self._base_url,
            messages=messages,
            tool_specs=tool_specs,
            model=model or self.default_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            on_delta=on_delta,
            client=client,
            raise_http_error=self._raise_http_error,
            extra_headers={"X-Title": "forge-agent"},
        )

    def healthcheck(self, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "missing OPENROUTER_API_KEY"
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.get(
                f"{self._base_url}/models",
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=timeout_seconds,
            )
            if resp.status_code == 200:
                return True, "reachable"
            return False, f"HTTP {resp.status_code}"
        except Exception as exc:
            return False, redact_text(str(exc))[:120]
        finally:
            if should_close:
                client.close()
