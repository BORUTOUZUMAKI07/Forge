"""Safe git and GitHub helpers powering the Forge Web IDE Git panel."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forge.safety.path_policy import is_protected_write_path, is_sensitive_read_path
from forge.safety.redact import redact_text
from forge.safety.workspace import WorkspaceJail
from forge.tools.git_tools import _unquote_git_path
from forge.tools.shell import build_sanitized_env

_MAX_UNTRACKED_DIFF_BYTES = 128_000


def _run_git(repo_root: Path, *args: str, timeout: float = 20.0) -> tuple[int, str, str]:
    safe_dir = str(repo_root.resolve()).replace("\\", "/")
    try:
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
    except subprocess.TimeoutExpired:
        return -1, "", f"git command timed out after {timeout:.0f}s"
    except OSError as exc:
        return -1, "", str(exc)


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
            path = _unquote_git_path(line[3:]).replace("\\", "/")
            if " -> " in path:
                path = _unquote_git_path(path.rsplit(" -> ", 1)[1]).replace("\\", "/")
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
    try:
        proc = subprocess.run(
            [gh_bin, "pr", "create", f"--title={title.strip()}", f"--body={body.strip()}"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=build_sanitized_env(
                allow_keys=("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"),
                cwd=repo_root,
            ),
            timeout=45.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "gh pr create timed out after 45s."}
    except OSError as exc:
        return {"ok": False, "output": redact_text(str(exc))}
    return {
        "ok": proc.returncode == 0,
        "output": redact_text((proc.stdout + "\n" + proc.stderr).strip()),
    }


@dataclass(frozen=True)
class DiffHunk:
    """Server-side representation keeping raw `patch` separate from redacted UI lines."""

    id: str
    path: str
    header: str
    raw_patch: str
    redacted_lines: list[str]
    untracked: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize safely for HTTP clients (never sends unredacted secrets over HTTP)."""
        return {
            "id": self.id,
            "path": self.path,
            "header": self.header,
            "lines": self.redacted_lines,
            "untracked": self.untracked,
        }


def split_diff_hunks(diff_text: str, *, start_index: int = 1) -> list[DiffHunk]:
    """Parse a unified git diff into `DiffHunk` objects keeping unredacted patches server-side."""
    hunks: list[DiffHunk] = []
    cur_header: list[str] = []
    cur_path = ""
    cur_hunk_lines: list[str] = []
    hunk_header = ""
    counter = start_index - 1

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
            DiffHunk(
                id=f"hunk_{counter}",
                path=cur_path,
                header=hunk_header,
                raw_patch=patch_text,
                redacted_lines=[redact_text(ln) for ln in cur_hunk_lines],
                untracked=False,
            )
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


def parse_diff_hunks(diff_text: str) -> list[dict[str, Any]]:
    """Backward-compatible helper returning redacted hunk dictionaries with raw `patch`."""
    parsed = split_diff_hunks(diff_text)
    return [
        {
            "id": h.id,
            "path": h.path,
            "header": h.header,
            "patch": h.raw_patch,
            "lines": h.redacted_lines,
            "untracked": h.untracked,
        }
        for h in parsed
    ]


def _build_untracked_hunks(repo_root: Path, *, start_index: int) -> list[DiffHunk]:
    """Synthesize synthetic unified diff hunks for untracked text files."""
    rc, status_out, _ = _run_git(repo_root, "status", "--porcelain=v1", "-uall")
    if rc != 0:
        return []
    jail = WorkspaceJail(repo_root)
    hunks: list[DiffHunk] = []
    idx = start_index
    for line in status_out.splitlines():
        if not line.startswith("?? "):
            continue
        rel = _unquote_git_path(line[3:]).replace("\\", "/")
        if not rel or rel.startswith(".forge/") or is_sensitive_read_path(rel):
            continue
        try:
            full = jail.resolve(rel, must_exist=True)
        except Exception:
            continue
        if not full.is_file():
            continue
        try:
            raw_bytes = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw_bytes[:4096]:
            continue
        truncated = len(raw_bytes) > _MAX_UNTRACKED_DIFF_BYTES
        text = raw_bytes[:_MAX_UNTRACKED_DIFF_BYTES].decode("utf-8", errors="replace")
        content_lines = text.splitlines()
        if not content_lines:
            content_lines = [""]
        header = (
            f"@@ -0,0 +1,{len(content_lines)} @@ (new file{' · truncated' if truncated else ''})"
        )
        diff_lines = [f"+{ln}" for ln in content_lines]
        raw_patch = (
            "\n".join(
                [
                    f"diff --git a/{rel} b/{rel}",
                    "new file mode 100644",
                    "--- /dev/null",
                    f"+++ b/{rel}",
                    header,
                    *diff_lines,
                ]
            )
            + "\n"
        )
        hunks.append(
            DiffHunk(
                id=f"hunk_{idx}",
                path=rel,
                header=header,
                raw_patch=raw_patch,
                redacted_lines=[redact_text(ln) for ln in diff_lines],
                untracked=True,
            )
        )
        idx += 1
        if len(hunks) >= 40:
            break
    return hunks


