"""Hard budget choke point enforcing steps, repairs, wall time, tokens, and optional cost caps."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from forge.config import ForgeConfig
from forge.errors import BudgetExceededError
from forge.types import BudgetSnapshot, ModelResponse


@dataclass(frozen=True)
class BudgetLimits:
    max_steps: int
    max_repairs: int
    max_wall_time_seconds: int
    max_tokens_per_run: int
    max_prompt_tokens: int
    max_completion_tokens: int
    max_cost_usd: float  # 0 = disabled unless provider reports cost

    @classmethod
    def from_config(cls, config: ForgeConfig) -> BudgetLimits:
        return cls(
            max_steps=config.max_steps,
            max_repairs=config.max_repairs,
            max_wall_time_seconds=config.max_wall_time_seconds,
            max_tokens_per_run=config.max_tokens_per_run,
            max_prompt_tokens=config.max_prompt_tokens,
            max_completion_tokens=config.max_completion_tokens,
            max_cost_usd=config.max_cost_usd,
        )


class BudgetGuard:
    """Tracks resource usage and raises BudgetExceededError before violating any limit."""

    def __init__(
        self,
        session_id: str,
        limits: BudgetLimits,
        *,
        initial: BudgetSnapshot | None = None,
    ) -> None:
        self.session_id = session_id
        self.limits = limits
        self._lock = threading.Lock()
        self._start_monotonic = time.monotonic()
        if initial is not None:
            self._snapshot = initial.model_copy(deep=True)
            self._prior_wall_time = initial.wall_time_seconds
        else:
            self._snapshot = BudgetSnapshot(session_id=session_id)
            self._prior_wall_time = 0.0

    def _snapshot_unlocked(self) -> BudgetSnapshot:
        elapsed = self._prior_wall_time + (time.monotonic() - self._start_monotonic)
        snap = self._snapshot.model_copy(deep=True)
        snap.wall_time_seconds = round(elapsed, 3)
        return snap

    def snapshot(self) -> BudgetSnapshot:
        """Return a fresh copy of current usage including elapsed wall time."""
        with self._lock:
            return self._snapshot_unlocked()

    def check_wall_time(self) -> None:
        elapsed = self.snapshot().wall_time_seconds
        if elapsed >= self.limits.max_wall_time_seconds:
            raise BudgetExceededError(
                f"Wall time budget exceeded ({elapsed:.1f}s >= {self.limits.max_wall_time_seconds}s)."
            )

    def check_step(self) -> None:
        with self._lock:
            snap = self._snapshot_unlocked()
            if snap.wall_time_seconds >= self.limits.max_wall_time_seconds:
                raise BudgetExceededError(
                    f"Wall time budget exceeded ({snap.wall_time_seconds:.1f}s >= {self.limits.max_wall_time_seconds}s)."
                )
            if snap.steps_used >= self.limits.max_steps:
                raise BudgetExceededError(
                    f"Step budget exceeded ({snap.steps_used} >= {self.limits.max_steps})."
                )

    def consume_step(self) -> None:
        with self._lock:
            snap = self._snapshot_unlocked()
            if snap.wall_time_seconds >= self.limits.max_wall_time_seconds:
                raise BudgetExceededError(
                    f"Wall time budget exceeded ({snap.wall_time_seconds:.1f}s >= {self.limits.max_wall_time_seconds}s)."
                )
            if snap.steps_used >= self.limits.max_steps:
                raise BudgetExceededError(
                    f"Step budget exceeded ({snap.steps_used} >= {self.limits.max_steps})."
                )
            self._snapshot.steps_used += 1

    def check_repair(self) -> None:
        with self._lock:
            snap = self._snapshot_unlocked()
            if snap.wall_time_seconds >= self.limits.max_wall_time_seconds:
                raise BudgetExceededError(
                    f"Wall time budget exceeded ({snap.wall_time_seconds:.1f}s >= {self.limits.max_wall_time_seconds}s)."
                )
            if snap.repairs_used >= self.limits.max_repairs:
                raise BudgetExceededError(
                    f"Repair budget exceeded ({snap.repairs_used} >= {self.limits.max_repairs})."
                )

    def consume_repair(self) -> None:
        with self._lock:
            snap = self._snapshot_unlocked()
            if snap.wall_time_seconds >= self.limits.max_wall_time_seconds:
                raise BudgetExceededError(
                    f"Wall time budget exceeded ({snap.wall_time_seconds:.1f}s >= {self.limits.max_wall_time_seconds}s)."
                )
            if snap.repairs_used >= self.limits.max_repairs:
                raise BudgetExceededError(
                    f"Repair budget exceeded ({snap.repairs_used} >= {self.limits.max_repairs})."
                )
            self._snapshot.repairs_used += 1

    def check_before_model_call(self, estimated_prompt_tokens: int = 0) -> None:
        """Mandatory choke point called before EVERY model invocation."""
        with self._lock:
            snap = self._snapshot_unlocked()
            if snap.wall_time_seconds >= self.limits.max_wall_time_seconds:
                raise BudgetExceededError(
                    f"Wall time budget exceeded ({snap.wall_time_seconds:.1f}s >= {self.limits.max_wall_time_seconds}s)."
                )
            if snap.total_tokens >= self.limits.max_tokens_per_run:
                raise BudgetExceededError(
                    f"Total token budget exceeded ({snap.total_tokens} >= {self.limits.max_tokens_per_run})."
                )
            if estimated_prompt_tokens > self.limits.max_prompt_tokens:
                raise BudgetExceededError(
                    f"Prompt token estimate ({estimated_prompt_tokens}) exceeds MAX_PROMPT_TOKENS ({self.limits.max_prompt_tokens})."
                )
            if snap.total_tokens + estimated_prompt_tokens > self.limits.max_tokens_per_run:
                raise BudgetExceededError(
                    f"Estimated call tokens ({snap.total_tokens + estimated_prompt_tokens}) would exceed MAX_TOKENS_PER_RUN ({self.limits.max_tokens_per_run})."
                )
            if self.limits.max_cost_usd > 0 and snap.cost_usd >= self.limits.max_cost_usd:
                raise BudgetExceededError(
                    f"Cost budget exceeded (${snap.cost_usd:.6f} >= ${self.limits.max_cost_usd:.6f})."
                )

    def record_model_response(self, response: ModelResponse) -> None:
        """Accumulate actual (or best-effort estimated) usage from a model response."""
        with self._lock:
            self._snapshot.prompt_tokens += max(0, response.prompt_tokens)
            self._snapshot.completion_tokens += max(0, response.completion_tokens)
            total = response.total_tokens or (response.prompt_tokens + response.completion_tokens)
            self._snapshot.total_tokens += max(0, total)
            if response.cost_usd is not None:
                self._snapshot.cost_usd += max(0.0, response.cost_usd)
