"""Shared helpers for native provider tool/function-calling requests and result formatting."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.base import count_tokens_estimate
from forge.gateway.sse import stream_openai_with_tools
from forge.gateway.tools import (
    ToolCall,
    parse_anthropic_tool_calls,
    parse_openai_tool_calls,
    to_anthropic_tools,
    to_openai_tools,
)
from forge.safety.redact import redact_text
from forge.types import Message, ModelResponse


def format_tool_result_message(
    provider_name: str,
    *,
    tool_call_id: str,
    tool_name: str,
    result_payload: Any,
) -> dict[str, Any]:
    """Format a tool execution result into the provider's native follow-up message shape."""
    content = redact_text(
        result_payload
        if isinstance(result_payload, str)
        else json.dumps(result_payload, ensure_ascii=False)
    )
    if provider_name.strip().lower() == "anthropic":
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_call_id,
                    "content": content,
                }
            ],
        }
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "name": tool_name,
        "content": content,
    }


def make_assistant_tool_calls_message(text: str, tool_calls: Sequence[ToolCall]) -> Message:
    """Create a provider-neutral assistant Message carrying native tool calls and IDs."""
    items: list[dict[str, Any]] = []
    for i, tc in enumerate(tool_calls):
        entry: dict[str, Any] = {
            "id": tc.id or f"call_{i}",
            "name": tc.name,
            "arguments": tc.arguments,
        }
        if tc.thought_signature:
            entry["thought_signature"] = tc.thought_signature
        items.append(entry)
    return Message(
        role="assistant",
        content=text,
        tool_calls=items,
    )


def make_tool_result_message(
    *,
    tool_call_id: str,
    tool_name: str,
    result_payload: Any,
) -> Message:
    """Create a provider-neutral tool-result Message carrying the exact `tool_call_id`."""
    content = redact_text(
        result_payload
        if isinstance(result_payload, str)
        else json.dumps(result_payload, ensure_ascii=False, default=str)
    )
    return Message(
        role="tool",
        content=content,
        tool_call_id=tool_call_id,
        name=tool_name,
    )


