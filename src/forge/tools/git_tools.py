"""Git inspection and safe restore tools plus repository map tool."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from forge.errors import PolicyError
from forge.logging import get_logger
from forge.safety.path_policy import assert_read_allowed, is_sensitive_read_path
from forge.tools.base import Tool, ToolContext, truncate_text
from forge.types import RunMode, ToolMeta, ToolResult

_logger = get_logger("git")
_MAX_DIFF_BYTES = 512_000


def _unquote_git_path(raw: str) -> str:
    """Decode git C-quoted paths (e.g. `\"dir/file with spaces.py\"`) cleanly."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        try:
            return (
                inner.encode("utf-8")
                .decode("unicode_escape")
                .encode("latin-1")
                .decode("utf-8", errors="replace")
            )
        except (UnicodeDecodeError, UnicodeEncodeError):
            return inner
    return s


def _filter_sensitive_diff(diff_text: str) -> str:
    """Drop unified diff sections targeting sensitive read paths."""
    import shlex

    if not diff_text:
        return ""
    kept: list[str] = []
    skip_section = False
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :].strip()
            try:
                parts = shlex.split(rest, posix=True)
            except ValueError:
                parts = rest.split()
            paths = [
                _unquote_git_path(p)[2:]
                if _unquote_git_path(p).startswith(("a/", "b/"))
                else _unquote_git_path(p)
                for p in parts
            ]
            skip_section = any(is_sensitive_read_path(p) for p in paths)
        if not skip_section:
            kept.append(line)
    return "".join(kept)


