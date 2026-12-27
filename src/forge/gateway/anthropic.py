"""Anthropic Messages API provider adapter (with SSE token streaming)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import ModelProvider, count_tokens_estimate
from forge.gateway.native_tools import complete_anthropic_with_tools, stream_anthropic_with_tools
from forge.gateway.tools import ToolCall
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


class AnthropicProvider(ModelProvider):
    name = "anthropic"
    default_model = "claude-3-5-sonnet-latest"
    fast_model = "claude-3-5-haiku-latest"

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = ANTHROPIC_BASE_URL,
        client: httpx.Client | None = None,
        enable_prompt_caching: bool = False,
    ) -> None:
        super().__init__(client=client)
        self._api_key = (api_key or "").strip()
        self._base_url = base_url.rstrip("/")
        self._enable_prompt_caching = enable_prompt_caching

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    def _payload(
        self,
        messages: Sequence[Message],
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        stream: bool = False,
    ) -> dict[str, Any]:
        system_parts: list[str] = []
        convo: list[dict[str, str]] = []
        for m in messages:
            if m.role == "system":
                system_parts.append(m.content)
            else:
                role = "assistant" if m.role == "assistant" else "user"
                if convo and convo[-1]["role"] == role:
                    convo[-1]["content"] = f"{convo[-1]['content']}\n\n{m.content}"
                else:
                    convo.append({"role": role, "content": m.content})
        if not convo:
            convo.append({"role": "user", "content": ""})
        elif convo[0]["role"] != "user":
            convo.insert(0, {"role": "user", "content": ""})
        body: dict[str, Any] = {
            "model": model,
            "messages": convo,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system_parts:
            sys_text = "\n\n".join(system_parts)
            body["system"] = (
                [{"type": "text", "text": sys_text, "cache_control": {"type": "ephemeral"}}]
                if self._enable_prompt_caching
                else sys_text
            )
        if stream:
            body["stream"] = True
        return body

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
                "ANTHROPIC_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set ANTHROPIC_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        payload = self._payload(
            messages, model=chosen_model, temperature=temperature, max_tokens=max_tokens
        )
        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(
                f"{self._base_url}/messages",
                headers=self._headers(),
                json=payload,
                timeout=timeout_seconds,
            )
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise ProviderError(
                f"anthropic request failed: {redact_text(str(exc))}",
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
            blocks = data["content"]
            text = "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))
        except Exception as exc:
            raise ProviderError(
                f"anthropic returned malformed response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        usage = data.get("usage") or {}
        prompt_tokens = (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
        )
        completion_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = prompt_tokens + completion_tokens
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
            cost_usd=None,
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
                "ANTHROPIC_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set ANTHROPIC_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        payload = self._payload(
            messages,
            model=chosen_model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )
        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        chunks: list[str] = []
        model_used = chosen_model
        raw_id: str | None = None
        prompt_tokens = 0
        completion_tokens = 0
        try:
            with client.stream(
                "POST",
                f"{self._base_url}/messages",
                headers=self._headers(),
                json=payload,
                timeout=timeout_seconds,
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._raise_http_error(resp)
                for line in resp.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    etype = event.get("type")
                    if etype == "error":
                        err_info = event.get("error") or {}
                        err_msg = (
                            err_info.get("message") if isinstance(err_info, dict) else str(err_info)
                        )
                        raise ProviderError(
                            f"anthropic mid-stream error: {redact_text(str(err_msg))}",
                            provider=self.name,
                            retryable=True,
                        )
                    if etype == "message_start":
                        msg = event.get("message") or {}
                        if msg.get("id"):
                            raw_id = str(msg["id"])
                        if msg.get("model"):
                            model_used = str(msg["model"])
                        usage = msg.get("usage") or {}
                        prompt_tokens = (
                            int(usage.get("input_tokens") or 0)
                            + int(usage.get("cache_creation_input_tokens") or 0)
                            + int(usage.get("cache_read_input_tokens") or 0)
                        ) or prompt_tokens
                    elif etype == "content_block_delta":
                        delta = event.get("delta") or {}
                        piece = delta.get("text")
                        if isinstance(piece, str) and piece:
                            chunks.append(piece)
                            if on_delta is not None:
                                on_delta(piece)
                    elif etype == "message_delta":
                        usage = event.get("usage") or {}
                        completion_tokens = int(usage.get("output_tokens") or completion_tokens)
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise ProviderError(
                f"anthropic streaming request failed: {redact_text(str(exc))}",
                provider=self.name,
                retryable=True,
            ) from exc
        finally:
            if should_close:
                client.close()

        latency_ms = int((time.perf_counter() - start) * 1000)
        text = "".join(chunks)
        total_tokens = prompt_tokens + completion_tokens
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
            model=model_used,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=None,
            latency_ms=latency_ms,
            raw_id=raw_id,
            tokens_estimated=estimated,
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
                "ANTHROPIC_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set ANTHROPIC_API_KEY in .env or environment.",
            )
        client, _ = self._get_client(timeout_seconds)
        return complete_anthropic_with_tools(
            provider_name=self.name,
            api_key=self._api_key,
            base_url=self._base_url,
            anthropic_version=ANTHROPIC_VERSION,
            messages=messages,
            tool_specs=tool_specs,
            model=model or self.default_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            client=client,
            raise_http_error=self._raise_http_error,
            enable_prompt_caching=self._enable_prompt_caching,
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
                "ANTHROPIC_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set ANTHROPIC_API_KEY in .env or environment.",
            )
        client, _ = self._get_client(timeout_seconds)
        return stream_anthropic_with_tools(
            provider_name=self.name,
            api_key=self._api_key,
            base_url=self._base_url,
            anthropic_version=ANTHROPIC_VERSION,
            messages=messages,
            tool_specs=tool_specs,
            model=model or self.default_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            on_delta=on_delta,
            client=client,
            raise_http_error=self._raise_http_error,
            enable_prompt_caching=self._enable_prompt_caching,
        )

    def healthcheck(self, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "missing ANTHROPIC_API_KEY"
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.get(
                f"{self._base_url}/models",
                headers=self._headers(),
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