def serialize_openai_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """Serialize Forge Messages to OpenAI-compatible wire format preserving tool IDs."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "assistant" and m.tool_calls:
            out.append(
                {
                    "role": "assistant",
                    "content": m.content or None,
                    "tool_calls": [
                        {
                            "id": str(tc.get("id", "")),
                            "type": "function",
                            "function": {
                                "name": str(tc.get("name", "")),
                                "arguments": (
                                    tc["arguments"]
                                    if isinstance(tc.get("arguments"), str)
                                    else json.dumps(tc.get("arguments") or {}, ensure_ascii=False)
                                ),
                            },
                        }
                        for tc in m.tool_calls
                    ],
                }
            )
        elif m.role == "tool":
            entry: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": str(m.tool_call_id or ""),
                "content": m.content,
            }
            if m.name:
                entry["name"] = m.name
            out.append(entry)
        else:
            out.append({"role": m.role, "content": m.content})
    return out


def serialize_anthropic_messages(
    messages: Sequence[Message],
) -> tuple[str | None, list[dict[str, Any]]]:
    """Serialize Forge Messages to Anthropic Messages wire format preserving tool_use/tool_result IDs."""
    system_parts: list[str] = []
    convo: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "system":
            system_parts.append(m.content)
        elif m.role == "assistant" and m.tool_calls:
            blocks: list[dict[str, Any]] = []
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            for tc in m.tool_calls:
                raw_args = tc.get("arguments") or {}
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        parsed_args = {}
                else:
                    parsed_args = raw_args
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id", "")),
                        "name": str(tc.get("name", "")),
                        "input": parsed_args if isinstance(parsed_args, dict) else {},
                    }
                )
            if convo and convo[-1].get("role") == "assistant":
                prev = convo[-1]["content"]
                if isinstance(prev, list):
                    prev.extend(blocks)
                else:
                    merged_blocks: list[dict[str, Any]] = (
                        [{"type": "text", "text": str(prev)}] if str(prev) else []
                    )
                    merged_blocks.extend(blocks)
                    convo[-1]["content"] = merged_blocks
            else:
                convo.append({"role": "assistant", "content": blocks})
        elif m.role == "tool":
            tool_block = {
                "type": "tool_result",
                "tool_use_id": str(m.tool_call_id or ""),
                "content": m.content,
            }
            if convo and convo[-1].get("role") == "user":
                prev = convo[-1]["content"]
                if isinstance(prev, list):
                    prev.append(tool_block)
                else:
                    convo[-1]["content"] = [{"type": "text", "text": str(prev)}, tool_block]
            else:
                convo.append({"role": "user", "content": [tool_block]})
        else:
            role = "assistant" if m.role == "assistant" else "user"
            if convo and convo[-1].get("role") == role:
                prev = convo[-1]["content"]
                if isinstance(prev, list):
                    prev.append({"type": "text", "text": m.content})
                else:
                    convo[-1]["content"] = f"{prev}\n\n{m.content}"
            else:
                convo.append({"role": role, "content": m.content})
    if not convo:
        convo.append({"role": "user", "content": ""})
    elif convo[0].get("role") != "user":
        convo.insert(0, {"role": "user", "content": ""})
    system_str = "\n\n".join(system_parts) if system_parts else None
    return system_str, convo


def complete_openai_with_tools(
    *,
    provider_name: str,
    api_key: str,
    base_url: str,
    messages: Sequence[Message],
    tool_specs: list[dict[str, Any]],
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: float,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
    tool_choice: str = "auto",
    extra_headers: dict[str, str] | None = None,
) -> tuple[ModelResponse, list[ToolCall]]:
    """Call an OpenAI-compatible `/chat/completions` endpoint with native `tools` schemas."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": serialize_openai_messages(messages),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "tools": to_openai_tools(tool_specs),
        "tool_choice": tool_choice,
    }
    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    start = time.perf_counter()
    active_client = (
        client if client is not None else httpx.Client(timeout=timeout_seconds, trust_env=False)
    )
    should_close = client is None
    try:
        resp = active_client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json=payload,
            timeout=timeout_seconds,
        )
    except (httpx.TransportError, httpx.DecodingError) as exc:
        raise ProviderError(
            f"{provider_name} tool-calling request failed: {redact_text(str(exc))}",
            provider=provider_name,
            retryable=True,
        ) from exc
    finally:
        if should_close:
            active_client.close()

    latency_ms = int((time.perf_counter() - start) * 1000)
    if resp.status_code >= 400:
        raise_http_error(resp)

    try:
        data = resp.json()
        choice_msg = data["choices"][0]["message"]
        text = str(choice_msg.get("content") or "")
    except Exception as exc:
        raise ProviderError(
            f"{provider_name} returned malformed tool-calling JSON: {exc}",
            provider=provider_name,
            retryable=False,
        ) from exc

    tool_calls = parse_openai_tool_calls(data)
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or 0)
    raw_cost = usage.get("cost")
    cost_usd: float | None = (
        float(raw_cost)
        if (not isinstance(raw_cost, bool) and isinstance(raw_cost, int | float) and raw_cost >= 0)
        else None
    )
    estimated = False
    if total_tokens == 0:
        prompt_tokens = count_tokens_estimate("\n".join(m.content for m in messages), model)
        completion_tokens = count_tokens_estimate(
            text + json.dumps([c.model_dump() for c in tool_calls]), model
        )
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    response = ModelResponse(
        text=text,
        provider=provider_name,
        model=str(data.get("model") or model),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        raw_id=str(data["id"]) if data.get("id") else None,
        tokens_estimated=estimated,
    )
    return response, tool_calls