def get_structured_diff_hunks(
    repo_root: Path, *, staged: bool = False, include_untracked: bool = True
) -> tuple[list[DiffHunk], str]:
    """Return server-side `DiffHunk` objects (unredacted raw patch) and truncated redacted raw diff."""
    args = ["diff", "--staged"] if staged else ["diff"]
    rc, out, _ = _run_git(repo_root, *args)
    raw = out if rc == 0 else ""
    hunks = split_diff_hunks(raw, start_index=1)
    if not staged and include_untracked:
        hunks.extend(_build_untracked_hunks(repo_root, start_index=len(hunks) + 1))
    return hunks, redact_text(raw[:40000])


def get_structured_diff(
    repo_root: Path, *, staged: bool = False, include_untracked: bool = True
) -> dict[str, Any]:
    hunks, raw_redacted = get_structured_diff_hunks(
        repo_root, staged=staged, include_untracked=include_untracked
    )
    return {
        "staged": staged,
        "hunks": [h.to_public_dict() for h in hunks],
        "raw": raw_redacted,
    }


def apply_single_hunk(
    repo_root: Path,
    patch_text: str,
    *,
    reverse: bool = False,
    untracked_path: str = "",
) -> dict[str, Any]:
    """Accept (`reverse=False`, stage) or Reject (`reverse=True`, revert) one hunk or untracked file."""
    if untracked_path:
        norm = untracked_path.replace("\\", "/").strip()
        if not norm or norm.startswith("-") or ".." in norm.split("/"):
            return {"ok": False, "error": f"Invalid path: {untracked_path!r}"}
        if is_sensitive_read_path(norm):
            return {"ok": False, "error": "Refusing to modify sensitive file."}
        if not reverse:
            return git_stage(repo_root, norm, unstage=False)
        blocked, reason = is_protected_write_path(norm)
        if blocked:
            return {"ok": False, "error": reason}
        try:
            full = WorkspaceJail(repo_root).resolve(norm, must_exist=True)
            if full.is_file() and not full.is_symlink():
                full.unlink()
                return {"ok": True, "output": f"Removed untracked file {norm}"}
            return {"ok": False, "error": "Target is not a regular file."}
        except Exception as exc:
            return {"ok": False, "error": redact_text(str(exc))}

    if not patch_text.strip():
        return {"ok": False, "error": "Empty hunk patch."}
    # Validate every target path referenced by the patch before handing it to `git apply`.
    from forge.errors import PatchError
    from forge.tools.patch import parse_unified_diff

    try:
        file_patches = parse_unified_diff(patch_text)
    except PatchError as exc:
        return {"ok": False, "error": f"Invalid hunk patch: {redact_text(str(exc))}"}
    for fp in file_patches:
        target = fp.target_path.replace("\\", "/").strip()
        if not target or target == "/dev/null":
            return {"ok": False, "error": "Patch contains invalid target path."}
        if is_sensitive_read_path(target):
            return {"ok": False, "error": f"Refusing to modify sensitive path: {target}"}
        blocked, reason = is_protected_write_path(target)
        if blocked:
            return {"ok": False, "error": f"Refusing to modify protected path '{target}': {reason}"}
    cmd = ["apply", "--recount"]
    if reverse:
        cmd.append("-R")
    else:
        cmd.append("--cached")
    cmd.append("-")
    safe_dir = str(repo_root.resolve()).replace("\\", "/")
    try:
        proc = subprocess.run(
            ["git", "-c", f"safe.directory={safe_dir}", *cmd],
            cwd=str(repo_root),
            input=patch_text.replace("\r\n", "\n").encode("utf-8"),
            capture_output=True,
            env=build_sanitized_env(cwd=repo_root),
            timeout=15.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "git apply timed out after 15s."}
    except OSError as exc:
        return {"ok": False, "output": redact_text(str(exc))}
    out_text = proc.stdout.decode("utf-8", errors="replace")
    err_text = proc.stderr.decode("utf-8", errors="replace")
    return {
        "ok": proc.returncode == 0,
        "output": redact_text((out_text + "\n" + err_text).strip()),
    }


