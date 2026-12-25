"""Deterministic, stable-prefix system prompts and action JSON parser."""

from __future__ import annotations

import json
import re
from typing import Any

from forge.types import AgentAction

SYSTEM_PROMPT = """You are Forge, a disciplined, local-first software engineering agent.
Your promise: make the smallest correct, verifiable code change inside the repository.

RULES:
1. Prefer minimal unified diff patches (`apply_patch`). Use `write_file` only for new files or when a patch cannot express the change.
2. Never refactor unrelated code. Never invent files, symbols, or passing test claims.
3. Stay strictly inside the repository root. Never leak secrets or run destructive commands.
4. Always respond with a SINGLE valid JSON object matching the schema below (no prose outside JSON).

JSON RESPONSE SCHEMA:
{
  "action": "plan" | "tool_calls" | "apply_patch" | "write_file" | "verify" | "fail",
  "summary": "concise explanation of what you are doing and why",
  "plan": ["step 1", "step 2"],
  "unified_diff": "--- a/path\\n+++ b/path\\n@@ -1,3 +1,3 @@\\n context\\n-old\\n+new\\n context",
  "file_path": "optional/new_file.py",
  "file_content": "optional full file text for write_file",
  "overwrite": false,
  "tool_calls": [{"name": "read_file", "args": {"path": "src/foo.py"}}],
  "verify_command": "optional verification command"
}
"""

PLAN_INSTRUCTIONS = (
    "MODE: PLAN.\n"
    "Analyze the task and repository evidence. Output a concise, concrete minimal plan.\n"
    "Return JSON with action='plan', summary, plan (list of steps), and optional verify_command.\n"
    "Do NOT propose destructive commands."
)

EDIT_INSTRUCTIONS = (
    "MODE: EDIT.\n"
    "Produce the smallest correct code change to satisfy the task.\n"
    "Prefer action='apply_patch' with a valid standard unified diff (headers '--- a/...' and '+++ b/...').\n"
    "If you need to inspect more files first, return action='tool_calls' with read_file/search_text/list_files calls.\n"
    "If creating a new file, return action='write_file' with file_path and file_content.\n"
    "If no edits are needed, return action='verify'."
)

REPAIR_INSTRUCTIONS = (
    "MODE: REPAIR.\n"
    "The previous verification checks FAILED. Analyze the latest error output, touched files, and diff summary.\n"
    "Produce the smallest corrective unified diff (`action='apply_patch'`) to fix the failure.\n"
    "If no further edit is needed, return action='verify'.\n"
    "If the failure cannot be fixed within this repository or task scope, return action='fail' with an honest reason."
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {"plan", "tool_calls", "apply_patch", "write_file", "verify", "fail"}
)


def _escape_raw_controls_in_strings(text: str) -> str:
    """Escape literal newlines/tabs inside quoted JSON strings without touching valid escapes."""
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
                continue
            if ch == "\\":
                out.append(ch)
                escaped = True
                continue
            if ch == '"':
                out.append(ch)
                in_string = False
                continue
            if ch == "\n":
                out.append("\\n")
                continue
            if ch == "\r":
                out.append("\\r")
                continue
            if ch == "\t":
                out.append("\\t")
                continue
            if ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
                continue
            out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return "".join(out)


def _json_candidates(text: str) -> list[str]:
    candidates: list[str] = [text.strip()]
    for match in _FENCE_RE.finditer(text):
        candidates.insert(0, match.group(1).strip())
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])
    return candidates


def parse_agent_action(
    raw_text: str,
    *,
    allowed_actions: frozenset[str] | None = None,
) -> AgentAction:
    """Parse and strictly validate a JSON AgentAction from raw model output.

    Strict JSON is tried first. As a bounded recovery, literal control characters
    emitted inside JSON strings (common in model-generated unified diffs) are
    escaped before retrying validation; no action or field semantics are relaxed.
    """
    text = raw_text.strip()
    if not text:
        raise ValueError("Model returned empty response.")

    base_candidates = _json_candidates(text)
    candidates: list[str] = list(base_candidates)
    for cand in base_candidates:
        sanitized = _escape_raw_controls_in_strings(cand)
        if sanitized != cand:
            candidates.append(sanitized)

    last_err: Exception | None = None
    for cand in candidates:
        try:
            data: Any = json.loads(cand)
            if isinstance(data, dict):
                # Tolerate minor omission only when payload uniquely identifies one action.
                if "action" not in data:
                    has_diff = bool(data.get("unified_diff"))
                    has_write = bool(data.get("file_path")) and data.get("file_content") is not None
                    has_plan = bool(data.get("plan"))
                    has_tools = bool(data.get("tool_calls"))
                    if sum((has_diff, has_write, has_plan, has_tools)) > 1:
                        raise ValueError("Ambiguous action payload: multiple action fields set.")
                    if has_diff:
                        data["action"] = "apply_patch"
                    elif has_write:
                        data["action"] = "write_file"
                    elif has_plan:
                        data["action"] = "plan"
                    elif has_tools:
                        data["action"] = "tool_calls"
                    else:
                        data["action"] = "fail"
                action = AgentAction.model_validate(data)
                valid_set = allowed_actions if allowed_actions is not None else ALLOWED_ACTIONS
                if action.action not in valid_set:
                    raise ValueError(
                        f"Disallowed or unknown action {action.action!r}; "
                        f"expected one of {sorted(valid_set)}."
                    )
                return action
        except Exception as exc:
            last_err = exc
            continue

    raise ValueError(f"Could not parse valid JSON AgentAction from model output: {last_err}")