def _run_git(
    repo_root: Path, args: list[str], timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    safe_arg = f"safe.directory={repo_root.resolve().as_posix()}"
    proc = subprocess.run(
        ["git", "-c", safe_arg, *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0 and proc.stderr.strip():
        _logger.warning(
            "git %s failed (exit %d): %s",
            " ".join(args),
            proc.returncode,
            proc.stderr.strip()[:240],
        )
    return proc


def get_git_health_warning(repo_root: Path) -> str | None:
    """Return a clear diagnostic warning if git cannot inspect repo_root (e.g., dubious ownership)."""
    proc = _run_git(repo_root, ["status", "--short"])
    if proc.returncode == 0:
        return None
    err = proc.stderr.strip() or f"git exited with code {proc.returncode}"
    return err


def get_git_status_text(repo_root: Path) -> str:
    proc = _run_git(repo_root, ["status", "--short", "--branch"])
    if proc.returncode != 0:
        err = proc.stderr.strip()
        return f"(git status unavailable: {err})" if err else ""
    return proc.stdout.strip()


def get_git_diff_text(
    repo_root: Path,
    *,
    path: str | None = None,
    staged: bool = False,
    max_bytes: int = _MAX_DIFF_BYTES,
) -> str:
    import threading

    safe_arg = f"safe.directory={repo_root.resolve().as_posix()}"
    args = ["git", "-c", safe_arg, "diff"]
    if staged:
        args.append("--staged")
    if path:
        args.extend(["--", path])
    try:
        proc = subprocess.Popen(
            args,
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
    except OSError as exc:
        return f"(git diff unavailable: {exc})"
    chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    total = 0
    err_total = 0
    assert proc.stdout is not None and proc.stderr is not None

    def _drain_stderr() -> None:
        nonlocal err_total
        assert proc.stderr is not None
        try:
            while True:
                data = proc.stderr.read(8192)
                if not data:
                    break
                if err_total < 8192:
                    err_chunks.append(data[: 8192 - err_total])
                    err_total += len(data)
        except OSError:
            return

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    try:
        while total < max_bytes:
            chunk = proc.stdout.read(min(32_768, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total >= max_bytes:
            proc.terminate()
        try:
            proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
        err_thread.join(timeout=2.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        proc.stdout.close()
        if not err_thread.is_alive():
            proc.stderr.close()
    if proc.returncode not in (0, None) and total < max_bytes:
        err = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        if err:
            _logger.warning("git diff failed (exit %s): %s", proc.returncode, err[:240])
            return f"(git diff unavailable: {err})"
    from forge.safety.redact import redact_text

    text = b"".join(chunks).decode("utf-8", errors="replace")
    if not path:
        text = _filter_sensitive_diff(text)
    return redact_text(text.strip())


def get_changed_files(repo_root: Path) -> list[str]:
    proc = _run_git(repo_root, ["status", "--porcelain", "-z"])
    if proc.returncode != 0:
        return []
    entries = proc.stdout.split("\0")
    files: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        if ("R" in status or "C" in status) and i < len(entries):
            # In `-z` porcelain format, the destination path precedes the source path.
            i += 1
        if path:
            files.append(path)
    return files


class GitStatusTool(Tool):
    name = "git_status"
    description = "Show short git status for the repository."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        proc = _run_git(ctx.jail.repo_root, ["status", "--short", "--branch"])
        if proc.returncode != 0:
            return ToolResult(ok=False, error=proc.stderr.strip() or "git status failed")
        return ToolResult(
            ok=True,
            data={
                "status": proc.stdout.strip(),
                "changed_files": get_changed_files(ctx.jail.repo_root),
            },
        )


class GitDiffTool(Tool):
    name = "git_diff"
    description = "Show git diff for the repository or a specific file."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": ["string", "null"], "default": None},
                "staged": {"type": "boolean", "default": False},
            },
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raw_path = args.get("path")
        rel_path: str | None = None
        if raw_path:
            resolved = ctx.jail.resolve(str(raw_path), must_exist=False)
            rel_path = ctx.jail.relative(resolved)
            assert_read_allowed(rel_path)
        staged = bool(args.get("staged", False))
        diff = get_git_diff_text(ctx.jail.repo_root, path=rel_path, staged=staged)
        diff_out, truncated = truncate_text(diff, ctx.max_output_chars)
        return ToolResult(
            ok=True,
            data={"diff": diff_out, "staged": staged, "path": rel_path},
            meta=ToolMeta(truncated=truncated),
        )


class GitRestoreTool(Tool):
    name = "git_restore"
    description = "Restore working tree or staged changes for an explicit file path (requires confirmation in edit mode)."
    mutating = True

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Explicit repo-relative file path to restore (whole-repo '.' is blocked).",
                },
                "staged": {"type": "boolean", "default": False},
            },
            "required": ["path"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from forge.safety.path_policy import assert_write_allowed

        if ctx.mode == RunMode.ASK:
            raise PolicyError("git_restore is blocked in ask mode.")

        raw_path = str(args.get("path") or "").strip()
        if not raw_path or raw_path in {".", "*", "**", "./", "/"}:
            raise PolicyError(
                "git_restore requires an explicit file path; whole-repo restore is blocked."
            )

        resolved = ctx.jail.resolve(raw_path, must_exist=False)
        rel = ctx.jail.relative(resolved)
        if not rel or rel == ".":
            raise PolicyError("git_restore requires an explicit file path inside the repo.")
        assert_write_allowed(rel)

        if ctx.mode == RunMode.AUTO and not ctx.explicit_approve_ask:
            raise PolicyError(
                f"git_restore on '{rel}' is blocked in auto mode without explicit approval."
            )
        if (
            ctx.mode == RunMode.EDIT
            and not ctx.explicit_approve_ask
            and not ctx.approvals.approve_command(
                f"git restore -- {rel}", "revert local file changes"
            )
        ):
            return ToolResult(
                ok=False,
                error=f"git_restore denied by user or non-interactive policy for '{rel}'.",
            )

        staged = bool(args.get("staged", False))
        git_args = ["restore"]
        if staged:
            git_args.append("--staged")
        git_args.extend(["--", rel])
        proc = _run_git(ctx.jail.repo_root, git_args)
        if proc.returncode != 0:
            return ToolResult(ok=False, error=proc.stderr.strip() or "git restore failed")
        return ToolResult(ok=True, data={"restored": rel, "staged": staged})


def get_git_restore_paths(repo_root: Path, paths: list[str]) -> tuple[list[str], list[str]]:
    """Restore explicit non-protected tracked files via git; returns `(restored, skipped)`."""
    from forge.safety.path_policy import is_protected_write_path

    restored: list[str] = []
    skipped: list[str] = []
    safe_arg = f"safe.directory={repo_root.resolve().as_posix()}"
    for raw in paths:
        rel = raw.replace("\\", "/").strip()
        blocked, _ = is_protected_write_path(rel)
        if (
            not rel
            or rel.startswith("/")
            or Path(rel).is_absolute()
            or ".." in rel.split("/")
            or blocked
        ):
            skipped.append(rel or raw)
            continue
        proc = _run_git(repo_root, ["-c", safe_arg, "restore", "--", rel])
        if proc.returncode == 0:
            restored.append(rel)
        else:
            skipped.append(rel)
    return restored, skipped


class GetRepoMapTool(Tool):
    name = "get_repo_map"
    description = (
        "Return a lightweight map of the repository structure, languages, and key configs."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "max_files": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 400},
            },
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        max_files = max(1, min(int(args.get("max_files") or 400), 1000))
        if ctx.repo_map_provider is None:
            from forge.context.repo_map import build_repo_map

            data = build_repo_map(ctx.jail.repo_root, max_files=max_files).model_dump()
        else:
            data = ctx.repo_map_provider(max_files)
        return ToolResult(ok=True, data=data)
