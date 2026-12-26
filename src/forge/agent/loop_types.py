"""Shared callback/signal types and diff summary helper extracted from `forge.agent.loop`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from forge.types import AgentState, ModelResponse, VerificationResult


class _CancelledRun(Exception):
    """Internal signal raised when a cooperative `cancel_event` is set."""


@dataclass
class AgentCallbacks:
    """Optional streaming callbacks for CLI/TUI progress output."""

    on_state: Callable[[AgentState, str], None] = field(default=lambda s, r: None)
    on_plan: Callable[[list[str], str], None] = field(default=lambda p, s: None)
    on_tool: Callable[[str, bool, int, str], None] = field(default=lambda n, ok, ms, msg: None)
    on_verify: Callable[[VerificationResult], None] = field(default=lambda v: None)
    on_model: Callable[[ModelResponse], None] = field(default=lambda r: None)
    on_token: Callable[[str], None] = field(default=lambda d: None)
    on_info: Callable[[str], None] = field(default=lambda m: None)
    on_approve_plan: Callable[[list[str], str], tuple[bool, list[str] | None]] | None = None


def format_diff_stat(diff_text: str) -> str:
    """Return a concise +/- summary of a unified diff."""
    if not diff_text.strip():
        return "No changes."
    added = sum(
        1 for ln in diff_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    )
    removed = sum(
        1 for ln in diff_text.splitlines() if ln.startswith("-") and not ln.startswith("---")
    )
    files = sum(1 for ln in diff_text.splitlines() if ln.startswith("+++ "))
    return f"{files} file(s) changed, +{added} / -{removed} lines"
