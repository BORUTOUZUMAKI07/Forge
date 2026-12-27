"""Text search tool using ripgrep when available, with pure-Python fallback."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from forge.safety.path_policy import assert_read_allowed, is_sensitive_read_path
from forge.tools.base import IGNORED_DIRS, Tool, ToolContext
from forge.types import ToolMeta, ToolResult

MAX_SEARCH_FILE_BYTES = 1_000_000  # 1 MiB cap per scanned file
MAX_SEARCH_FILES = 5_000  # Bound total files scanned in Python fallback
MAX_SEARCH_LINE_CHARS = 8_192  # Guard against catastrophic regex backtracking on minified lines

# Detects nested quantifiers such as `(a+)+`, `(.*)*`, `(a|b+)+` that can trigger ReDoS.
_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*?{]")


def _compile_safe_regex(pattern: str, flags: int) -> re.Pattern[str]:
    """Compile regex safely, falling back to literal match for invalid or ReDoS-prone patterns."""
    if _NESTED_QUANTIFIER_RE.search(pattern):
        return re.compile(re.escape(pattern), flags)
    try:
        return re.compile(pattern, flags)
    except re.error:
        return re.compile(re.escape(pattern), flags)


def _search_with_rg(
    *,
    rg_bin: str,
    pattern: str,
    search_root: Path,
    repo_root: Path,
    glob: str | None,
    max_results: int,
    case_sensitive: bool,
    timeout: float,
) -> tuple[list[dict[str, Any]], bool]:
    import contextlib
    import threading

    cmd = [
        rg_bin,
        "--line-number",
        "--column",
        "--no-heading",
        "--color",
        "never",
        "--max-filesize",
        "1M",
        "--max-count",
        str(max_results),
    ]
    if not case_sensitive:
        cmd.append("--ignore-case")
    for ignored in sorted(IGNORED_DIRS):
        cmd.extend(["--glob", f"!{ignored}"])
    if glob:
        cmd.extend(["--glob", glob])
    cmd.extend(["--", pattern, "."])

    proc = subprocess.Popen(
        cmd,
        cwd=str(search_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    err_buf: list[str] = []

    def _drain_err() -> None:
        assert proc.stderr is not None
        kept = 0
        with contextlib.suppress(OSError, ValueError):
            while True:
                data = proc.stderr.read(8192)
                if not data:
                    break
                if kept < 8192:
                    piece = data[: 8192 - kept]
                    err_buf.append(piece)
                    kept += len(piece)

    err_thread = threading.Thread(target=_drain_err, daemon=True)
    err_thread.start()
    matches: list[dict[str, Any]] = []
    truncated = False
    deadline = time.monotonic() + max(0.5, timeout)
    rg_line_re = re.compile(
        r"^(?P<path>(?:[A-Za-z]:)?[^:]+):(?P<line>\d+):(?P<col>\d+):(?P<text>.*)$"
    )
    stopped_early = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(cmd, timeout)
            m = rg_line_re.match(line.rstrip("\r\n"))
            if not m:
                continue
            file_str = m.group("path")
            line_no = int(m.group("line"))
            col_no = int(m.group("col"))
            snippet = m.group("text")
            try:
                candidate = Path(file_str)
                full_path = candidate if candidate.is_absolute() else (search_root / candidate)
                rel = full_path.resolve().relative_to(repo_root).as_posix()
            except (ValueError, OSError):
                continue
            if is_sensitive_read_path(rel):
                continue
            matches.append({"path": rel, "line": line_no, "column": col_no, "text": snippet[:400]})
            if len(matches) >= max_results:
                truncated = True
                stopped_early = True
                break
        if stopped_early:
            with contextlib.suppress(OSError):
                proc.terminate()
        try:
            proc.wait(timeout=max(0.5, min(3.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
        err_thread.join(timeout=1.0)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.stderr is not None and not err_thread.is_alive():
            with contextlib.suppress(OSError):
                proc.stderr.close()
    if not stopped_early and proc.returncode not in (0, 1, None):
        err_msg = "".join(err_buf).strip()
        raise RuntimeError(err_msg or f"rg exited with code {proc.returncode}")
    return matches, truncated


def _search_python(
    *,
    pattern: str,
    search_root: Path,
    repo_root: Path,
    glob: str | None,
    max_results: int,
    case_sensitive: bool,
    timeout_seconds: float = 15.0,
) -> tuple[list[dict[str, Any]], bool]:
    flags = 0 if case_sensitive else re.IGNORECASE
    regex = _compile_safe_regex(pattern, flags)

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    matches: list[dict[str, Any]] = []
    truncated = False

    if search_root.is_file():
        files_to_scan = [search_root]
    else:
        files_to_scan = []
        for dirpath, dirnames, filenames in os.walk(search_root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for fname in sorted(filenames):
                files_to_scan.append(Path(dirpath) / fname)
                if len(files_to_scan) >= MAX_SEARCH_FILES:
                    truncated = True
                    break
            if truncated:
                break

    for fpath in files_to_scan:
        if time.monotonic() >= deadline:
            truncated = True
            return matches, truncated
        try:
            rel = fpath.resolve().relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if is_sensitive_read_path(rel):
            continue
        if glob and not fnmatch.fnmatch(rel, glob) and not fnmatch.fnmatch(fpath.name, glob):
            continue
        try:
            if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            with fpath.open("rb") as fh:
                raw = fh.read(MAX_SEARCH_FILE_BYTES)
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            if idx % 200 == 0 and time.monotonic() >= deadline:
                truncated = True
                return matches, truncated
            bounded_line = (
                line[:MAX_SEARCH_LINE_CHARS] if len(line) > MAX_SEARCH_LINE_CHARS else line
            )
            found = regex.search(bounded_line)
            if found:
                matches.append(
                    {
                        "path": rel,
                        "line": idx,
                        "column": found.start() + 1,
                        "text": line[:400],
                    }
                )
                if len(matches) >= max_results:
                    truncated = True
                    return matches, truncated
    return matches, truncated


class SearchTextTool(Tool):
    name = "search_text"
    description = "Search repository text using ripgrep (or Python regex fallback)."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "default": "."},
                "glob": {"type": ["string", "null"], "default": None},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "case_sensitive": {"type": "boolean", "default": False},
            },
            "required": ["pattern"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern", ""))
        if not pattern:
            return ToolResult(ok=False, error="pattern is required")
        raw_path = str(args.get("path") or ".")
        glob = args.get("glob")
        glob_str = str(glob) if glob else None
        max_results = max(1, min(int(args.get("max_results") or 100), 500))
        case_sensitive = bool(args.get("case_sensitive", False))

        search_root = ctx.jail.resolve(raw_path, must_exist=True)
        if search_root.is_file():
            assert_read_allowed(ctx.jail.relative(search_root))
        rg_bin = shutil.which("rg")
        engine = "rg" if rg_bin else "python"

        if rg_bin:
            matches, truncated = _search_with_rg(
                rg_bin=rg_bin,
                pattern=pattern,
                search_root=search_root,
                repo_root=ctx.jail.repo_root,
                glob=glob_str,
                max_results=max_results,
                case_sensitive=case_sensitive,
                timeout=self.timeout_seconds,
            )
        else:
            matches, truncated = _search_python(
                pattern=pattern,
                search_root=search_root,
                repo_root=ctx.jail.repo_root,
                glob=glob_str,
                max_results=max_results,
                case_sensitive=case_sensitive,
            )

        return ToolResult(
            ok=True,
            data={"engine": engine, "matches": matches, "count": len(matches)},
            meta=ToolMeta(truncated=truncated),
        )
