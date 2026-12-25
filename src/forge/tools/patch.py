"""Safe, atomic unified-diff patch parser and applier."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forge.errors import PatchError, PolicyError
from forge.safety.path_policy import assert_write_allowed
from forge.safety.workspace import WorkspaceJail
from forge.tools.base import Tool, ToolContext
from forge.types import RunMode, ToolResult

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MAX_PATCH_BYTES = 512_000
MAX_PATCH_FILES = 25
MAX_PATCH_HUNKS = 100


@dataclass
class PatchHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[str] = field(default_factory=list)


@dataclass
class FilePatch:
    old_path: str
    new_path: str
    hunks: list[PatchHunk] = field(default_factory=list)

    @property
    def is_new_file(self) -> bool:
        return self.old_path == "/dev/null"

    @property
    def is_delete_file(self) -> bool:
        return self.new_path == "/dev/null"

    @property
    def target_path(self) -> str:
        raw = self.old_path if self.is_delete_file else self.new_path
        return _strip_diff_prefix(raw)


def _strip_diff_prefix(path: str) -> str:
    cleaned = path.strip().split("\t", 1)[0].strip()
    if cleaned.startswith(("a/", "b/")):
        return cleaned[2:]
    return cleaned


def parse_unified_diff(diff_text: str) -> list[FilePatch]:
    """Parse standard unified diff text into a list of FilePatch objects."""
    if not diff_text.strip():
        raise PatchError("Empty unified diff.")

    raw_lines = diff_text.replace("\r\n", "\n").split("\n")
    patches: list[FilePatch] = []
    i = 0
    n = len(raw_lines)

    while i < n:
        line = raw_lines[i]
        if line.startswith("--- "):
            old_path = line[4:].strip().split("\t", 1)[0]
            if i + 1 >= n or not raw_lines[i + 1].startswith("+++ "):
                raise PatchError(f"Missing '+++ ' header after '{line}'.")
            new_path = raw_lines[i + 1][4:].strip().split("\t", 1)[0]
            file_patch = FilePatch(old_path=old_path, new_path=new_path)
            i += 2

            while i < n:
                hline = raw_lines[i]
                if hline.startswith("@@ "):
                    m = _HUNK_RE.match(hline)
                    if not m:
                        raise PatchError(f"Malformed hunk header: {hline}")
                    old_start = int(m.group(1))
                    old_count = int(m.group(2)) if m.group(2) is not None else 1
                    new_start = int(m.group(3))
                    new_count = int(m.group(4)) if m.group(4) is not None else 1
                    hunk = PatchHunk(
                        old_start=old_start,
                        old_count=old_count,
                        new_start=new_start,
                        new_count=new_count,
                    )
                    old_left = old_count
                    new_left = new_count
                    i += 1
                    while i < n:
                        cline = raw_lines[i]
                        # Only break for a new header once the hunk's expected line counts are met
                        # (deleting a SQL `-- comment` produces `--- comment` inside the hunk!).
                        if (
                            old_left <= 0
                            and new_left <= 0
                            and cline.startswith(("@@ ", "--- ", "diff --git "))
                        ):
                            break
                        if cline.startswith("\\ No newline at end of file"):
                            i += 1
                            continue
                        if cline == "" and i == n - 1:
                            # Trailing newline split artifact
                            i += 1
                            break
                        if cline.startswith((" ", "+", "-")):
                            hunk.lines.append(cline)
                            if cline.startswith(" "):
                                old_left -= 1
                                new_left -= 1
                            elif cline.startswith("-"):
                                old_left -= 1
                            else:
                                new_left -= 1
                            i += 1
                        else:
                            # Unexpected non-diff line inside hunk
                            raise PatchError(f"Unexpected line in hunk: {cline!r}")
                    file_patch.hunks.append(hunk)
                elif hline.startswith(("diff --git ", "--- ")):
                    break
                elif hline == "":
                    i += 1
                else:
                    raise PatchError(f"Unexpected line between hunks: {hline!r}")

            if not file_patch.hunks:
                raise PatchError(f"File patch for '{file_patch.target_path}' has no hunks.")
            patches.append(file_patch)
        else:
            i += 1

    if not patches:
        raise PatchError(
            "No file diffs found. Expected standard unified diff starting with '--- ' / '+++ '."
        )
    return patches


def _apply_hunks(original_lines: list[str], hunks: list[PatchHunk], rel_path: str) -> list[str]:
    result: list[str] = []
    cursor = 0

    for h_idx, hunk in enumerate(hunks, start=1):
        expected_old = [line[1:] for line in hunk.lines if line.startswith((" ", "-"))]
        target_idx = max(0, hunk.old_start - 1)

        if target_idx < cursor:
            raise PatchError(
                f"{rel_path} hunk #{h_idx}: overlapping hunk at line {hunk.old_start}."
            )

        # Strict match at expected line; if shifted slightly, check if unique nearby.
        match_idx: int | None = None
        if expected_old:
            end_idx = target_idx + len(expected_old)
            if (
                end_idx <= len(original_lines)
                and original_lines[target_idx:end_idx] == expected_old
            ):
                match_idx = target_idx
            else:
                # Search forward/backward within small offset for minor line-number drift.
                candidates: list[int] = []
                search_start = max(cursor, target_idx - 25)
                search_end = min(len(original_lines) - len(expected_old), target_idx + 25)
                for cand in range(search_start, max(search_start, search_end) + 1):
                    if original_lines[cand : cand + len(expected_old)] == expected_old:
                        candidates.append(cand)
                if len(candidates) == 1:
                    match_idx = candidates[0]
        else:
            # Pure insertion hunk (old_count == 0)
            match_idx = min(target_idx, len(original_lines))

        if match_idx is None:
            actual_slice = original_lines[target_idx : target_idx + max(1, len(expected_old))]
            exp_preview = " | ".join(expected_old[:3])[:160]
            got_preview = " | ".join(actual_slice[:3])[:160]
            raise PatchError(
                f"{rel_path} hunk #{h_idx}: context mismatch around line {hunk.old_start} "
                f"(expected: {exp_preview!r}; found: {got_preview!r})."
            )

        result.extend(original_lines[cursor:match_idx])
        for line in hunk.lines:
            prefix = line[0]
            content = line[1:]
            if prefix in (" ", "+"):
                result.append(content)
        cursor = match_idx + len(expected_old)

    result.extend(original_lines[cursor:])
    return result


def apply_unified_diff_atomic(
    diff_text: str,
    jail: WorkspaceJail,
    *,
    dry_run: bool = False,
    allow_lockfiles: bool = False,
) -> list[str]:
    """Validate and apply a unified diff atomically across all files.

    Returns the list of modified/created/deleted repo-relative file paths.
    If ANY file path or hunk fails validation, NO files on disk are modified.
    """
    if len(diff_text.encode("utf-8")) > MAX_PATCH_BYTES:
        raise PatchError(f"Patch exceeds max allowed size ({MAX_PATCH_BYTES} bytes).")
    if "GIT binary patch" in diff_text or "\x00" in diff_text:
        raise PatchError("Binary patches are not allowed.")

    file_patches = parse_unified_diff(diff_text)
    if len(file_patches) > MAX_PATCH_FILES:
        raise PatchError(f"Patch touches too many files ({len(file_patches)} > {MAX_PATCH_FILES}).")
    total_hunks = sum(len(fp.hunks) for fp in file_patches)
    if total_hunks > MAX_PATCH_HUNKS:
        raise PatchError(f"Patch contains too many hunks ({total_hunks} > {MAX_PATCH_HUNKS}).")

    # Phase 1: validate and compute ALL target outputs in memory before touching disk.
    import os

    from forge.store.lock import atomic_write_bytes

    max_target_bytes = 5 * 1024 * 1024
    seen_targets: set[str] = set()
    staged_writes: list[tuple[Path, str, str, bool]] = []  # (abs_path, rel, new_content, delete)

    for fp in file_patches:
        rel_target = fp.target_path
        if not rel_target or rel_target == "/dev/null":
            raise PatchError("Patch contains invalid target path.")
        abs_target = jail.resolve(rel_target, must_exist=False)
        rel_norm = jail.relative(abs_target)
        dup_key = os.path.normcase(rel_norm) if os.name == "nt" else rel_norm
        if dup_key in seen_targets:
            raise PatchError(
                f"Patch contains duplicate entries targeting the same file: {rel_norm}"
            )
        seen_targets.add(dup_key)
        assert_write_allowed(rel_norm, allow_lockfiles=allow_lockfiles)

        if fp.is_new_file:
            if abs_target.exists():
                raise PatchError(f"Cannot create {rel_norm}: file already exists.")
            new_lines = _apply_hunks([], fp.hunks, rel_norm)
            new_content = "\n".join(new_lines) + ("\n" if new_lines else "")
            staged_writes.append((abs_target, rel_norm, new_content, False))
        elif fp.is_delete_file:
            if not abs_target.is_file():
                raise PatchError(f"Cannot delete {rel_norm}: file does not exist.")
            if abs_target.stat().st_size > max_target_bytes:
                raise PatchError(
                    f"Target file exceeds max patch size ({max_target_bytes} bytes): {rel_norm}"
                )
            raw_bytes = abs_target.read_bytes()
            if b"\x00" in raw_bytes[:4096]:
                raise PatchError(f"Cannot delete binary file via patch: {rel_norm}")
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            original = raw_bytes.decode("utf-8-sig" if has_bom else "utf-8", errors="strict")
            norm_orig = original.replace("\r\n", "\n")
            if norm_orig.endswith("\n"):
                norm_orig = norm_orig[:-1]
            orig_lines = norm_orig.split("\n") if norm_orig else []
            # Verify deletion context matches.
            _apply_hunks(orig_lines, fp.hunks, rel_norm)
            staged_writes.append((abs_target, rel_norm, "", True))
        else:
            if not abs_target.is_file():
                raise PatchError(f"Cannot patch {rel_norm}: file does not exist.")
            if abs_target.stat().st_size > max_target_bytes:
                raise PatchError(
                    f"Target file exceeds max patch size ({max_target_bytes} bytes): {rel_norm}"
                )
            raw_bytes = abs_target.read_bytes()
            if b"\x00" in raw_bytes[:4096]:
                raise PatchError(f"Cannot patch binary file: {rel_norm}")
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            original = raw_bytes.decode("utf-8-sig" if has_bom else "utf-8", errors="strict")
            uses_crlf = "\r\n" in original
            has_trailing_newline = original.endswith("\n")
            norm_orig = original.replace("\r\n", "\n")
            if norm_orig.endswith("\n"):
                norm_orig = norm_orig[:-1]
            orig_lines = norm_orig.split("\n") if norm_orig or original.endswith("\n") else []
            if original == "":
                orig_lines = []
            new_lines = _apply_hunks(orig_lines, fp.hunks, rel_norm)
            eol = "\r\n" if uses_crlf else "\n"
            new_content = eol.join(new_lines)
            if has_trailing_newline or (new_lines and original == ""):
                new_content += eol
            if has_bom:
                new_content = "\ufeff" + new_content
            staged_writes.append((abs_target, rel_norm, new_content, False))

    if dry_run:
        return [rel_norm for _, rel_norm, _, _ in staged_writes]

    # Phase 2: commit writes (all validations passed). Rollback raw bytes on unexpected I/O error.
    backups: list[tuple[Path, bytes | None]] = []
    changed_files: list[str] = []
    try:
        for abs_target, rel_norm, new_content, should_delete in staged_writes:
            prev_bytes = abs_target.read_bytes() if abs_target.is_file() else None
            backups.append((abs_target, prev_bytes))
            if should_delete:
                abs_target.unlink()
            else:
                abs_target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(abs_target, new_content.encode("utf-8"))
            changed_files.append(rel_norm)
    except OSError as exc:
        for abs_target, prev_bytes in reversed(backups):
            try:
                if prev_bytes is None:
                    if abs_target.exists():
                        abs_target.unlink()
                else:
                    atomic_write_bytes(abs_target, prev_bytes)
            except OSError:
                pass
        raise PatchError(f"I/O failure applying patch (rolled back): {exc}") from exc

    return changed_files


class ApplyPatchTool(Tool):
    name = "apply_patch"
    description = (
        "Apply a unified diff patch atomically inside the repository (preferred edit method)."
    )
    mutating = True

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "unified_diff": {"type": "string", "description": "Standard unified diff text."},
            },
            "required": ["unified_diff"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if ctx.mode == RunMode.ASK:
            raise PolicyError("apply_patch is blocked in ask mode.")
        diff_text = str(args.get("unified_diff", ""))
        if not diff_text.strip():
            return ToolResult(ok=False, error="unified_diff is required")
        changed = apply_unified_diff_atomic(diff_text, ctx.jail)
        return ToolResult(ok=True, data={"changed_files": changed, "count": len(changed)})
