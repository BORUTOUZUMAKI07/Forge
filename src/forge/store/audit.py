"""High-level audit recorder combining SQLite persistence and JSONL traces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from forge.safety.redact import redact_text
from forge.store.db import ForgeStore
from forge.store.traces import TraceWriter


class AuditLog:
    """Writes every significant event to both JSONL trace and (optionally) SQLite."""

    def __init__(
        self, *, trace_dir: Path, session_id: str, store: ForgeStore | None = None
    ) -> None:
        self.session_id = session_id
        self.store = store
        self.tracer = TraceWriter(trace_dir, session_id)

    def state_transition(self, from_state: str, to_state: str, reason: str = "") -> None:
        self.tracer.write(
            "state_transition",
            {"from": from_state, "to": to_state, "reason": reason},
        )

    def model_call(
        self,
        *,
        step_id: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cost_usd: float | None,
        latency_ms: int,
    ) -> None:
        if self.store is not None:
            self.store.record_model_call(
                session_id=self.session_id,
                step_id=step_id,
                provider=provider,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
            )
        self.tracer.write(
            "model_call",
            {
                "step_id": step_id,
                "provider": provider,
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "cost_usd": cost_usd,
                "latency_ms": latency_ms,
            },
        )

    def tool_call(
        self,
        *,
        step_id: str,
        tool_name: str,
        args: Any,
        result: Any,
        ok: bool,
        exit_code: int | None = None,
        duration_ms: int = 0,
    ) -> None:
        if self.store is not None:
            self.store.record_tool_call(
                session_id=self.session_id,
                step_id=step_id,
                tool_name=tool_name,
                args=args,
                result=result,
                ok=ok,
                exit_code=exit_code,
                duration_ms=duration_ms,
            )
        self.tracer.write(
            "tool_call",
            {
                "step_id": step_id,
                "tool_name": tool_name,
                "args": args,
                "ok": ok,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
            },
        )

    def command_result(
        self,
        *,
        command: str,
        exit_code: int,
        duration_ms: int,
        truncated: bool = False,
        output_tail: str = "",
    ) -> None:
        self.tracer.write(
            "command_result",
            {
                "command": command,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "truncated": truncated,
                "output_tail": redact_text(output_tail)[-1000:],
            },
        )

    def patch_applied(self, *, files: list[str], ok: bool, detail: str = "") -> None:
        self.tracer.write(
            "patch_applied",
            {"files": files, "ok": ok, "detail": detail},
        )

    def verification(self, *, status: str, reason: str, checks: list[dict[str, Any]]) -> None:
        self.tracer.write(
            "verification",
            {"status": status, "reason": reason, "checks": checks},
        )

    def verdict(self, *, status: str, reason: str, diff_summary: str = "") -> None:
        self.tracer.write(
            "verdict",
            {"status": status, "reason": reason, "diff_summary": diff_summary},
        )

    def error(self, message: str) -> None:
        self.tracer.write("error", {"message": message})
