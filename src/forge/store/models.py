"""Typed row models for the local SQLite store."""

from __future__ import annotations

from pydantic import BaseModel


class SessionRecord(BaseModel):
    id: str
    repo_root: str
    task: str
    mode: str
    status: str
    model: str
    fast_model: str
    verify_command: str
    created_at: str
    updated_at: str


class StepRecord(BaseModel):
    id: str
    session_id: str
    idx: int
    state: str
    input_json: str
    output_json: str
    error_text: str
    started_at: str
    ended_at: str


class ToolCallRecord(BaseModel):
    id: str
    session_id: str
    step_id: str
    tool_name: str
    args_json: str
    result_json: str
    ok: bool
    exit_code: int | None
    duration_ms: int
    created_at: str


class ModelCallRecord(BaseModel):
    id: str
    session_id: str
    step_id: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float | None
    latency_ms: int
    created_at: str


class BudgetRecord(BaseModel):
    session_id: str
    steps_used: int
    repairs_used: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    wall_time_seconds: float
    cost_usd: float


class ArtifactRecord(BaseModel):
    id: str
    session_id: str
    kind: str
    path: str
    content_json: str
    created_at: str


class VerdictRecord(BaseModel):
    session_id: str
    status: str
    reason: str
    verification_json: str
    diff_summary: str
    created_at: str
