"""Context compaction preserving required execution invariants."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ConversationState(BaseModel):
    """Invariants that MUST survive context compaction."""

    task: str
    constraints: list[str] = Field(default_factory=list)
    chosen_plan: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    commands_run: list[str] = Field(default_factory=list)
    latest_error: str = ""
    verification_status: str = "UNVERIFIED"


def compact_history(
    state: ConversationState,
    history_entries: list[str],
    *,
    max_chars: int = 8000,
    keep_recent: int = 4,
) -> str:
    """Compact older history while strictly preserving all execution invariants."""
    parts: list[str] = [
        "=== INVARIANTS (PRESERVED) ===",
        f"TASK: {state.task}",
    ]
    if state.constraints:
        parts.append("CONSTRAINTS: " + "; ".join(state.constraints))
    if state.chosen_plan:
        parts.append(
            "PLAN:\n" + "\n".join(f"  {i}. {step}" for i, step in enumerate(state.chosen_plan, 1))
        )
    if state.files_changed:
        parts.append("FILES_CHANGED: " + ", ".join(sorted(set(state.files_changed))))
    if state.commands_run:
        recent_cmds = state.commands_run[-10:]
        parts.append("COMMANDS_RUN: " + " | ".join(recent_cmds))
    if state.latest_error:
        parts.append(f"LATEST_ERROR:\n{state.latest_error[-2500:]}")
    parts.append(f"VERIFICATION_STATUS: {state.verification_status}")

    header = "\n".join(parts)
    if not history_entries:
        return header[:max_chars] if len(header) > max_chars else header

    remaining = max_chars - len(header) - 80
    recent = history_entries[-keep_recent:] if keep_recent > 0 else []
    older_count = max(0, len(history_entries) - len(recent))

    if remaining <= 0:
        return header[:max_chars] if len(header) > max_chars else header

    recent_block_lines: list[str] = []
    if older_count > 0:
        recent_block_lines.append(f"=== HISTORY ({older_count} older events compacted) ===")
    else:
        recent_block_lines.append("=== RECENT HISTORY ===")

    used = sum(len(x) + 1 for x in recent_block_lines)
    kept_lines: list[str] = []
    for entry in reversed(recent):
        cost = len(entry) + 1
        if used + cost > remaining:
            # Truncate single oversized entry if nothing else kept yet.
            if not kept_lines and remaining > 120:
                kept_lines.append(entry[: max(60, remaining - used - 20)] + "...[compacted]")
            break
        kept_lines.append(entry)
        used += cost

    kept_lines.reverse()
    recent_block_lines.extend(kept_lines)
    return header + "\n\n" + "\n".join(recent_block_lines)