def stream_openai_provider_with_tools(
    *,
    provider_name: str,
    api_key: str,
    base_url: str,
    messages: Sequence[Message],
    tool_specs: list[dict[str, Any]],
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: float,
    on_delta: Callable[[str], None] | None,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
    tool_choice: str = "auto",
    extra_headers: dict[str, str] | None = None,
) -> tuple[ModelResponse, list[ToolCall]]:
    """Stream an OpenAI-compatible tool-calling response assembling indexed deltas."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": serialize_openai_messages(messages),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "tools": to_openai_tools(tool_specs),
        "tool_choice": tool_choice,
    }
    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    response, raw_calls = stream_openai_with_tools(
        provider_name=provider_name,
        url=f"{base_url.rstrip('/')}/chat/completions",
        headers=headers,
        payload=payload,
        messages=list(messages),
        chosen_model=model,
        timeout_seconds=timeout_seconds,
        on_delta=on_delta,
        client=client,
        raise_http_error=raise_http_error,
    )
    typed_calls = [
        ToolCall(
            id=str(c.get("id", "")),
            name=str(c.get("name", "")),
            arguments=(c["arguments"] if isinstance(c.get("arguments"), dict) else {}),
        )
        for c in raw_calls
    ]
    return response, typed_calls


def complete_anthropic_with_tools(
    *,
    provider_name: str,
    api_key: str,
    base_url: str,
    anthropic_version: str,
    messages: Sequence[Message],
    tool_specs: list[dict[str, Any]],
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: float,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
    enable_prompt_caching: bool = False,
) -> tuple[ModelResponse, list[ToolCall]]:
    """Call Anthropic `/messages` endpoint with native `tools` schemas."""
    system_str, convo = serialize_anthropic_messages(messages)

    payload: dict[str, Any] = {
        "model": model,
        "messages": convo,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "tools": to_anthropic_tools(tool_specs),
    }
    if system_str:
        payload["system"] = (
            [{"type": "text", "text": system_str, "cache_control": {"type": "ephemeral"}}]
            if enable_prompt_caching
            else system_str
        )

    headers = {
        "x-api-key": api_key,
        "anthropic-version": anthropic_version,
        "content-type": "application/json",
    }

    start = time.perf_counter()
    active_client = (
        client if client is not None else httpx.Client(timeout=timeout_seconds, trust_env=False)
    )
    should_close = client is None
    try:
        resp = active_client.post(
            f"{base_url.rstrip('/')}/messages",
            headers=headers,
            json=payload,
            timeout=timeout_seconds,
        )
    except (httpx.TransportError, httpx.DecodingError) as exc:
        raise ProviderError(
            f"{provider_name} tool-calling request failed: {redact_text(str(exc))}",
            provider=provider_name,
            retryable=True,
        ) from exc
    finally:
        if should_close:
            active_client.close()

    latency_ms = int((time.perf_counter() - start) * 1000)
    if resp.status_code >= 400:
        raise_http_error(resp)

    try:
        data = resp.json()
        blocks = data["content"]
        text = "".join(
            str(b.get("text", ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
    except Exception as exc:
        raise ProviderError(
            f"{provider_name} returned malformed tool-calling JSON: {exc}",
            provider=provider_name,
            retryable=False,
        ) from exc

    tool_calls = parse_anthropic_tool_calls(data)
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
        prompt_tokens = count_tokens_estimate("\n".join(m.content for m in messages), model)
        completion_tokens = count_tokens_estimate(
            text + json.dumps([c.model_dump() for c in tool_calls]), model
        )
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    response = ModelResponse(
        text=text,
        provider=provider_name,
        model=str(data.get("model") or model),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=None,
        latency_ms=latency_ms,
        raw_id=str(data["id"]) if data.get("id") else None,
        tokens_estimated=estimated,
    )
    return response, tool_calls


def stream_anthropic_with_tools(
    *,
    provider_name: str,
    api_key: str,
    base_url: str,
    anthropic_version: str,
    messages: Sequence[Message],
    tool_specs: list[dict[str, Any]],
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: float,
    on_delta: Callable[[str], None] | None,
    client: httpx.Client | None,
    raise_http_error: Callable[[httpx.Response], None],
    enable_prompt_caching: bool = False,
) -> tuple[ModelResponse, list[ToolCall]]:
    """Stream Anthropic `/messages` SSE assembling text and `tool_use` JSON deltas."""
    system_str, convo = serialize_anthropic_messages(messages)
    payload: dict[str, Any] = {
        "model": model,
        "messages": convo,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "tools": to_anthropic_tools(tool_specs),
        "stream": True,
    }
    if system_str:
        payload["system"] = (
            [{"type": "text", "text": system_str, "cache_control": {"type": "ephemeral"}}]
            if enable_prompt_caching
            else system_str
        )
    headers = {
        "x-api-key": api_key,
        "anthropic-version": anthropic_version,
        "content-type": "application/json",
    }

    start = time.perf_counter()
    active_client = (
        client if client is not None else httpx.Client(timeout=timeout_seconds, trust_env=False)
    )
    should_close = client is None
    text_chunks: list[str] = []
    # Maps content_block index -> {"id": str, "name": str, "input_parts": list[str], "initial": Any}
    tool_blocks: dict[int, dict[str, Any]] = {}
    model_used = model
    raw_id: str | None = None
    prompt_tokens = 0
    completion_tokens = 0

    try:
        with active_client.stream(
            "POST",
            f"{base_url.rstrip('/')}/messages",
            headers=headers,
            json=payload,
            timeout=timeout_seconds,
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise_http_error(resp)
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
                        f"{provider_name} mid-stream tool error: {redact_text(str(err_msg))}",
                        provider=provider_name,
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
                elif etype == "content_block_start":
                    idx = int(event.get("index") or 0)
                    cb = event.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        tool_blocks[idx] = {
                            "id": str(cb.get("id") or f"toolu_{idx}"),
                            "name": str(cb.get("name") or ""),
                            "input_parts": [],
                            "initial": cb.get("input"),
                        }
                elif etype == "content_block_delta":
                    idx = int(event.get("index") or 0)
                    delta = event.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta" or (dtype is None and "text" in delta):
                        piece = delta.get("text")
                        if isinstance(piece, str) and piece:
                            text_chunks.append(piece)
                            if on_delta is not None:
                                on_delta(piece)
                    elif dtype == "input_json_delta" and idx in tool_blocks:
                        partial = delta.get("partial_json")
                        if isinstance(partial, str):
                            tool_blocks[idx]["input_parts"].append(partial)
                elif etype == "message_delta":
                    usage = event.get("usage") or {}
                    completion_tokens = int(usage.get("output_tokens") or completion_tokens)
    except (httpx.TransportError, httpx.DecodingError) as exc:
        raise ProviderError(
            f"{provider_name} streaming tool-calling request failed: {redact_text(str(exc))}",
            provider=provider_name,
            retryable=True,
        ) from exc
    finally:
        if should_close:
            active_client.close()

    tool_calls: list[ToolCall] = []
    for idx in sorted(tool_blocks):
        blk = tool_blocks[idx]
        if not blk["name"].strip():
            continue
        raw_json = "".join(blk["input_parts"]).strip()
        args: dict[str, Any] = {}
        if raw_json:
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    f"{provider_name} returned malformed tool-call JSON for '{blk['name']}': {exc}",
                    provider=provider_name,
                    retryable=False,
                    error_kind="malformed_tool_call",
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderError(
                    f"{provider_name} returned non-object tool-call arguments for '{blk['name']}'",
                    provider=provider_name,
                    retryable=False,
                    error_kind="malformed_tool_call",
                )
            args = parsed
        elif isinstance(blk.get("initial"), dict):
            args = dict(blk["initial"])
        tool_calls.append(ToolCall(id=blk["id"], name=blk["name"], arguments=args))

    latency_ms = int((time.perf_counter() - start) * 1000)
    text = "".join(text_chunks)
    total_tokens = prompt_tokens + completion_tokens
    estimated = False
    if total_tokens == 0:
        prompt_tokens = count_tokens_estimate("\n".join(m.content for m in messages), model)
        completion_tokens = count_tokens_estimate(
            text + json.dumps([c.model_dump() for c in tool_calls]), model
        )
        total_tokens = prompt_tokens + completion_tokens
        estimated = True

    response = ModelResponse(
        text=text,
        provider=provider_name,
        model=model_used,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=None,
        latency_ms=latency_ms,
        raw_id=raw_id,
        tokens_estimated=estimated,
    )
    return response, tool_calls
