"""Parallel multi-task runner using isolated temporary git worktrees."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from forge.agent.loop import AgentCallbacks, AgentRunner
from forge.config import ForgeConfig
from forge.safety.redact import redact_text
from forge.sandbox.worktree import WorktreeSandbox
from forge.types import RunMode, VerdictStatus


class ParallelTaskSpec(BaseModel):
    """One task dispatched in parallel inside its own isolated git worktree."""

    id: str
    task: str
    verify_command: str = ""
    mode: str = "edit"
    apply_on_pass: bool = False


class ParallelTaskResult(BaseModel):
    """Honest outcome of one parallel worktree task."""

    id: str
    task: str
    session_id: str = ""
    status: str
    reason: str = ""
    wall_time_seconds: float = 0.0
    total_tokens: int = 0
    changed_files: list[str] = Field(default_factory=list)
    diff_summary: str = ""
    applied_to_main: bool = False


def run_parallel_tasks(
    repo_root: Path,
    tasks: list[ParallelTaskSpec],
    *,
    config: ForgeConfig,
    max_workers: int = 3,
    gateway: Any = None,
    explicit_approve_ask: bool = False,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[ParallelTaskResult], None] | None = None,
) -> list[ParallelTaskResult]:
    """Run up to `max_workers` tasks concurrently in isolated temporary git worktrees.

    Each task gets its own temporary worktree, its own `.forge/lock`, and its own
    `AgentRunner` instance so tasks cannot clobber each other or the main working tree.
    Concurrent `apply_on_pass` merges are serialized behind a shared `apply_lock`.
    """
    resolved_root = repo_root.resolve()
    capped_workers = max(1, min(int(max_workers), 5, max(1, len(tasks))))
    apply_lock = threading.Lock()

    def _run_one(spec: ParallelTaskSpec) -> ParallelTaskResult:
        t0 = time.perf_counter()
        if cancel_event is not None and cancel_event.is_set():
            return ParallelTaskResult(
                id=spec.id,
                task=redact_text(spec.task),
                status=VerdictStatus.CANCELLED.value,
                reason="Cancelled before worktree start.",
                wall_time_seconds=0.0,
            )
        wt = WorktreeSandbox(resolved_root)
        wt_path: Path | None = None
        runner: AgentRunner | None = None
        try:
            wt_path = wt.create()
            task_cfg = config.model_copy(
                update={
                    "verify_command": spec.verify_command or config.verify_command,
                    "forge_mode": RunMode(spec.mode.lower()),
                }
            )
            runner = AgentRunner(
                config=task_cfg,
                repo_root=wt_path,
                gateway=gateway,
                callbacks=AgentCallbacks(),
                explicit_approve_ask=explicit_approve_ask,
                cancel_event=cancel_event,
            )
            verdict = runner.run(
                spec.task,
                mode=RunMode(spec.mode.lower()),
                verify_command=spec.verify_command or None,
            )
            applied = False
            if spec.apply_on_pass and verdict.status == VerdictStatus.VERIFIED_PASS:
                try:
                    with apply_lock:
                        wt.apply_to_main()
                    applied = True
                except Exception as apply_exc:
                    return ParallelTaskResult(
                        id=spec.id,
                        task=redact_text(spec.task),
                        session_id=verdict.session_id,
                        status=verdict.status.value,
                        reason=f"{verdict.reason} (apply-to-main skipped: {redact_text(str(apply_exc))})",
                        wall_time_seconds=round(time.perf_counter() - t0, 3),
                        total_tokens=verdict.total_tokens,
                        changed_files=list(verdict.changed_files),
                        diff_summary=redact_text(verdict.diff_summary[:6000]),
                        applied_to_main=False,
                    )
            return ParallelTaskResult(
                id=spec.id,
                task=redact_text(spec.task),
                session_id=verdict.session_id,
                status=verdict.status.value,
                reason=redact_text(verdict.reason),
                wall_time_seconds=round(time.perf_counter() - t0, 3),
                total_tokens=verdict.total_tokens,
                changed_files=list(verdict.changed_files),
                diff_summary=redact_text(verdict.diff_summary[:6000]),
                applied_to_main=applied,
            )
        except Exception as exc:
            return ParallelTaskResult(
                id=spec.id,
                task=redact_text(spec.task),
                status=VerdictStatus.FAILED.value,
                reason=redact_text(f"{type(exc).__name__}: {exc}"),
                wall_time_seconds=round(time.perf_counter() - t0, 3),
            )
        finally:
            if runner is not None:
                runner.close()
            if wt_path is not None:
                wt.cleanup()

    if not tasks:
        return []
    results_by_idx: dict[int, ParallelTaskResult] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=capped_workers) as pool:
        futures = {pool.submit(_run_one, spec): idx for idx, spec in enumerate(tasks)}
        for fut in concurrent.futures.as_completed(futures):
            idx = futures[fut]
            res = fut.result()
            results_by_idx[idx] = res
            if on_progress is not None:
                on_progress(res)
    return [results_by_idx[i] for i in range(len(tasks))]
