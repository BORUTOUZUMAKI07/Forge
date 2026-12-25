"""Native provider tool/function-calling schema adapters and response parsers."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from forge.errors import ProviderError


class ToolCall(BaseModel):
    """Normalized native tool call returned by OpenAI/Anthropic/Groq/OpenRouter."""

    id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


def to_openai_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Forge ToolRegistry specs into OpenAI-compatible `tools` payloads."""
    out: list[dict[str, Any]] = []
    for spec in tool_specs:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": str(spec["name"]),
                    "description": str(spec.get("description", "")),
                    "parameters": spec.get("parameters") or {"type": "object", "properties": {}},
                },
            }
        )
    return out


def to_anthropic_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Forge ToolRegistry specs into Anthropic Messages API `tools` payloads."""
    out: list[dict[str, Any]] = []
    for spec in tool_specs:
        out.append(
            {
                "name": str(spec["name"]),
                "description": str(spec.get("description", "")),
                "input_schema": spec.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


def parse_openai_tool_calls(response_json: dict[str, Any]) -> list[ToolCall]:
    """Extract normalized ToolCalls from an OpenAI-compatible chat completions response."""
    calls: list[ToolCall] = []
    choices = response_json.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return calls
    message = choices[0].get("message") or {}
    raw_calls = message.get("tool_calls") or []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = str(fn.get("name", "")).strip()
        if not name:
            continue
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    f"Malformed tool-call JSON arguments for '{name}': {exc}",
                    retryable=False,
                    error_kind="malformed_tool_call",
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderError(
                    f"Non-object tool-call arguments for '{name}'",
                    retryable=False,
                    error_kind="malformed_tool_call",
                )
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        calls.append(
            ToolCall(
                id=str(item.get("id", "")),
                name=name,
                arguments=parsed,
            )
        )
    return calls


def parse_anthropic_tool_calls(response_json: dict[str, Any]) -> list[ToolCall]:
    """Extract normalized ToolCalls from an Anthropic Messages API response."""
    calls: list[ToolCall] = []
    blocks = response_json.get("content") or []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = str(block.get("name", "")).strip()
        if not name:
            continue
        inp = block.get("input")
        calls.append(
            ToolCall(
                id=str(block.get("id", "")),
                name=name,
                arguments=inp if isinstance(inp, dict) else {},
            )
        )
    return calls


def to_gemini_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Forge ToolRegistry specs into Gemini `functionDeclarations` payload."""
    decls: list[dict[str, Any]] = []
    for spec in tool_specs:
        decls.append(
            {
                "name": str(spec["name"]),
                "description": str(spec.get("description", "")),
                "parameters": spec.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return [{"functionDeclarations": decls}] if decls else []


def parse_gemini_tool_calls(response_json: dict[str, Any]) -> list[ToolCall]:
    """Extract normalized ToolCalls from a Gemini generateContent response."""
    calls: list[ToolCall] = []
    candidates = response_json.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return calls
    parts = (candidates[0].get("content") or {}).get("parts") or []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict) or "functionCall" not in part:
            continue
        fc = part.get("functionCall") or {}
        if not isinstance(fc, dict):
            continue
        name = str(fc.get("name", "")).strip()
        if not name:
            continue
        args = fc.get("args")
        calls.append(
            ToolCall(
                id=str(fc.get("id") or f"gemini_call_{idx}"),
                name=name,
                arguments=args if isinstance(args, dict) else {},
            )
        )
    return calls


def to_ollama_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Forge ToolRegistry specs into Ollama `/api/chat` native `tools` payloads."""
    return to_openai_tools(tool_specs)


def parse_ollama_tool_calls(response_json: dict[str, Any]) -> list[ToolCall]:
    """Extract normalized ToolCalls from an Ollama `/api/chat` response."""
    calls: list[ToolCall] = []
    message = response_json.get("message") or {}
    raw_calls = message.get("tool_calls") or []
    for idx, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = str(fn.get("name", "")).strip()
        if not name:
            continue
        raw_args = fn.get("arguments", {})
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    f"Malformed Ollama tool-call JSON arguments for '{name}': {exc}",
                    provider="ollama",
                    retryable=False,
                    error_kind="malformed_tool_call",
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderError(
                    f"Non-object Ollama tool-call arguments for '{name}'",
                    provider="ollama",
                    retryable=False,
                    error_kind="malformed_tool_call",
                )
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        calls.append(
            ToolCall(
                id=str(item.get("id") or f"ollama_call_{idx}"),
                name=name,
                arguments=parsed,
            )
        )
    return calls
