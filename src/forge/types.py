"""Core typed models and enums shared across Forge."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


class RunMode(StrEnum):
    """Execution mode controlling edit and command permissions."""

    ASK = "ask"
    EDIT = "edit"
    AUTO = "auto"


class AgentState(StrEnum):
    """Explicit agent state machine states."""

    INTAKE = "INTAKE"
    CONTEXT = "CONTEXT"
    PLAN = "PLAN"
    EDIT = "EDIT"
    VERIFY = "VERIFY"
    REPAIR = "REPAIR"
    DONE = "DONE"
    FAILED = "FAILED"
    BUDGET_HIT = "BUDGET_HIT"
    CANCELLED = "CANCELLED"


class VerdictStatus(StrEnum):
    """Honest verification verdicts."""

    VERIFIED_PASS = "VERIFIED_PASS"
    FAILED = "FAILED"
    UNVERIFIED = "UNVERIFIED"
    BUDGET_HIT = "BUDGET_HIT"
    CANCELLED = "CANCELLED"


VERDICT_EXIT_CODES: dict[VerdictStatus, int] = {
    VerdictStatus.VERIFIED_PASS: 0,
    VerdictStatus.FAILED: 2,
    VerdictStatus.UNVERIFIED: 3,
    VerdictStatus.BUDGET_HIT: 4,
    VerdictStatus.CANCELLED: 3,
}


class CommandClass(StrEnum):
    """Safety classification for shell commands."""

    SAFE = "SAFE"
    ASK = "ASK"
    BLOCKED = "BLOCKED"


class Message(BaseModel):
    """Chat message sent to or received from a model provider."""

    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ModelResponse(BaseModel):
    """Standardized response returned by the model gateway."""

    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    latency_ms: int = 0
    raw_id: str | None = None
    tokens_estimated: bool = False


class ToolMeta(BaseModel):
    """Metadata attached to every tool execution result."""

    duration_ms: int = 0
    truncated: bool = False


class ToolResult(BaseModel):
    """Unified tool result contract."""

    ok: bool
    data: dict[str, Any] | list[Any] | str | int | float | bool | None = None
    error: str | None = None
    meta: ToolMeta = Field(default_factory=ToolMeta)


class CommandExecution(BaseModel):
    """Captured result from executing a shell command."""

    command: str
    cwd: str
    exit_code: int
    stdout_tail: str
    stderr_tail: str
    combined_tail: str
    duration_ms: int
    truncated: bool = False
    timed_out: bool = False


class VerificationCheck(BaseModel):
    """Result of a single verification command."""

    command: str
    kind: str = "test"
    exit_code: int
    passed: bool
    duration_ms: int
    output_tail: str
    missing_executable: bool = False
    timed_out: bool = False


class VerificationResult(BaseModel):
    """Aggregate verification outcome."""

    status: VerdictStatus
    reason: str
    checks: list[VerificationCheck] = Field(default_factory=list)
    total_duration_ms: int = 0


class BudgetSnapshot(BaseModel):
    """Live resource consumption counters for a session."""

    session_id: str
    steps_used: int = 0
    repairs_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    wall_time_seconds: float = 0.0
    cost_usd: float = 0.0


class AgentAction(BaseModel):
    """Structured action produced by the model during planning/editing."""

    action: str  # "plan" | "tool_calls" | "apply_patch" | "write_file" | "verify" | "done" | "fail"
    summary: str = ""
    plan: list[str] = Field(default_factory=list)
    unified_diff: str | None = None
    file_path: str | None = None
    file_content: str | None = None
    overwrite: bool = False
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    verify_command: str | None = None


class FinalVerdict(BaseModel):
    """Final auditable verdict for a Forge session."""

    session_id: str
    status: VerdictStatus
    reason: str
    verification: VerificationResult | None = None
    diff_summary: str = ""
    changed_files: list[str] = Field(default_factory=list)
    steps_used: int = 0
    repairs_used: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    wall_time_seconds: float = 0.0
    provider_unavailable: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
