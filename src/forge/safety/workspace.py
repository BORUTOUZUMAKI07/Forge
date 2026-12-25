"""Workspace jail preventing path traversal and symlink escapes."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from forge.errors import WorkspaceEscapeError


def _strip_win_extended_prefix(path: Path) -> Path:
    """Normalize Windows extended-length drive paths (`\\\\?\\C:\\...`) to regular drive paths."""
    raw = str(path)
    if raw.startswith("\\\\?\\") and len(raw) >= 6 and raw[5] == ":":
        return Path(raw[4:])
    return path


class WorkspaceJail:
    """Resolves paths strictly inside repo_root (plus any explicit allowed extra paths)."""

    def __init__(self, repo_root: Path, *, allow_paths: Iterable[Path] | None = None) -> None:
        self.repo_root = _strip_win_extended_prefix(repo_root.resolve())
        self.allowed_roots: list[Path] = [self.repo_root]
        if allow_paths:
            for p in allow_paths:
                resolved = _strip_win_extended_prefix(p.resolve())
                if resolved not in self.allowed_roots:
                    self.allowed_roots.append(resolved)

    def _is_within(self, candidate: Path, root: Path) -> bool:
        try:
            _strip_win_extended_prefix(candidate).relative_to(_strip_win_extended_prefix(root))
            return True
        except ValueError:
            return False

    def resolve(self, raw_path: str | Path, *, must_exist: bool = False) -> Path:
        """Resolve a relative or absolute path strictly within the workspace jail.

        Uses Path.resolve(strict=False) which resolves symlinks along existing
        path components, blocking both `..` traversal and symlink escapes.
        """
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.repo_root / candidate

        # Also check symlink target for existing leaf / parent symlinks.
        resolved = _strip_win_extended_prefix(candidate.resolve(strict=must_exist))
        if not any(self._is_within(resolved, root) for root in self.allowed_roots):
            raise WorkspaceEscapeError(
                f"Path escapes workspace root: {raw_path}",
                hint=f"Keep all paths inside {self.repo_root}",
            )
        return resolved

    def relative(self, path: Path) -> str:
        """Return POSIX-style relative path inside repo_root."""
        resolved = _strip_win_extended_prefix(path.resolve())
        try:
            return resolved.relative_to(self.repo_root).as_posix()
        except ValueError as exc:
            raise WorkspaceEscapeError(
                f"Path is outside repo root: {path}",
                hint=f"Expected path under {self.repo_root}",
            ) from exc

    def is_safe_path(self, raw_path: str | Path) -> bool:
        """Return True iff raw_path resolves within the workspace jail."""
        try:
            self.resolve(raw_path)
            return True
        except (WorkspaceEscapeError, OSError):
            return False
