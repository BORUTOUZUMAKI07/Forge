"""Git worktree sandbox providing true filesystem isolation for edits and shell commands."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import TracebackType

from forge.errors import ForgeError
from forge.safety.path_policy import is_protected_write_path


def _parse_raw_diff_entries(raw_z: bytes) -> list[tuple[str, str, str, list[str]]]:
    """Parse `git diff --raw -z --no-abbrev` output into `(old_mode, new_mode, status, paths)`."""
    tokens = [t.decode("utf-8", errors="replace") for t in raw_z.split(b"\0") if t]
    entries: list[tuple[str, str, str, list[str]]] = []
    i = 0
    while i < len(tokens):
        meta = tokens[i]
        i += 1
        if not meta.startswith(":"):
            continue
        parts = meta[1:].split()
        if len(parts) < 5:
            continue
        old_mode, new_mode, status = parts[0], parts[1], parts[4]
        paths: list[str] = []
        if status.startswith(("R", "C")) and i + 1 < len(tokens):
            paths.extend([tokens[i], tokens[i + 1]])
            i += 2
        elif i < len(tokens):
            paths.append(tokens[i])
            i += 1
        entries.append((old_mode, new_mode, status, paths))
    return entries


class WorktreeSandbox:
    """Creates an isolated detached git worktree so the main working tree stays untouched."""

    def __init__(self, repo_root: Path, *, ref: str = "HEAD") -> None:
        cleaned_ref = ref.strip()
        if not cleaned_ref or cleaned_ref.startswith("-"):
            raise ForgeError(
                f"Invalid git worktree ref {ref!r}: ref must be non-empty and cannot start with '-'."
            )
        self.repo_root = repo_root.resolve()
        self.ref = cleaned_ref
        self._base_commit: str = "HEAD"
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self.worktree_path: Path | None = None

    def _run_git(
        self, args: list[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        target_cwd = cwd or self.repo_root
        cmd = ["git"]
        cmd.extend(["-c", f"safe.directory={self.repo_root.as_posix()}"])
        if self.worktree_path is not None:
            cmd.extend(["-c", f"safe.directory={self.worktree_path.resolve().as_posix()}"])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            cwd=str(target_cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60.0,
            check=False,
        )

    def create(self) -> Path:
        """Create and return the isolated worktree directory."""
        if self.worktree_path is not None:
            return self.worktree_path
        if not (self.repo_root / ".git").exists():
            raise ForgeError(
                f"Cannot create worktree sandbox: {self.repo_root} is not a git repository.",
                hint="Initialize git and commit a baseline before using --worktree.",
            )
        self._temp_dir = tempfile.TemporaryDirectory(prefix="forge_wt_")
        target = Path(self._temp_dir.name) / "repo"
        proc = self._run_git(["worktree", "add", "--detach", str(target), self.ref])
        if proc.returncode != 0:
            self._temp_dir.cleanup()
            self._temp_dir = None
            raise ForgeError(
                f"Failed to create git worktree: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        self.worktree_path = target
        rev_proc = self._run_git(["rev-parse", "HEAD"], cwd=self.worktree_path)
        self._base_commit = rev_proc.stdout.strip() if rev_proc.returncode == 0 else "HEAD"
        return target

    def _run_git_bytes(
        self, args: list[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        target_cwd = cwd or self.repo_root
        cmd = ["git"]
        cmd.extend(["-c", f"safe.directory={self.repo_root.as_posix()}"])
        if self.worktree_path is not None:
            cmd.extend(["-c", f"safe.directory={self.worktree_path.resolve().as_posix()}"])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            cwd=str(target_cwd),
            capture_output=True,
            timeout=60.0,
            check=False,
        )

    def diff(self) -> str:
        """Return unified diff of all changes made inside the worktree against baseline commit."""
        if self.worktree_path is None:
            return ""
        proc = self._run_git(
            [
                "-c",
                "core.quotepath=false",
                "-c",
                "diff.noprefix=false",
                "-c",
                "diff.mnemonicPrefix=false",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                self._base_commit,
            ],
            cwd=self.worktree_path,
        )
        if proc.returncode != 0:
            raise ForgeError(f"git diff failed in worktree: {proc.stderr.strip()}")
        return proc.stdout

    def diff_bytes(self) -> bytes:
        """Return raw unified diff bytes preserving exact line endings for `git apply`."""
        if self.worktree_path is None:
            return b""
        proc = self._run_git_bytes(
            [
                "-c",
                "core.quotepath=false",
                "-c",
                "diff.noprefix=false",
                "-c",
                "diff.mnemonicPrefix=false",
                "diff",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                self._base_commit,
            ],
            cwd=self.worktree_path,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ForgeError(f"git diff failed in worktree: {err}")
        return proc.stdout

    def apply_to_main(self) -> bool:
        """Safely verify and apply the worktree diff back onto repo_root.

        Returns True if changes were applied, False if the diff was empty.
        Raises ForgeError if any target path is protected, introduces symlinks,
        or `git apply --check` fails.
        """
        if self.worktree_path is None:
            return False
        raw_status = self._run_git_bytes(
            [
                "-c",
                "core.quotepath=false",
                "diff",
                "--raw",
                "-z",
                "--no-abbrev",
                "--no-ext-diff",
                "--no-textconv",
                self._base_commit,
            ],
            cwd=self.worktree_path,
        )
        if raw_status.returncode != 0:
            err = raw_status.stderr.decode("utf-8", errors="replace").strip()
            raise ForgeError(f"Failed to inspect worktree diff entries: {err}")
        for old_mode, new_mode, _status, entry_paths in _parse_raw_diff_entries(raw_status.stdout):
            if new_mode == "120000" or old_mode == "120000":
                raise ForgeError(
                    f"Refusing to apply worktree diff containing symlink change: {entry_paths}"
                )
            for rel_path in entry_paths:
                blocked, reason = is_protected_write_path(rel_path)
                if blocked:
                    raise ForgeError(
                        f"Refusing to apply worktree diff to protected path: {rel_path} ({reason})"
                    )
        raw_diff = self.diff_bytes()
        if not raw_diff.strip():
            return False
        patch_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", suffix=".patch", delete=False
            ) as patch_file:
                patch_path = Path(patch_file.name)
                patch_file.write(raw_diff)
            check_proc = self._run_git(["apply", "--check", str(patch_path)], cwd=self.repo_root)
            if check_proc.returncode != 0:
                raise ForgeError(
                    f"Worktree diff failed conflict check against main repo: {check_proc.stderr.strip()}"
                )
            apply_proc = self._run_git(["apply", str(patch_path)], cwd=self.repo_root)
            if apply_proc.returncode != 0:
                raise ForgeError(
                    f"Failed to apply worktree diff to main repo: {apply_proc.stderr.strip()}"
                )
            return True
        finally:
            if patch_path is not None:
                with contextlib.suppress(OSError):
                    patch_path.unlink(missing_ok=True)

    def cleanup(self) -> None:
        """Remove the isolated worktree and clean up temp directory."""
        if self.worktree_path is not None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self._run_git(["worktree", "remove", "--force", str(self.worktree_path)])
            self.worktree_path = None
        if self._temp_dir is not None:
            with contextlib.suppress(OSError):
                self._temp_dir.cleanup()
            self._temp_dir = None
        # Best-effort prune metadata for removed temp worktree.
        if shutil.which("git") and (self.repo_root / ".git").exists():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self._run_git(["worktree", "prune"])

    def __enter__(self) -> Path:
        return self.create()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.cleanup()