_SAFE_CLONE_HTTPS_RE = re.compile(r"^https://[A-Za-z0-9._-]+(?::\d+)?/[A-Za-z0-9._/~-]+(?:\.git)?$")
_SAFE_CLONE_SSH_RE = re.compile(r"^git@[A-Za-z0-9._-]+:[A-Za-z0-9._/-]+(?:\.git)?$")
_SAFE_FOLDER_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def _is_valid_clone_url(url: str) -> bool:
    raw = url.strip()
    if not raw or raw.startswith("-") or any(ch.isspace() for ch in raw):
        return False
    return bool(_SAFE_CLONE_HTTPS_RE.match(raw) or _SAFE_CLONE_SSH_RE.match(raw))


def git_fetch(repo_root: Path) -> dict[str, Any]:
    rc, out, err = _run_git(repo_root, "fetch", "--prune", "origin", timeout=45.0)
    return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip()) or "Fetched."}


def git_pull(repo_root: Path, *, ff_only: bool = True, approved: bool = False) -> dict[str, Any]:
    if not ff_only and not approved:
        return {"ok": False, "error": "Explicit approval is required for non-fast-forward pull."}
    args = ["pull", "--ff-only"] if ff_only else ["pull", "--no-edit"]
    rc, out, err = _run_git(repo_root, *args, timeout=45.0)
    return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip()) or "Up to date."}


def git_stash(repo_root: Path, *, action: str = "list", message: str = "") -> dict[str, Any]:
    act = action.strip().lower()
    if act == "list":
        rc, out, err = _run_git(repo_root, "stash", "list", "-n", "20")
        entries = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
        return {
            "ok": rc == 0,
            "entries": entries,
            "output": redact_text((out + "\n" + err).strip()),
        }
    if act == "push":
        args = ["stash", "push", "--include-untracked"]
        clean_msg = message.strip().replace("\r", " ").replace("\n", " ")[:120]
        if clean_msg:
            args.extend(["-m", clean_msg])
        rc, out, err = _run_git(repo_root, *args)
        return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip())}
    if act == "pop":
        rc, out, err = _run_git(repo_root, "stash", "pop")
        return {"ok": rc == 0, "output": redact_text((out + "\n" + err).strip())}
    return {"ok": False, "error": f"Unsupported stash action: {action!r}"}


def git_conflicts(repo_root: Path) -> dict[str, Any]:
    rc, out, err = _run_git(repo_root, "diff", "--name-only", "--diff-filter=U")
    files = [
        _unquote_git_path(ln).replace("\\", "/")
        for ln in out.splitlines()
        if ln.strip() and not is_sensitive_read_path(_unquote_git_path(ln))
    ]
    return {"ok": rc == 0, "files": files[:100], "output": redact_text(err.strip())}


