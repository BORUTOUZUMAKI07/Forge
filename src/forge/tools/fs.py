"""Filesystem tools: read_file, list_files, write_file."""

from __future__ import annotations

import fnmatch
import os
from typing import Any

from forge.errors import PolicyError
from forge.safety.path_policy import (
    assert_read_allowed,
    assert_write_allowed,
    is_sensitive_read_path,
)
from forge.tools.base import IGNORED_DIRS, Tool, ToolContext, truncate_text
from forge.types import RunMode, ToolMeta, ToolResult

MAX_READ_BYTES = 1_000_000  # 1 MiB safety cap for reading files into memory


def _read_bounded_text(
    path: os.PathLike[str], *, max_bytes: int = MAX_READ_BYTES
) -> tuple[str, bool, bool]:
    """Read up to max_bytes, detecting binary files.

    Returns (text, truncated_bytes, is_binary).
    """
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    truncated_bytes = len(raw) > max_bytes
    if truncated_bytes:
        raw = raw[:max_bytes]
    if b"\x00" in raw[:4096]:
        return "", False, True
    return raw.decode("utf-8", errors="replace"), truncated_bytes, False


class ReadFileTool(Tool):
    name = "read_file"
    description = "Read a UTF-8 text file inside the repository with optional line range."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to repo root."},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "end_line": {"type": ["integer", "null"], "minimum": 1, "default": None},
                "max_chars": {"type": "integer", "minimum": 1, "default": 20000},
            },
            "required": ["path"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolResult(ok=False, error="path is required")
        start_line = max(1, int(args.get("start_line") or 1))
        end_line_raw = args.get("end_line")
        end_line = int(end_line_raw) if end_line_raw is not None else None
        max_chars = max(
            1, min(int(args.get("max_chars") or ctx.max_output_chars), ctx.max_output_chars)
        )

        resolved = ctx.jail.resolve(raw_path, must_exist=True)
        rel = ctx.jail.relative(resolved)
        assert_read_allowed(rel)
        if not resolved.is_file():
            return ToolResult(ok=False, error=f"Not a regular file: {raw_path}")

        content, bytes_truncated, is_binary = _read_bounded_text(resolved)
        if is_binary:
            return ToolResult(ok=False, error=f"Refusing to read binary file: {rel}")

        lines = content.splitlines()
        total_lines = len(lines)
        start_idx = start_line - 1
        end_idx = min(total_lines, end_line) if end_line is not None else total_lines
        selected = lines[start_idx:end_idx]

        numbered = [f"{idx}: {line}" for idx, line in enumerate(selected, start=start_line)]
        joined = "\n".join(numbered)
        truncated_text, was_truncated = truncate_text(joined, max_chars)

        return ToolResult(
            ok=True,
            data={
                "path": rel,
                "start_line": start_line,
                "end_line": max(start_line, end_idx),
                "total_lines": total_lines,
                "content": truncated_text,
            },
            meta=ToolMeta(truncated=was_truncated or bytes_truncated),
        )


class ListFilesTool(Tool):
    name = "list_files"
    description = "List files in the repository matching a glob pattern, skipping build/cache dirs."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "glob": {"type": "string", "default": "**/*"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                "include_ignored": {"type": "boolean", "default": False},
            },
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("glob") or "**/*").replace("\\", "/")
        max_results = max(1, min(int(args.get("max_results") or 200), 2000))
        include_ignored = bool(args.get("include_ignored", False))

        matches: list[str] = []
        truncated = False
        root = ctx.jail.repo_root

        for dirpath, dirnames, filenames in os.walk(root):
            if not include_ignored:
                dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            else:
                dirnames.sort()
            for fname in sorted(filenames):
                full_path = os.path.join(dirpath, fname)
                rel = os.path.relpath(full_path, root).replace("\\", "/")
                if not include_ignored and is_sensitive_read_path(rel):
                    continue
                if _matches_glob(rel, pattern):
                    matches.append(rel)
                    if len(matches) >= max_results:
                        truncated = True
                        break
            if truncated:
                break

        return ToolResult(
            ok=True,
            data={"files": matches, "count": len(matches), "glob": pattern},
            meta=ToolMeta(truncated=truncated),
        )


def _matches_glob(rel_path: str, pattern: str) -> bool:
    if pattern in {"**/*", "**", "*"} or fnmatch.fnmatch(rel_path, pattern):
        return True
    if pattern.startswith("**/") and fnmatch.fnmatch(rel_path, pattern[3:]):
        return True
    if "/**/" in pattern:
        return fnmatch.fnmatch(rel_path, pattern.replace("/**/", "/"))
    return False


class WriteFileTool(Tool):
    name = "write_file"
    description = "Write a new file (or overwrite an existing file when overwrite=true)."
    mutating = True

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if ctx.mode == RunMode.ASK:
            raise PolicyError("write_file is blocked in ask mode.")

        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolResult(ok=False, error="path is required")
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(ok=False, error="content must be a string")
        overwrite = bool(args.get("overwrite", False))

        resolved = ctx.jail.resolve(raw_path, must_exist=False)
        rel = ctx.jail.relative(resolved)
        assert_write_allowed(rel)
        existed = resolved.exists()
        if existed and not overwrite:
            return ToolResult(
                ok=False,
                error=f"File already exists: {raw_path}. Use apply_patch or pass overwrite=true.",
            )

        from forge.store.lock import atomic_write_bytes

        resolved.parent.mkdir(parents=True, exist_ok=True)
        # Preserve existing CRLF style and UTF-8 BOM when overwriting (sniff first 64 KiB).
        if existed and resolved.is_file():
            try:
                with resolved.open("rb") as fh:
                    existing_head = fh.read(65_536)
                if b"\r\n" in existing_head and "\r\n" not in content:
                    content = content.replace("\n", "\r\n")
                if existing_head.startswith(b"\xef\xbb\xbf") and not content.startswith("\ufeff"):
                    content = "\ufeff" + content
            except OSError:
                pass
        encoded = content.encode("utf-8")
        atomic_write_bytes(resolved, encoded)
        return ToolResult(
            ok=True,
            data={
                "path": rel,
                "bytes_written": len(encoded),
                "overwritten": existed,
            },
        )
