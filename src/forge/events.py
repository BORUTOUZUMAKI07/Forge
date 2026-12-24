"""Unified typed event model for Forge CLI, TUI, JSONL traces, and `forge exec --json`."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from forge.types import utc_now_iso


class BaseAgentEvent(BaseModel):
    schema_version: str = "1.0"
    ts: str = Field(default_factory=utc_now_iso)
    session_id: str = ""


class ModelDeltaEvent(BaseAgentEvent):
    type: Literal["model_delta"] = "model_delta"
    delta: str


class ToolCallRequestedEvent(BaseAgentEvent):
    type: Literal["tool_call_requested"] = "tool_call_requested"
    tool_name: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResultEvent(BaseAgentEvent):
    type: Literal["tool_result"] = "tool_result"
    tool_name: str
    ok: bool
    duration_ms: int = 0
    error: str | None = None


class ApprovalNeededEvent(BaseAgentEvent):
    type: Literal["approval_needed"] = "approval_needed"
    action: str
    resource: str
    rule_source: str
    reason: str


class VerifierEvent(BaseAgentEvent):
    type: Literal["verifier_result"] = "verifier_result"
    status: str
    reason: str


class StateTransitionEvent(BaseAgentEvent):
    type: Literal["state_transition"] = "state_transition"
    from_state: str
    to_state: str
    reason: str = ""


class VerdictEvent(BaseAgentEvent):
    type: Literal["verdict"] = "verdict"
    status: str
    reason: str
    exit_code: int
    total_tokens: int = 0
    wall_time_seconds: float = 0.0
