"""Safe git and GitHub helpers powering the Forge Web IDE Git panel."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forge.safety.path_policy import is_sensitive_read_path
from forge.safety.redact import redact_text
from forge.tools.shell import build_sanitized_env


def _run_git(repo_root: Path, *args: str, timeout: float = 20.0) -> tuple[int, str, str]:
    safe_dir = str(repo_root.resolve()).replace("\\", "/")
    proc = subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=build_sanitized_env(cwd=repo_root),
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def git_status_summary(repo_root: Path) -> dict[str, Any]:
    """Return current branch, branches list, staged/unstaged/untracked files."""
    rc, branch_out, _ = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_out.strip() if rc == 0 else ""
    rc_b, branches_out, _ = _run_git(repo_root, "branch", "--format=%(refname:short)")
    branches = [ln.strip() for ln in branches_out.splitlines() if ln.strip()] if rc_b == 0 else []
    rc_s, status_out, _ = _run_git(repo_root, "status", "--porcelain=v1", "-uall")
    files: list[dict[str, str]] = []
    if rc_s == 0:
        for line in status_out.splitlines():
            if len(line) < 4:
                continue
            xy = line[:2]
            path = line[3:].strip().strip('"').replace("\\", "/")
            if " -> " in path:
                path = path.rsplit(" -> ", 1)[1].strip()
            if path.startswith(".forge/") or is_sensitive_read_path(path):
                continue
            files.append(
                {"path": path, "xy": xy, "staged": "yes" if xy[0] not in {" ", "?"} else "no"}
            )
    return {
        "is_git_repo": rc == 0,
        "branch": branch,
        "branches": branches[:50],
        "files": files[:200],
    }


def git_checkout_branch(repo_root: Path, branch: str, *, create: bool = False) -> dict[str, Any]:
    name = branch.strip()
    if not name or name.startswith("-") or ".." in name or " " in name:
        return {"ok": False, "error": f"Invalid branch name: {branch!r}"}
    args = ["checkout", "-b", name] if create else ["checkout", name]
    rc, out, err = _run_git(repo_root, *args)
    return {
        "ok": rc == 0,
        "branch": name if rc == 0 else "",
        "output": redact_text((out + "\n" + err).strip()),
    }


def git_stage(repo_root: Path, path: str, *, unstage: bool = False) -> dict[str, Any]:
    norm = path.replace("\\", "/").strip()
    if not norm or norm.startswith("-") or ".." in norm.split("/"):
        return {"ok": False, "error": f"Invalid path: {path!r}"}
    if is_sensitive_read_path(norm):
        return {"ok": False, "error": "Refusing to stage sensitive file."}
    args = ["reset", "HEAD", "--", norm] if unstage else ["add", "--", norm]
    rc, out, err = _run_git(repo_root, *args)
    return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip())}


def git_commit(repo_root: Path, message: str) -> dict[str, Any]:
    msg = message.strip()
    if not msg:
        return {"ok": False, "error": "Commit message is required."}
    rc, out, err = _run_git(repo_root, "commit", "-m", msg)
    return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip())}


def git_push(repo_root: Path, *, approved: bool = False) -> dict[str, Any]:
    """Push current branch ONLY when explicitly approved by the user."""
    if not approved:
        return {"ok": False, "error": "Explicit user approval is required before git push."}
    rc, out, err = _run_git(repo_root, "push", "-u", "origin", "HEAD", timeout=45.0)
    return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip())}


def gh_create_pr(
    repo_root: Path,
    *,
    title: str,
    body: str,
    approved: bool = False,
) -> dict[str, Any]:
    """Create a GitHub Pull Request via `gh` CLI ONLY when explicitly approved."""
    if not approved:
        return {"ok": False, "error": "Explicit user approval is required before creating a PR."}
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return {"ok": False, "error": "GitHub CLI (`gh`) is not installed on PATH."}
    if not title.strip():
        return {"ok": False, "error": "PR title is required."}
    proc = subprocess.run(
        [gh_bin, "pr", "create", "--title", title.strip(), "--body", body.strip()],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45.0,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "output": redact_text((proc.stdout + "\n" + proc.stderr).strip()),
    }


@dataclass(frozen=True)
class DiffHunk:
    id: str
    path: str
    header: str
    patch: str
    lines: list[str]


def parse_diff_hunks(diff_text: str) -> list[dict[str, Any]]:
    """Parse a unified git diff into individually acceptable/rejectable hunk patches."""
    hunks: list[dict[str, Any]] = []
    cur_header: list[str] = []
    cur_path = ""
    cur_hunk_lines: list[str] = []
    hunk_header = ""
    counter = 0

    def _flush() -> None:
        nonlocal counter, cur_hunk_lines, hunk_header
        if not cur_hunk_lines or not cur_header or not cur_path:
            cur_hunk_lines = []
            hunk_header = ""
            return
        if is_sensitive_read_path(cur_path):
            cur_hunk_lines = []
            hunk_header = ""
            return
        counter += 1
        patch_text = "\n".join([*cur_header, hunk_header, *cur_hunk_lines]) + "\n"
        hunks.append(
            {
                "id": f"hunk_{counter}",
                "path": cur_path,
                "header": hunk_header,
                "patch": redact_text(patch_text),
                "lines": [redact_text(ln) for ln in cur_hunk_lines],
            }
        )
        cur_hunk_lines = []
        hunk_header = ""

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush()
            cur_header = [line]
            parts = line.split(" b/", 1)
            cur_path = parts[1].strip().replace("\\", "/") if len(parts) == 2 else ""
            continue
        if line.startswith("@@ "):
            _flush()
            hunk_header = line
            continue
        if hunk_header:
            cur_hunk_lines.append(line)
        elif cur_header and (
            line.startswith(("index ", "--- ", "+++ ", "new file ", "deleted file ", "similarity "))
        ):
            cur_header.append(line)
    _flush()
    return hunks


def get_structured_diff(repo_root: Path, *, staged: bool = False) -> dict[str, Any]:
    args = ["diff", "--staged"] if staged else ["diff"]
    rc, out, _ = _run_git(repo_root, *args)
    raw = out if rc == 0 else ""
    hunks = parse_diff_hunks(raw)
    return {"staged": staged, "hunks": hunks, "raw": redact_text(raw[:40000])}


def apply_single_hunk(repo_root: Path, patch_text: str, *, reverse: bool = False) -> dict[str, Any]:
    """Accept (`reverse=False`, stage hunk) or Reject (`reverse=True`, revert hunk) via `git apply`."""
    if not patch_text.strip():
        return {"ok": False, "error": "Empty hunk patch."}
    cmd = ["apply", "--recount"]
    if reverse:
        cmd.append("-R")
    else:
        cmd.append("--cached")
    cmd.append("-")
    safe_dir = str(repo_root.resolve()).replace("\\", "/")
    proc = subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", *cmd],
        cwd=str(repo_root),
        input=patch_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=build_sanitized_env(cwd=repo_root),
        timeout=15.0,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "output": redact_text((proc.stdout + "\n" + proc.stderr).strip()),
    }
