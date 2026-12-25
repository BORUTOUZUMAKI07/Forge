"""Disk-backed transactional file snapshot and rollback manager (SRP, memory-safe)."""

from __future__ import annotations

import contextlib
import shutil
import tempfile
from pathlib import Path

from forge.errors import PatchError, WorkspaceEscapeError
from forge.safety.workspace import WorkspaceJail
from forge.tools.patch import parse_unified_diff


class RollbackManager:
    """Captures original files to temp backup storage before first mutation and restores on rollback."""

    def __init__(
        self,
        jail: WorkspaceJail,
        *,
        backup_root: Path | None = None,
        clean_untracked: bool = False,
    ) -> None:
        self._jail = jail
        self._backup_root = backup_root
        self._clean_untracked = clean_untracked
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        # Maps repo-relative path -> backup file Path (or None if file did not exist prior).
        self._backups: dict[str, Path | None] = {}
        # Tracks files mutated indirectly via run_command so rollback warns honestly.
        self._shell_mutated_files: set[str] = set()
        # Tracks files confirmed newly created (untracked) during run_command.
        self._untracked_shell_files: set[str] = set()

    def _ensure_temp_dir(self) -> Path:
        if self._temp_dir is None:
            if self._backup_root is not None:
                self._backup_root.mkdir(parents=True, exist_ok=True)
                self._temp_dir = tempfile.TemporaryDirectory(
                    prefix="rb_", dir=str(self._backup_root)
                )
            else:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="forge_rb_")
        return Path(self._temp_dir.name)

    def reset(self) -> None:
        """Clear all recorded backups and remove temporary backup files."""
        self._backups.clear()
        self._shell_mutated_files.clear()
        self._untracked_shell_files.clear()
        if self._temp_dir is not None:
            with contextlib.suppress(OSError):
                self._temp_dir.cleanup()
            self._temp_dir = None

    def record_shell_mutations(self, paths: list[str]) -> None:
        """Record files observed to change after a run_command call."""
        for p in paths:
            if p:
                self._shell_mutated_files.add(p)

    def record_shell_untracked(self, paths: list[str]) -> None:
        """Record files confirmed newly created (untracked) during a run_command call."""
        for p in paths:
            if p:
                self._untracked_shell_files.add(p)

    @property
    def shell_mutated_files(self) -> list[str]:
        return sorted(self._shell_mutated_files)

    @property
    def untracked_shell_files(self) -> list[str]:
        return sorted(self._untracked_shell_files)

    def cleanup(self) -> None:
        """Release temporary backup directory when run finishes."""
        self.reset()

    @property
    def tracked_files(self) -> list[str]:
        return sorted(self._backups.keys())

    def _key(self, rel: str) -> str:
        import os

        return os.path.normcase(rel) if os.name == "nt" else rel

    def snapshot_file(self, raw_path: str | Path) -> None:
        """Stream-copy original file to temp backup storage once before first write/delete."""
        try:
            resolved = self._jail.resolve(raw_path, must_exist=False)
            rel = self._jail.relative(resolved)
        except (WorkspaceEscapeError, OSError):
            return
        norm_key = self._key(rel)
        if any(self._key(existing) == norm_key for existing in self._backups):
            return
        if resolved.is_file():
            backup_dir = self._ensure_temp_dir()
            dest = backup_dir / f"{len(self._backups):04d}.bak"
            try:
                shutil.copy2(resolved, dest)
                self._backups[rel] = dest
            except OSError as exc:
                from forge.logging import get_logger

                get_logger("rollback").warning("Failed to snapshot %s: %s", rel, exc)
        else:
            self._backups[rel] = None

    def snapshot_diff_targets(self, unified_diff: str) -> None:
        """Snapshot every target file referenced by a unified diff before patching."""
        try:
            patches = parse_unified_diff(unified_diff)
        except PatchError:
            return
        for fp in patches:
            if fp.target_path and fp.target_path != "/dev/null":
                self.snapshot_file(fp.target_path)

    def rollback(self) -> list[str]:
        """Restore all snapshotted files from temp backups and remove newly created ones."""
        restored: list[str] = []
        for rel_path, backup_path in self._backups.items():
            try:
                resolved = self._jail.resolve(rel_path, must_exist=False)
                if backup_path is None:
                    if resolved.exists():
                        resolved.unlink()
                        restored.append(rel_path)
                elif backup_path.is_file():
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup_path, resolved)
                    restored.append(rel_path)
            except (WorkspaceEscapeError, OSError):
                continue
        if self._clean_untracked:
            backup_keys = {self._key(k) for k in self._backups}
            for rel_path in sorted(self._untracked_shell_files):
                if self._key(rel_path) in backup_keys:
                    continue
                try:
                    resolved = self._jail.resolve(rel_path, must_exist=False)
                    if resolved.is_file():
                        resolved.unlink()
                        restored.append(rel_path)
                except (WorkspaceEscapeError, OSError):
                    continue
        return restored
