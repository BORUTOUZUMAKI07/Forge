"""Shared SSE streaming parser for OpenAI-compatible chat completions APIs."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import count_tokens_estimate
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse

_MAX_SSE_TEXT_CHARS = 2_000_000


def stream_openai_compatible(
    *,
    provider_name: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    messages: list[Message],
    chosen_model: str,
    timeout_seconds: float,
    on_delta: Callable[[str], None] | None,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
) -> ModelResponse:
    """Execute an OpenAI-compatible streaming request (stream=true) and invoke on_delta per chunk."""
    stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    start = time.perf_counter()
    own_client = client is None
    active_client = httpx.Client(timeout=timeout_seconds, trust_env=False) if own_client else client
    assert active_client is not None

    chunks: list[str] = []
    text_chars = 0
    model_used = chosen_model
    raw_id: str | None = None
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    cost_usd: float | None = None

    try:
        with active_client.stream(
            "POST",
            url,
            headers=headers,
            json=stream_payload,
            timeout=timeout_seconds,
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise_http_error(resp)
            for line in resp.iter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error"):
                    err_info = event["error"]
                    err_msg = (
                        err_info.get("message") if isinstance(err_info, dict) else str(err_info)
                    )
                    raise ProviderError(
                        f"{provider_name} mid-stream error: {redact_text(str(err_msg))}",
                        provider=provider_name,
                        retryable=True,
                    )
                if event.get("id"):
                    raw_id = str(event["id"])
                if event.get("model"):
                    model_used = str(event["model"])
                choices = event.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        text_chars += len(piece)
                        if text_chars > _MAX_SSE_TEXT_CHARS:
                            raise ProviderError(
                                f"{provider_name} streaming response exceeded {_MAX_SSE_TEXT_CHARS} chars.",
                                provider=provider_name,
                                retryable=False,
                            )
                        chunks.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
                usage = event.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                    total_tokens = int(usage.get("total_tokens") or total_tokens)
                    raw_cost = usage.get("cost")
                    if (
                        not isinstance(raw_cost, bool)
                        and isinstance(raw_cost, int | float)
                        and raw_cost >= 0
                    ):
                        cost_usd = float(raw_cost)
    except (httpx.TransportError, httpx.DecodingError) as exc:
        raise ProviderError(
            f"{provider_name} streaming request failed: {redact_text(str(exc))}",
            provider=provider_name,
            retryable=True,
        ) from exc
    finally:
        if own_client:
            active_client.close()

    latency_ms = int((time.perf_counter() - start) * 1000)
    full_text = "".join(chunks)
    estimated = False
    if total_tokens == 0:
        prompt_tokens = count_tokens_estimate("\n".join(m.content for m in messages), chosen_model)
        completion_tokens = count_tokens_estimate(full_text, chosen_model)
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    return ModelResponse(
        text=full_text,
        provider=provider_name,
        model=model_used,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        raw_id=raw_id,
        tokens_estimated=estimated,
    )


def stream_openai_with_tools(
    *,
    provider_name: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    messages: list[Message],
    chosen_model: str,
    timeout_seconds: float,
    on_delta: Callable[[str], None] | None,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
) -> tuple[ModelResponse, list[dict[str, Any]]]:
    """Stream OpenAI-compatible SSE assembling both text deltas and indexed `tool_calls` deltas."""
    stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    start = time.perf_counter()
    own_client = client is None
    active_client = httpx.Client(timeout=timeout_seconds, trust_env=False) if own_client else client
    assert active_client is not None

    chunks: list[str] = []
    text_chars = 0
    assembled_calls: dict[int, dict[str, Any]] = {}
    model_used = chosen_model
    raw_id: str | None = None
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    cost_usd: float | None = None

    try:
        with active_client.stream(
            "POST",
            url,
            headers=headers,
            json=stream_payload,
            timeout=timeout_seconds,
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise_http_error(resp)
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error"):
                    err_info = event["error"]
                    err_msg = (
                        err_info.get("message") if isinstance(err_info, dict) else str(err_info)
                    )
                    raise ProviderError(
                        f"{provider_name} mid-stream tool error: {redact_text(str(err_msg))}",
                        provider=provider_name,
                        retryable=True,
                    )
                if event.get("id"):
                    raw_id = str(event["id"])
                if event.get("model"):
                    model_used = str(event["model"])
                choices = event.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        text_chars += len(piece)
                        if text_chars > _MAX_SSE_TEXT_CHARS:
                            raise ProviderError(
                                f"{provider_name} streaming response exceeded {_MAX_SSE_TEXT_CHARS} chars.",
                                provider=provider_name,
                                retryable=False,
                            )
                        chunks.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
                    raw_tcs = delta.get("tool_calls") or []
                    for tc in raw_tcs:
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index") or 0)
                        slot = assembled_calls.setdefault(
                            idx, {"id": "", "name_parts": [], "arg_parts": []}
                        )
                        if tc.get("id") and not slot["id"]:
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if isinstance(fn, dict):
                            if fn.get("name"):
                                slot["name_parts"].append(str(fn["name"]))
                            if fn.get("arguments"):
                                arg_piece = str(fn["arguments"])
                                text_chars += len(arg_piece)
                                if text_chars > _MAX_SSE_TEXT_CHARS:
                                    raise ProviderError(
                                        f"{provider_name} streaming tool response exceeded {_MAX_SSE_TEXT_CHARS} chars.",
                                        provider=provider_name,
                                        retryable=False,
                                    )
                                slot["arg_parts"].append(arg_piece)
                usage = event.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                    total_tokens = int(usage.get("total_tokens") or total_tokens)
                    raw_cost = usage.get("cost")
                    if (
                        not isinstance(raw_cost, bool)
                        and isinstance(raw_cost, int | float)
                        and raw_cost >= 0
                    ):
                        cost_usd = float(raw_cost)
    except (httpx.TransportError, httpx.DecodingError) as exc:
        raise ProviderError(
            f"{provider_name} streaming tool request failed: {redact_text(str(exc))}",
            provider=provider_name,
            retryable=True,
        ) from exc
    finally:
        if own_client:
            active_client.close()

    latency_ms = int((time.perf_counter() - start) * 1000)
    full_text = "".join(chunks)
    parsed_calls: list[dict[str, Any]] = []
    for idx in sorted(assembled_calls):
        slot = assembled_calls[idx]
        name = "".join(slot["name_parts"]).strip()
        if not name:
            continue
        raw_arg_str = "".join(slot["arg_parts"]).strip()
        try:
            parsed_args = json.loads(raw_arg_str) if raw_arg_str else {}
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"{provider_name} returned malformed tool-call JSON for '{name}': {exc}",
                provider=provider_name,
                retryable=False,
                error_kind="malformed_tool_call",
            ) from exc
        if not isinstance(parsed_args, dict):
            raise ProviderError(
                f"{provider_name} returned non-object tool-call arguments for '{name}'",
                provider=provider_name,
                retryable=False,
                error_kind="malformed_tool_call",
            )
        parsed_calls.append(
            {
                "id": slot["id"] or f"stream_call_{idx}",
                "name": name,
                "arguments": parsed_args,
            }
        )

    estimated = False
    if total_tokens == 0:
        prompt_tokens = count_tokens_estimate("\n".join(m.content for m in messages), chosen_model)
        completion_tokens = count_tokens_estimate(
            full_text + json.dumps(parsed_calls), chosen_model
        )
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    response = ModelResponse(
        text=full_text,
        provider=provider_name,
        model=model_used,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        raw_id=raw_id,
        tokens_estimated=estimated,
    )
    return response, parsed_calls
