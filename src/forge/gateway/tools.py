"""Native provider tool/function-calling schema adapters and response parsers."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from forge.errors import ProviderError


class ToolCall(BaseModel):
    """Normalized native tool call returned by OpenAI/Anthropic/Groq/OpenRouter/Gemini."""

    id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    thought_signature: str = ""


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


def _sanitize_gemini_schema(schema: Any) -> dict[str, Any]:
    """Normalize a JSON Schema object into Gemini protobuf-compatible Schema syntax.

    Gemini's `functionDeclarations[].parameters` rejects list `type` values such as
    `["string", "null"]` and unsupported JSON Schema keywords like `default` and
    `additionalProperties`. Convert nullable type unions to a scalar `type` plus
    `"nullable": true` recursively.
    """
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key in {"default", "additionalProperties", "$schema", "title"}:
            continue
        if key == "type":
            if isinstance(val, list):
                non_null = [t for t in val if isinstance(t, str) and t.lower() != "null"]
                has_null = any(isinstance(t, str) and t.lower() == "null" for t in val)
                out["type"] = non_null[0] if non_null else "string"
                if has_null:
                    out["nullable"] = True
            elif isinstance(val, str):
                out["type"] = val
            continue
        if key == "properties" and isinstance(val, dict):
            out["properties"] = {str(pk): _sanitize_gemini_schema(pv) for pk, pv in val.items()}
            continue
        if key == "items" and isinstance(val, dict):
            out["items"] = _sanitize_gemini_schema(val)
            continue
        if key in {"anyOf", "oneOf"} and isinstance(val, list):
            non_null_branches = [
                b for b in val if isinstance(b, dict) and str(b.get("type", "")).lower() != "null"
            ]
            has_null_branch = len(non_null_branches) < len(val)
            if len(non_null_branches) == 1:
                merged = _sanitize_gemini_schema(non_null_branches[0])
                if has_null_branch:
                    merged["nullable"] = True
                out.update(merged)
                continue
        out[key] = val
    return out


def to_gemini_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Forge ToolRegistry specs into Gemini `functionDeclarations` payload."""
    decls: list[dict[str, Any]] = []
    for spec in tool_specs:
        decls.append(
            {
                "name": str(spec["name"]),
                "description": str(spec.get("description", "")),
                "parameters": _sanitize_gemini_schema(
                    spec.get("parameters") or {"type": "object", "properties": {}}
                ),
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
        sig = str(part.get("thoughtSignature") or "")
        calls.append(
            ToolCall(
                id=str(fc.get("id") or f"gemini_call_{idx}"),
                name=name,
                arguments=args if isinstance(args, dict) else {},
                thought_signature=sig,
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
