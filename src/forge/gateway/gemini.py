"""Google Gemini provider adapter (Generative Language API)."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import ModelProvider, count_tokens_estimate
from forge.gateway.tools import ToolCall, parse_gemini_tool_calls, to_gemini_tools
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider(ModelProvider):
    name = "gemini"
    default_model = "gemini-3-flash-preview"
    fast_model = "gemini-3.1-flash-lite-preview"

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = GEMINI_BASE_URL,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(client=client)
        self._api_key = (api_key or "").strip()
        self._base_url = base_url.rstrip("/")

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _to_gemini_payload(
        self,
        messages: Sequence[Message],
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                system_parts.append({"text": m.content})
            else:
                role = "model" if m.role == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": m.content}]})
        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        return payload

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
                "GEMINI_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set GEMINI_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        url = f"{self._base_url}/models/{chosen_model}:generateContent"
        payload = self._to_gemini_payload(messages, temperature, max_tokens)

        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(
                url,
                headers={"Content-Type": "application/json", "x-goog-api-key": self._api_key or ""},
                json=payload,
                timeout=timeout_seconds,
            )
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise ProviderError(
                f"gemini request failed: {redact_text(str(exc))}",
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
            candidates = data["candidates"]
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(str(p.get("text", "")) for p in parts)
        except Exception as exc:
            raise ProviderError(
                f"gemini returned malformed response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        completion_tokens = int(usage.get("candidatesTokenCount") or 0)
        total_tokens = int(usage.get("totalTokenCount") or 0)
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
            model=chosen_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=None,
            latency_ms=latency_ms,
            raw_id=str(data["responseId"]) if data.get("responseId") else None,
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
                "GEMINI_API_KEY is not configured.",
                provider=self.name,
                retryable=False,
                hint="Set GEMINI_API_KEY in .env or environment.",
            )
        chosen_model = model or self.default_model
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                system_parts.append({"text": m.content})
            elif m.role == "assistant" and m.tool_calls:
                parts_out: list[dict[str, Any]] = []
                if m.content:
                    parts_out.append({"text": m.content})
                for tc in m.tool_calls:
                    raw_args = tc.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                            args_dict = parsed_args if isinstance(parsed_args, dict) else {}
                        except json.JSONDecodeError:
                            args_dict = {}
                    else:
                        args_dict = raw_args if isinstance(raw_args, dict) else {}
                    fc_part: dict[str, Any] = {
                        "functionCall": {
                            "name": str(tc.get("name", "")),
                            "args": args_dict,
                        }
                    }
                    sig = tc.get("thought_signature")
                    if isinstance(sig, str) and sig:
                        fc_part["thoughtSignature"] = sig
                    parts_out.append(fc_part)
                contents.append({"role": "model", "parts": parts_out})
            elif m.role == "tool":
                fr_part = {
                    "functionResponse": {
                        "name": str(m.name or "tool"),
                        "response": {"result": m.content},
                    }
                }
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and all("functionResponse" in p for p in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})
            else:
                role = "model" if m.role == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": m.content}]})
        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        tools = to_gemini_tools(tool_specs)
        if tools:
            payload["tools"] = tools

        start = time.perf_counter()
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.post(
                f"{self._base_url}/models/{chosen_model}:generateContent",
                headers={"Content-Type": "application/json", "x-goog-api-key": self._api_key or ""},
                json=payload,
                timeout=timeout_seconds,
            )
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise ProviderError(
                f"gemini tool request failed: {redact_text(str(exc))}",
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
            parts = (data["candidates"][0].get("content") or {}).get("parts") or []
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        except Exception as exc:
            raise ProviderError(
                f"gemini returned malformed tool response JSON: {exc}",
                provider=self.name,
                retryable=False,
            ) from exc

        tool_calls = parse_gemini_tool_calls(data)
        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        completion_tokens = int(usage.get("candidatesTokenCount") or 0)
        total_tokens = int(usage.get("totalTokenCount") or 0)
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
                model=chosen_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=None,
                latency_ms=latency_ms,
                raw_id=str(data["responseId"]) if data.get("responseId") else None,
                tokens_estimated=estimated,
            ),
            tool_calls,
        )

    def healthcheck(self, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "missing GEMINI_API_KEY"
        client, should_close = self._get_client(timeout_seconds)
        try:
            resp = client.get(
                f"{self._base_url}/models",
                headers={"x-goog-api-key": self._api_key},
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