def git_resolve_conflict(
    repo_root: Path,
    path: str,
    *,
    strategy: str,
    approved: bool = False,
) -> dict[str, Any]:
    if not approved:
        return {"ok": False, "error": "Explicit approval is required to resolve a merge conflict."}
    strat = strategy.strip().lower()
    if strat not in {"ours", "theirs"}:
        return {"ok": False, "error": "Strategy must be 'ours' or 'theirs'."}
    norm = path.replace("\\", "/").strip()
    if not norm or norm.startswith("-") or ".." in norm.split("/"):
        return {"ok": False, "error": f"Invalid path: {path!r}"}
    if is_sensitive_read_path(norm):
        return {"ok": False, "error": "Refusing to modify sensitive file."}
    blocked, reason = is_protected_write_path(norm)
    if blocked:
        return {"ok": False, "error": reason}
    rc, out, err = _run_git(repo_root, "checkout", f"--{strat}", "--", norm)
    if rc != 0:
        return {"ok": False, "output": redact_text((out + "\n" + err).strip())}
    rc2, out2, err2 = _run_git(repo_root, "add", "--", norm)
    return {
        "ok": rc2 == 0,
        "output": redact_text((out + "\n" + err + "\n" + out2 + "\n" + err2).strip())
        or f"Resolved {norm} using {strat}.",
    }


def git_clone_repo(
    url: str,
    *,
    parent_dir: Path,
    folder_name: str = "",
) -> dict[str, Any]:
    clean_url = url.strip()
    if not _is_valid_clone_url(clean_url):
        return {
            "ok": False,
            "error": "Only clean https:// or git@host:owner/repo.git URLs are allowed.",
        }
    derived = folder_name.strip()
    if not derived:
        tail = clean_url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        derived = tail.removesuffix(".git")
    if not _SAFE_FOLDER_RE.match(derived) or derived in {".", ".."}:
        return {"ok": False, "error": f"Invalid destination folder name: {derived!r}"}
    base = parent_dir.resolve()
    dest = (base / derived).resolve()
    try:
        dest.relative_to(base)
    except ValueError:
        return {"ok": False, "error": "Destination escapes allowed parent directory."}
    if dest.exists():
        return {"ok": False, "error": f"Destination already exists: {dest.name}"}
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--", clean_url, str(dest)],
            cwd=str(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=build_sanitized_env(cwd=base),
            timeout=120.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git clone timed out after 120s."}
    except OSError as exc:
        return {"ok": False, "error": redact_text(str(exc))}
    if proc.returncode != 0:
        return {"ok": False, "output": redact_text((proc.stdout + "\n" + proc.stderr).strip())}
    return {
        "ok": True,
        "path": str(dest),
        "folder": dest.name,
        "output": f'Cloned to {dest}. Launch with: forge web --repo "{dest}"',
    }


def gh_list_items(repo_root: Path, *, kind: str = "prs", limit: int = 12) -> dict[str, Any]:
    """Read-only GitHub PRs, Issues, or Actions runs via locally authenticated `gh` CLI."""
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return {"ok": False, "items": [], "error": "GitHub CLI (`gh`) is not installed on PATH."}
    lim = str(max(1, min(int(limit), 30)))
    k = kind.strip().lower()
    if k == "prs":
        args = [
            gh_bin,
            "pr",
            "list",
            "--limit",
            lim,
            "--json",
            "number,title,state,headRefName,url",
        ]
    elif k == "issues":
        args = [gh_bin, "issue", "list", "--limit", lim, "--json", "number,title,state,url"]
    elif k == "runs":
        args = [
            gh_bin,
            "run",
            "list",
            "--limit",
            lim,
            "--json",
            "databaseId,displayTitle,status,conclusion,workflowName,headBranch,url",
        ]
    else:
        return {"ok": False, "items": [], "error": f"Unsupported kind: {kind!r}"}
    try:
        proc = subprocess.run(
            args,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=build_sanitized_env(
                allow_keys=("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"),
                cwd=repo_root,
            ),
            timeout=20.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "items": [], "error": "gh command timed out after 20s."}
    except OSError as exc:
        return {"ok": False, "items": [], "error": redact_text(str(exc))}
    if proc.returncode != 0:
        return {
            "ok": False,
            "items": [],
            "error": redact_text((proc.stderr or proc.stdout).strip()[:300]),
        }
    try:
        parsed = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {"ok": False, "items": [], "error": "Invalid JSON returned by gh CLI."}
    items = [it for it in parsed if isinstance(it, dict)] if isinstance(parsed, list) else []
    return {"ok": True, "kind": k, "items": items}
