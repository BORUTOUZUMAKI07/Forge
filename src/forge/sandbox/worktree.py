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


def _extract_diff_paths(raw_diff: bytes) -> list[str]:
    """Extract target file paths from unified git diff headers."""
    paths: list[str] = []
    text = raw_diff.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip().strip('"')
            if target == "/dev/null":
                continue
            if target.startswith("b/"):
                target = target[2:]
            paths.append(target)
        elif line.startswith("--- "):
            target = line[4:].strip().strip('"')
            if target == "/dev/null":
                continue
            if target.startswith("a/"):
                target = target[2:]
            paths.append(target)
    return list(dict.fromkeys(paths))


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
        """Return unified diff of all changes made inside the worktree."""
        if self.worktree_path is None:
            return ""
        proc = self._run_git(["diff", "HEAD"], cwd=self.worktree_path)
        return proc.stdout if proc.returncode == 0 else ""

    def diff_bytes(self) -> bytes:
        """Return raw unified diff bytes preserving exact line endings for `git apply`."""
        if self.worktree_path is None:
            return b""
        proc = self._run_git_bytes(["diff", "HEAD", "--binary"], cwd=self.worktree_path)
        return proc.stdout if proc.returncode == 0 else b""

    def apply_to_main(self) -> bool:
        """Safely verify and apply the worktree diff back onto repo_root.

        Returns True if changes were applied, False if the diff was empty.
        Raises ForgeError if any target path is protected or `git apply --check` fails.
        """
        raw_diff = self.diff_bytes()
        if not raw_diff.strip():
            return False
        for rel_path in _extract_diff_paths(raw_diff):
            blocked, reason = is_protected_write_path(rel_path)
            if blocked:
                raise ForgeError(
                    f"Refusing to apply worktree diff to protected path: {rel_path} ({reason})"
                )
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
