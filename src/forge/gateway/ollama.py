"""Ollama local HTTP provider adapter."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import ModelProvider, count_tokens_estimate
from forge.gateway.tools import ToolCall, parse_ollama_tool_calls, to_ollama_tools
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse


class OllamaProvider(ModelProvider):
    name = "ollama"
    default_model = "qwen2.5-coder:7b"
    fast_model = "qwen2.5-coder:7b"

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "",
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(client=client)
        self._base_url = base_url.rstrip("/")
        self._model = model.strip()
        if self._model:
            self.default_model = self._model
            self.fast_model = self._model

    def is_configured(self) -> bool:
        return bool(self._base_url and self._model)

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        chosen_model = model or self._model or self.default_model
        if not self._base_url or not chosen_model:
            raise ProviderError(
                "Ollama base URL or model is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OLLAMA_BASE_URL and OLLAMA_MODEL in .env.",
            )
        payload = {
            "model": chosen_model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
            },
        }

        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(
                f"{self._base_url}/api/chat",
                json=payload,
                timeout=timeout_seconds,
            )
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            raise ProviderError(
                f"ollama request failed: {redact_text(str(exc))}",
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
            text = str(data["message"].get("content") or "")
        except Exception as exc:
            raise ProviderError(
                f"ollama returned malformed response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        completion_tokens = int(data.get("eval_count") or 0)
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
            cost_usd=0.0,  # Local execution has zero API fee.
            latency_ms=latency_ms,
            raw_id=None,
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
        chosen_model = model or self._model or self.default_model
        if not self._base_url or not chosen_model:
            raise ProviderError(
                "Ollama base URL or model is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set OLLAMA_BASE_URL and OLLAMA_MODEL in .env.",
            )
        wire_msgs: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "assistant" and m.tool_calls:
                wire_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.content,
                        "tool_calls": [
                            {
                                "function": {
                                    "name": str(tc.get("name", "")),
                                    "arguments": tc.get("arguments") or {},
                                }
                            }
                            for tc in m.tool_calls
                        ],
                    }
                )
            elif m.role == "tool":
                wire_msgs.append({"role": "tool", "content": m.content})
            else:
                wire_msgs.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": chosen_model,
            "messages": wire_msgs,
            "stream": False,
            "tools": to_ollama_tools(tool_specs),
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(f"{self._base_url}/api/chat", json=payload, timeout=timeout_seconds)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            raise ProviderError(
                f"ollama tool request failed: {redact_text(str(exc))}",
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
            text = str(data["message"].get("content") or "")
        except Exception as exc:
            raise ProviderError(
                f"ollama returned malformed tool response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        tool_calls = parse_ollama_tool_calls(data)
        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        completion_tokens = int(data.get("eval_count") or 0)
        total_tokens = prompt_tokens + completion_tokens
        estimated = False
        if total_tokens == 0:
            prompt_tokens = count_tokens_estimate(
                "\n".join(m.content for m in messages), chosen_model
            )
            completion_tokens = count_tokens_estimate(text, chosen_model)
            total_tokens = prompt_tokens + completion_tokens
            estimated = True

        return (
            ModelResponse(
                text=text,
                provider=self.name,
                model=str(data.get("model") or chosen_model),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=0.0,
                latency_ms=latency_ms,
                raw_id=None,
                tokens_estimated=estimated,
            ),
            tool_calls,
        )

    def healthcheck(self, timeout_seconds: float = 3.0) -> tuple[bool, str]:
        if not self._base_url:
            return False, "missing OLLAMA_BASE_URL"
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.get(f"{self._base_url}/api/tags", timeout=timeout_seconds)
            if resp.status_code == 200:
                if not self._model:
                    return True, "server reachable (OLLAMA_MODEL not set)"
                return True, f"reachable (model={self._model})"
            return False, f"HTTP {resp.status_code}"
        except Exception:
            return False, "not running / unreachable"
        finally:
            if should_close:
                client.close()
