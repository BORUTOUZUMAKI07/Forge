"""Additional core coding-agent tools: glob_files, todo_state, and ask_user."""

from __future__ import annotations

import json
import os
from typing import Any

from forge.safety.path_policy import is_sensitive_read_path
from forge.safety.redact import redact_text
from forge.store.lock import atomic_write_text
from forge.tools.base import IGNORED_DIRS, Tool, ToolContext
from forge.tools.fs import _matches_glob
from forge.types import RunMode, ToolMeta, ToolResult


class GlobFilesTool(Tool):
    name = "glob_files"
    description = "Fast glob matching returning repo-relative paths sorted by modification time (newest first)."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. '**/*.py'."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
            },
            "required": ["pattern"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern", "")).replace("\\", "/").strip()
        if not pattern:
            return ToolResult(ok=False, error="pattern is required")
        max_results = max(1, min(int(args.get("max_results") or 200), 1000))
        root = ctx.jail.repo_root
        hits: list[tuple[float, str]] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, root).replace("\\", "/")
                if is_sensitive_read_path(rel):
                    continue
                if _matches_glob(rel, pattern):
                    try:
                        mtime = os.path.getmtime(full)
                    except OSError:
                        mtime = 0.0
                    hits.append((mtime, rel))
        hits.sort(key=lambda item: (-item[0], item[1]))
        truncated = len(hits) > max_results
        selected = [rel for _, rel in hits[:max_results]]
        return ToolResult(
            ok=True,
            data={"pattern": pattern, "files": selected, "count": len(selected)},
            meta=ToolMeta(truncated=truncated),
        )


class TodoTool(Tool):
    name = "todo_state"
    description = "Read or update persisted task checklist inside `.forge/todos.json`."
    mutating = True

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["read", "write"]},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "done"],
                            },
                        },
                        "required": ["title", "status"],
                    },
                },
            },
            "required": ["op"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        todo_path = ctx.jail.repo_root / ctx.config.forge_dir / "todos.json"
        op = str(args.get("op", "read")).strip().lower()
        if op == "read":
            if not todo_path.is_file():
                return ToolResult(ok=True, data={"items": []})
            try:
                data = json.loads(todo_path.read_text(encoding="utf-8"))
                return ToolResult(ok=True, data=data if isinstance(data, dict) else {"items": []})
            except (OSError, json.JSONDecodeError):
                return ToolResult(ok=True, data={"items": []})
        if op == "write":
            if ctx.mode == RunMode.ASK:
                return ToolResult(ok=False, error="todo_state write is disabled in ask mode.")
            raw_items = args.get("items")
            if not isinstance(raw_items, list):
                return ToolResult(ok=False, error="items must be a list when op='write'")
            cleaned = [
                {
                    "title": redact_text(str(item.get("title", "")))[:200],
                    "status": str(item.get("status", "pending")),
                }
                for item in raw_items[:50]
                if isinstance(item, dict)
            ]
            atomic_write_text(todo_path, json.dumps({"items": cleaned}, indent=2))
            return ToolResult(ok=True, data={"items": cleaned, "count": len(cleaned)})
        return ToolResult(ok=False, error=f"Unsupported op: {op!r} (expected read|write)")


class AskUserTool(Tool):
    name = "ask_user"
    description = (
        "Ask the user a concise clarifying question (returns non-interactive error when no TTY)."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
            },
            "required": ["question"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        question = redact_text(str(args.get("question", "")).strip())
        if not question:
            return ToolResult(ok=False, error="question is required")
        if not ctx.approvals.interactive:
            return ToolResult(
                ok=False,
                error="ask_user requires an interactive terminal session.",
            )
        try:
            answer = input(f"\n[Forge question] {question}\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            return ToolResult(ok=False, error="User cancelled prompt.")
        return ToolResult(ok=True, data={"question": question, "answer": redact_text(answer)})
