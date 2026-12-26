"""Main explicit agent execution loop with checkpointing, repair, resume, and cancel."""

from __future__ import annotations

import contextlib
import hashlib
import json
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forge.agent.executor import ActionExecutor
from forge.agent.planner import generate_plan
from forge.agent.prompts import EDIT_INSTRUCTIONS, SYSTEM_PROMPT, parse_agent_action
from forge.agent.repair import generate_repair
from forge.agent.rollback import RollbackManager
from forge.agent.state_machine import StateMachine
from forge.agent.verdict import build_final_verdict
from forge.agent.walkthrough import write_walkthrough
from forge.config import ForgeConfig, resolve_forge_dir
from forge.context.assembler import ContextAssembler, ContextBundle
from forge.context.compaction import ConversationState, compact_history
from forge.errors import (
    BudgetExceededError,
    ConfigError,
    ForgeError,
    PolicyError,
    ProviderError,
)
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.gateway.cache import ResponseCache
from forge.gateway.cooldown import ProviderCooldown
from forge.gateway.native_tools import (
    make_assistant_tool_calls_message,
    make_tool_result_message,
)
from forge.gateway.router import ModelGateway, build_gateway
from forge.safety.approvals import ApprovalManager
from forge.safety.permissions import PermissionEngine
from forge.safety.policy import classify_command
from forge.safety.redact import redact_text
from forge.safety.workspace import WorkspaceJail
from forge.store.audit import AuditLog
from forge.store.db import ForgeStore
from forge.store.lock import FileLock
from forge.store.models import BudgetRecord
from forge.tools.base import ToolContext
from forge.tools.git_tools import get_changed_files, get_git_diff_text
from forge.tools.registry import ToolRegistry, build_default_registry
from forge.types import (
    AgentAction,
    AgentState,
    BudgetSnapshot,
    CommandClass,
    FinalVerdict,
    Message,
    ModelResponse,
    RunMode,
    VerdictStatus,
    VerificationResult,
    utc_now_iso,
)
from forge.verify.runner import Verifier, looks_like_verification_command

_EDIT_ALLOWED_ACTIONS = frozenset({"apply_patch", "write_file", "tool_calls", "verify", "fail"})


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


class AgentRunner:
    """Coordinates a single Forge coding session using focused collaborators (SRP/DIP)."""

    def __init__(
        self,
        *,
        config: ForgeConfig,
        repo_root: Path,
        gateway: ModelGateway | None = None,
        registry: ToolRegistry | None = None,
        verifier: Verifier | None = None,
        approvals: ApprovalManager | None = None,
        callbacks: AgentCallbacks | None = None,
        explicit_approve_ask: bool = False,
        docker_sandbox: object | None = None,
        in_subagent: bool = False,
        cooldown: ProviderCooldown | None = None,
        cancel_event: threading.Event | None = None,
        steer_queue: queue.Queue[str] | None = None,
    ) -> None:
        self.config = config
        self.repo_root = repo_root.resolve()
        self.forge_dir = resolve_forge_dir(self.repo_root, config)
        self.store = ForgeStore(self.forge_dir / "state.db")
        self.trace_dir = self.forge_dir / "traces"
        self.jail = WorkspaceJail(self.repo_root)
        self.rollback = RollbackManager(
            self.jail,
            backup_root=self.forge_dir / "snapshots",
            clean_untracked=config.rollback_clean_untracked,
        )
        self.registry = registry or build_default_registry(include_web=True)
        self.verifier = verifier or Verifier(
            timeout_seconds=config.verify_timeout_seconds,
            max_output_chars=config.max_tool_output_chars,
        )
        self.approvals = approvals or ApprovalManager()
        self.permissions = PermissionEngine(
            project_rules_path=self.forge_dir / "permissions.json",
            forge_dir=config.forge_dir,
        )
        self.callbacks = callbacks or AgentCallbacks()
        self.explicit_approve_ask = explicit_approve_ask
        self._docker_sandbox = docker_sandbox
        self._in_subagent = in_subagent
        self._injected_gateway = gateway
        self._owned_gateway: ModelGateway | None = None
        self._lsp_manager: Any = None
        self._cooldown = cooldown
        self._cancel_event = cancel_event
        self._steer_queue: queue.Queue[str] = (
            steer_queue if steer_queue is not None else queue.Queue()
        )
        self.assembler = ContextAssembler(
            max_context_chars=config.max_context_chars,
            max_prompt_tokens=config.max_prompt_tokens,
            forge_dir=config.forge_dir,
        )

    def steer(self, instruction: str) -> None:
        """Queue a live mid-turn steering instruction to inject before the next model turn."""
        cleaned = redact_text(instruction.strip())
        if cleaned:
            self._steer_queue.put(cleaned)

    def _drain_steering(self) -> list[str]:
        items: list[str] = []
        while True:
            try:
                items.append(self._steer_queue.get_nowait())
            except queue.Empty:
                break
        return items

    def close(self) -> None:
        if self._lsp_manager is not None:
            with contextlib.suppress(Exception):
                self._lsp_manager.close()
            self._lsp_manager = None
        if self._owned_gateway is not None:
            with contextlib.suppress(Exception):
                self._owned_gateway.close()
            self._owned_gateway = None
        self.store.close()

    def _build_gateway(self, budget_guard: BudgetGuard) -> ModelGateway:
        if self._injected_gateway is not None:
            self._injected_gateway.budget_guard = budget_guard
            return self._injected_gateway
        if self._owned_gateway is not None:
            with contextlib.suppress(Exception):
                self._owned_gateway.close()
        cache = ResponseCache(self.forge_dir / "cache", enabled=self.config.response_cache_enabled)
        gw = build_gateway(
            self.config, budget_guard=budget_guard, cache=cache, cooldown=self._cooldown
        )
        self._owned_gateway = gw
        return gw

    def _save_budget(self, guard: BudgetGuard) -> BudgetSnapshot:
        snap = guard.snapshot()
        self.store.upsert_budget(
            BudgetRecord(
                session_id=snap.session_id,
                steps_used=snap.steps_used,
                repairs_used=snap.repairs_used,
                prompt_tokens=snap.prompt_tokens,
                completion_tokens=snap.completion_tokens,
                total_tokens=snap.total_tokens,
                wall_time_seconds=snap.wall_time_seconds,
                cost_usd=snap.cost_usd,
            )
        )
        return snap

    def _save_checkpoint(
        self,
        *,
        session_id: str,
        state: AgentState,
        step_idx: int,
        plan: list[str],
        touched_files: list[str],
        commands_run: list[str],
        latest_error: str,
        history_entries: list[str],
        plan_only: bool,
        verify_command: str,
        mode: RunMode,
        verification_status: str,
        last_error_fp: str = "",
        same_error_count: int = 0,
    ) -> None:
        self.store.save_artifact(
            session_id=session_id,
            kind="checkpoint",
            content={
                "state": state.value,
                "step_idx": step_idx,
                "plan": plan,
                "touched_files": touched_files,
                "commands_run": commands_run,
                "latest_error": redact_text(latest_error[-4000:]),
                "history_entries": [redact_text(e[-600:]) for e in history_entries[-20:]],
                "plan_only": plan_only,
                "verify_command": verify_command,
                "mode": mode.value,
                "verification_status": verification_status,
                "last_error_fp": last_error_fp,
                "same_error_count": same_error_count,
            },
        )

    def _auto_prune_sessions(self) -> None:
        """Best-effort auto-prune of oldest terminal sessions and their trace files."""
        keep = self.config.max_stored_sessions
        if keep <= 0:
            return
        try:
            # Reserve one slot for the session about to be created so total <= keep.
            removed_ids = self.store.prune_old_sessions(keep_latest=max(0, keep - 1))
            for rid in removed_ids:
                for suffix in (".jsonl", ".jsonl.1"):
                    trace_file = self.trace_dir / f"{rid}{suffix}"
                    with contextlib.suppress(OSError):
                        trace_file.unlink(missing_ok=True)
            if removed_ids:
                self.callbacks.on_info(
                    f"Auto-pruned {len(removed_ids)} old session(s) (keeping latest {keep})."
                )
        except Exception:
            pass

    def _load_followup_context(self, parent_session_id: str) -> tuple[list[str], list[str], str]:
        """Load bounded prior session context (history, touched files, verify cmd) for follow-up."""
        parent = self.store.get_session(parent_session_id)
        if parent is None:
            raise ConfigError(
                f"Parent session not found: {parent_session_id}",
                hint="Check the session ID with `forge sessions`.",
            )
        if Path(parent.repo_root).resolve() != self.repo_root:
            raise ConfigError(
                f"Parent session {parent_session_id} belongs to repo {parent.repo_root}, "
                f"not {self.repo_root}.",
                hint="Pass the matching --repo path for follow-up.",
            )
        verdict_rec = self.store.get_verdict(parent_session_id)
        cp_art = self.store.get_latest_artifact(parent_session_id, "checkpoint")
        touched: list[str] = []
        prior_history: list[str] = []
        if cp_art is not None:
            try:
                cp = json.loads(cp_art.content_json)
                touched = list(cp.get("touched_files", []))[:25]
                prior_history = [str(e) for e in cp.get("history_entries", [])[-12:]]
            except (json.JSONDecodeError, TypeError):
                pass
        lines = [
            f"FOLLOW-UP FROM SESSION {parent_session_id}",
            f"PRIOR TASK: {redact_text(parent.task)[:400]}",
        ]
        if verdict_rec is not None:
            lines.append(
                f"PRIOR VERDICT: {verdict_rec.status} — {redact_text(verdict_rec.reason)[:300]}"
            )
        if touched:
            lines.append("PRIOR TOUCHED FILES: " + ", ".join(touched))
        lines.extend(prior_history)
        return lines[-20:], touched, parent.verify_command

    def continue_session(
        self,
        parent_session_id: str,
        followup_task: str,
        *,
        mode: RunMode | None = None,
        plan_only: bool = False,
        verify_command: str | None = None,
        session_id: str | None = None,
        rollback_on_fail: bool | None = None,
    ) -> FinalVerdict:
        """Run a multi-turn follow-up task seeded with a prior session's history and files."""
        seed_history, seed_touched, parent_verify = self._load_followup_context(parent_session_id)
        return self.run(
            followup_task,
            mode=mode,
            plan_only=plan_only,
            verify_command=verify_command
            if verify_command is not None
            else (parent_verify or None),
            session_id=session_id,
            rollback_on_fail=rollback_on_fail,
            _initial_history=seed_history,
            _initial_touched=seed_touched,
        )

    def run(
        self,
        task: str,
        *,
        mode: RunMode | None = None,
        plan_only: bool = False,
        verify_command: str | None = None,
        session_id: str | None = None,
        rollback_on_fail: bool | None = None,
        _initial_history: list[str] | None = None,
        _initial_touched: list[str] | None = None,
    ) -> FinalVerdict:
        effective_mode = RunMode.ASK if plan_only else (mode or self.config.forge_mode)
        effective_verify = (
            verify_command if verify_command is not None else self.config.verify_command
        )
        effective_rollback = (
            self.config.rollback_on_fail if rollback_on_fail is None else rollback_on_fail
        )
        self.rollback.reset()

        # Acquire lock BEFORE creating a session row so contention never creates orphan DB rows.
        lock = FileLock(self.forge_dir / "lock", timeout_seconds=0.0)
        lock.acquire()
        try:
            # Because we hold the exclusive repo lock, any non-terminal session is an orphan.
            orphaned = self.store.mark_orphan_sessions_interrupted()
            if orphaned:
                self.callbacks.on_info(
                    f"Marked {orphaned} orphaned non-terminal session(s) as CANCELLED."
                )
            self._auto_prune_sessions()
            session = self.store.create_session(
                repo_root=str(self.repo_root),
                task=task,
                mode=effective_mode.value,
                model=self.config.default_model,
                fast_model=self.config.fast_model,
                verify_command=effective_verify,
                session_id=session_id,
                status=AgentState.INTAKE.value,
            )
            guard = BudgetGuard(session.id, BudgetLimits.from_config(self.config))
            return self._execute_loop(
                session_id=session.id,
                task=task,
                mode=effective_mode,
                plan_only=plan_only,
                verify_command=effective_verify,
                guard=guard,
                start_state=AgentState.INTAKE,
                step_idx=0,
                plan=[],
                touched_files=list(_initial_touched or []),
                commands_run=[],
                latest_error="",
                history_entries=list(_initial_history or []),
                verification_status="UNVERIFIED",
                rollback_on_fail=effective_rollback,
                last_error_fp="",
                same_error_count=0,
            )
        finally:
            lock.release()

    def resume(self, session_id: str) -> FinalVerdict:
        lock = FileLock(self.forge_dir / "lock", timeout_seconds=0.0)
        lock.acquire()
        try:
            session = self.store.get_session(session_id)
            if session is None:
                raise ConfigError(
                    f"Session not found: {session_id}",
                    hint="Check the session ID and repo path.",
                )
            if Path(session.repo_root).resolve() != self.repo_root:
                raise ConfigError(
                    f"Session {session_id} belongs to repo {session.repo_root}, not {self.repo_root}.",
                    hint="Pass the matching --repo path to resume.",
                )
            # Because we hold the exclusive repo lock, any other non-terminal session is an orphan.
            orphaned = self.store.mark_orphan_sessions_interrupted(exclude_session_id=session_id)
            if orphaned:
                self.callbacks.on_info(
                    f"Marked {orphaned} other orphaned non-terminal session(s) as CANCELLED."
                )
            budget_rec = self.store.get_budget(session_id)
            initial_snap = (
                BudgetSnapshot(
                    session_id=session_id,
                    steps_used=budget_rec.steps_used,
                    repairs_used=budget_rec.repairs_used,
                    prompt_tokens=budget_rec.prompt_tokens,
                    completion_tokens=budget_rec.completion_tokens,
                    total_tokens=budget_rec.total_tokens,
                    wall_time_seconds=budget_rec.wall_time_seconds,
                    cost_usd=budget_rec.cost_usd,
                )
                if budget_rec
                else None
            )
            guard = BudgetGuard(
                session_id, BudgetLimits.from_config(self.config), initial=initial_snap
            )

            checkpoint_art = self.store.get_latest_artifact(session_id, "checkpoint")
            if checkpoint_art is None:
                return self._execute_loop(
                    session_id=session_id,
                    task=session.task,
                    mode=RunMode(session.mode),
                    plan_only=False,
                    verify_command=session.verify_command,
                    guard=guard,
                    start_state=AgentState.INTAKE,
                    step_idx=0,
                    plan=[],
                    touched_files=[],
                    commands_run=[],
                    latest_error="",
                    history_entries=[],
                    verification_status="UNVERIFIED",
                    rollback_on_fail=self.config.rollback_on_fail,
                    last_error_fp="",
                    same_error_count=0,
                )

            cp = json.loads(checkpoint_art.content_json)
            saved_state = AgentState(str(cp.get("state", "CONTEXT")))
            if saved_state in {AgentState.CANCELLED, AgentState.FAILED, AgentState.BUDGET_HIT}:
                if cp.get("plan") and not cp.get("touched_files"):
                    resume_state = AgentState.EDIT
                elif cp.get("latest_error"):
                    resume_state = AgentState.REPAIR
                elif cp.get("plan"):
                    resume_state = AgentState.VERIFY
                else:
                    resume_state = AgentState.CONTEXT
            elif saved_state == AgentState.DONE:
                verdict_rec = self.store.get_verdict(session_id)
                if verdict_rec:
                    ver_obj: VerificationResult | None = None
                    if verdict_rec.verification_json:
                        with contextlib.suppress(Exception):
                            parsed_ver = json.loads(verdict_rec.verification_json)
                            if isinstance(parsed_ver, dict):
                                ver_obj = VerificationResult.model_validate(parsed_ver)
                    return build_final_verdict(
                        session_id=session_id,
                        status=VerdictStatus(verdict_rec.status),
                        reason=verdict_rec.reason,
                        diff_summary=verdict_rec.diff_summary,
                        verification=ver_obj,
                        budget=guard.snapshot(),
                    )
                resume_state = AgentState.VERIFY
            else:
                resume_state = saved_state

            self.callbacks.on_info(f"Resuming session {session_id} from state {resume_state.value}")
            return self._execute_loop(
                session_id=session_id,
                task=session.task,
                mode=RunMode(cp.get("mode", session.mode)),
                plan_only=bool(cp.get("plan_only", False)),
                verify_command=str(cp.get("verify_command", session.verify_command)),
                guard=guard,
                start_state=resume_state,
                step_idx=int(cp.get("step_idx", 0)),
                plan=list(cp.get("plan", [])),
                touched_files=list(cp.get("touched_files", [])),
                commands_run=list(cp.get("commands_run", [])),
                latest_error=str(cp.get("latest_error", "")),
                history_entries=list(cp.get("history_entries", [])),
                verification_status=str(cp.get("verification_status", "UNVERIFIED")),
                rollback_on_fail=self.config.rollback_on_fail,
                last_error_fp=str(cp.get("last_error_fp", "")),
                same_error_count=int(cp.get("same_error_count", 0)),
            )
        finally:
            lock.release()

    def _execute_loop(
        self,
        *,
        session_id: str,
        task: str,
        mode: RunMode,
        plan_only: bool,
        verify_command: str,
        guard: BudgetGuard,
        start_state: AgentState,
        step_idx: int,
        plan: list[str],
        touched_files: list[str],
        commands_run: list[str],
        latest_error: str,
        history_entries: list[str],
        verification_status: str,
        rollback_on_fail: bool,
        last_error_fp: str,
        same_error_count: int,
    ) -> FinalVerdict:
        from forge.lsp.manager import LSPManager

        audit = AuditLog(trace_dir=self.trace_dir, session_id=session_id, store=self.store)
        gateway = self._build_gateway(guard)
        if self._lsp_manager is None:
            self._lsp_manager = LSPManager(self.repo_root)
        sm = StateMachine(state=start_state, plan_only=plan_only)
        tool_ctx = ToolContext(
            jail=self.jail,
            config=self.config,
            mode=mode,
            approvals=self.approvals,
            permissions=self.permissions,
            explicit_approve_ask=self.explicit_approve_ask,
            docker_sandbox=self._docker_sandbox,
            lsp_manager=self._lsp_manager,
            in_subagent=self._in_subagent,
        )

        cost_known = False
        provider_unavailable = False
        plan_summary_text = ""
        steering_notes: list[str] = []
        context_bundle: ContextBundle | None = None
        last_verification: VerificationResult | None = None
        final_status = VerdictStatus.UNVERIFIED
        final_reason = "Run did not reach completion."
        current_step_id = ""
        pending_repair_action: AgentAction | None = None

        def save_cp() -> None:
            self._save_checkpoint(
                session_id=session_id,
                state=sm.state,
                step_idx=step_idx,
                plan=plan,
                touched_files=touched_files,
                commands_run=commands_run,
                latest_error=latest_error,
                history_entries=history_entries,
                plan_only=plan_only,
                verify_command=verify_command,
                mode=mode,
                verification_status=verification_status,
                last_error_fp=last_error_fp,
                same_error_count=same_error_count,
            )

        def _check_cancelled() -> None:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise _CancelledRun("cancelled")

        def transition(target: AgentState, reason: str = "") -> None:
            if target not in {
                AgentState.CANCELLED,
                AgentState.FAILED,
                AgentState.BUDGET_HIT,
                AgentState.DONE,
            }:
                _check_cancelled()
            prev = sm.state
            sm.transition(target, reason=reason)
            with contextlib.suppress(Exception):
                audit.state_transition(prev.value, target.value, reason=reason)
            with contextlib.suppress(Exception):
                self.store.update_session_status(session_id, target.value)
            self.callbacks.on_state(target, reason)
            try:
                save_cp()
            except Exception as cp_exc:
                self.callbacks.on_info(
                    f"Warning: checkpoint save failed at {target.value}: {redact_text(str(cp_exc))}"
                )

        def record_model(step_id: str, resp: ModelResponse) -> None:
            nonlocal cost_known
            if resp.cost_usd is not None:
                cost_known = True
            audit.model_call(
                step_id=step_id,
                provider=resp.provider,
                model=resp.model,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                total_tokens=resp.total_tokens,
                cost_usd=resp.cost_usd,
                latency_ms=resp.latency_ms,
            )
            self._save_budget(guard)
            self.callbacks.on_model(resp)
            _check_cancelled()

        executor = ActionExecutor(
            registry=self.registry,
            rollback=self.rollback,
            audit=audit,
            on_tool=self.callbacks.on_tool,
            on_checkpoint=save_cp,
        )

        def make_compacted() -> str:
            conv_state = ConversationState(
                task=task,
                constraints=[f"mode={mode.value}", "minimal patch-first edits", "workspace jail"],
                chosen_plan=plan,
                files_changed=touched_files,
                commands_run=commands_run,
                latest_error=latest_error,
                verification_status=verification_status,
            )
            return compact_history(conv_state, history_entries, max_chars=8000)

        def finalize_run() -> FinalVerdict:
            nonlocal touched_files
            try:
                final_budget = self._save_budget(guard)
            except Exception:
                final_budget = guard.snapshot()

            if rollback_on_fail and final_status in {
                VerdictStatus.FAILED,
                VerdictStatus.BUDGET_HIT,
            }:
                restored = self.rollback.rollback()
                if restored:
                    self.callbacks.on_info(
                        f"Rolled back {len(restored)} modified file(s): {', '.join(restored)}"
                    )
                    history_entries.append("ROLLBACK: " + ", ".join(restored))
                    touched_files = []
                shell_muts = self.rollback.shell_mutated_files
                if shell_muts:
                    warn_msg = (
                        "Warning: shell command(s) modified file(s) outside patch rollback: "
                        + ", ".join(shell_muts)
                    )
                    self.callbacks.on_info(warn_msg)
                    audit.tracer.write("info", {"shell_mutated_files": shell_muts})
                    history_entries.append(warn_msg)
            self.rollback.cleanup()

            try:
                diff_summary = get_git_diff_text(self.repo_root)
                changed = get_changed_files(self.repo_root) or list(touched_files)
            except Exception:
                diff_summary = ""
                changed = list(touched_files)

            verdict = build_final_verdict(
                session_id=session_id,
                status=final_status,
                reason=redact_text(final_reason),
                verification=last_verification,
                diff_summary=diff_summary,
                changed_files=changed,
                budget=final_budget,
                cost_known=cost_known,
                provider_unavailable=provider_unavailable,
            )
            # Persist status, checkpoint, and verdict independently so a checkpoint
            # write failure can never skip verdict persistence.
            try:
                self.store.update_session_status(session_id, sm.state.value)
            except Exception as db_exc:
                self.callbacks.on_info(
                    f"Warning: failed to update session status: {redact_text(str(db_exc))}"
                )
            try:
                save_cp()
            except Exception as db_exc:
                self.callbacks.on_info(
                    f"Warning: failed to persist final checkpoint: {redact_text(str(db_exc))}"
                )
            try:
                self.store.save_verdict(
                    session_id=session_id,
                    status=verdict.status.value,
                    reason=verdict.reason,
                    verification_data=last_verification.model_dump() if last_verification else {},
                    diff_summary=diff_summary,
                )
            except Exception as db_exc:
                self.callbacks.on_info(
                    f"Warning: failed to persist final verdict to DB: {redact_text(str(db_exc))}"
                )
            with contextlib.suppress(Exception):
                audit.verdict(
                    status=verdict.status.value,
                    reason=verdict.reason,
                    diff_summary=diff_summary[:2000],
                )
            try:
                wt_path = write_walkthrough(
                    self.forge_dir,
                    task=task,
                    plan=plan,
                    plan_summary=plan_summary_text,
                    verdict=verdict,
                    verification=last_verification,
                    commands_run=commands_run,
                    notes=steering_notes,
                )
                self.store.save_artifact(
                    session_id=session_id,
                    kind="walkthrough",
                    content={"path": str(wt_path)},
                )
            except Exception as wt_exc:
                self.callbacks.on_info(
                    f"Warning: failed to write walkthrough: {redact_text(str(wt_exc))}"
                )
            return verdict

        re_raise_exc: BaseException | None = None
        try:
            if verify_command:
                v_class, v_reason = classify_command(
                    verify_command, allow_network_commands=self.config.allow_network_commands
                )
                if v_class != CommandClass.SAFE:
                    self.callbacks.on_info(
                        f"Note: explicit verify_command classified as {v_class.value} ({v_reason})"
                    )
                    audit.tracer.write(
                        "info",
                        {
                            "verify_command_policy": v_class.value,
                            "reason": v_reason,
                        },
                    )

            self.callbacks.on_state(sm.state, "started")
            while not sm.is_terminal:
                if sm.state == AgentState.INTAKE:
                    step_idx += 1
                    started = utc_now_iso()
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.INTAKE.value,
                        input_data={"task": task, "mode": mode.value, "plan_only": plan_only},
                        started_at=started,
                    )
                    current_step_id = step_rec.id
                    guard.consume_step()
                    self._save_budget(guard)
                    transition(AgentState.CONTEXT, "task intake complete")

                elif sm.state == AgentState.CONTEXT:
                    step_idx += 1
                    started = utc_now_iso()
                    guard.consume_step()
                    context_bundle = self.assembler.assemble(
                        self.repo_root,
                        task,
                        latest_error=latest_error,
                        touched_files=touched_files,
                    )
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.CONTEXT.value,
                        output_data={
                            "chars_used": context_bundle.chars_used,
                            "truncated": context_bundle.truncated,
                            "detected_checks": context_bundle.repo_map.detected_checks,
                        },
                        started_at=started,
                    )
                    current_step_id = step_rec.id
                    self._save_budget(guard)
                    transition(AgentState.PLAN, "context assembled")

                elif sm.state == AgentState.PLAN:
                    step_idx += 1
                    started = utc_now_iso()
                    guard.consume_step()
                    if context_bundle is None:
                        context_bundle = self.assembler.assemble(
                            self.repo_root,
                            task,
                            latest_error=latest_error,
                            touched_files=touched_files,
                        )
                    if history_entries:
                        prior_block = "## [PRIOR SESSION CONTEXT]\n" + "\n".join(
                            redact_text(e) for e in history_entries[-12:]
                        )
                        if prior_block not in context_bundle.rendered_text:
                            context_bundle = context_bundle.model_copy(
                                update={
                                    "rendered_text": (
                                        prior_block + "\n\n" + context_bundle.rendered_text
                                    )
                                }
                            )
                    plan_action, resp = generate_plan(
                        gateway,
                        task=task,
                        context=context_bundle,
                        on_delta=self.callbacks.on_token,
                    )
                    plan = plan_action.plan or (
                        [plan_action.summary]
                        if plan_action.summary
                        else ["Apply minimal fix and verify."]
                    )
                    if not verify_command and plan_action.verify_command:
                        cmd_class, cmd_reason = classify_command(
                            plan_action.verify_command,
                            allow_network_commands=self.config.allow_network_commands,
                        )
                        if cmd_class == CommandClass.SAFE and looks_like_verification_command(
                            plan_action.verify_command
                        ):
                            verify_command = plan_action.verify_command
                        else:
                            reason = (
                                cmd_reason
                                if cmd_class != CommandClass.SAFE
                                else "not a recognized test/lint/build check"
                            )
                            msg = (
                                f"Rejected model-suggested verify_command "
                                f"({cmd_class.value}: {reason}): {plan_action.verify_command}"
                            )
                            self.callbacks.on_info(msg)
                            audit.error(msg)
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.PLAN.value,
                        output_data={"summary": plan_action.summary, "plan": plan},
                        started_at=started,
                    )
                    current_step_id = step_rec.id
                    record_model(current_step_id, resp)
                    self.store.save_artifact(
                        session_id=session_id,
                        kind="plan",
                        content={"summary": plan_action.summary, "plan": plan},
                    )
                    plan_summary_text = plan_action.summary
                    self.callbacks.on_plan(plan, plan_action.summary)
                    history_entries.append(f"PLAN: {plan_action.summary}")

                    if plan_only:
                        final_status = VerdictStatus.UNVERIFIED
                        final_reason = (
                            "Plan-only mode completed; no edits or verification executed."
                        )
                        transition(AgentState.DONE, "plan-only complete")
                    elif self.callbacks.on_approve_plan is not None:
                        approved, edited_plan = self.callbacks.on_approve_plan(
                            list(plan), plan_action.summary
                        )
                        if not approved:
                            final_status = VerdictStatus.CANCELLED
                            final_reason = "Plan rejected by user before editing."
                            transition(AgentState.CANCELLED, final_reason)
                        else:
                            if edited_plan is not None and any(s.strip() for s in edited_plan):
                                plan = [s.strip() for s in edited_plan if s.strip()]
                                self.store.save_artifact(
                                    session_id=session_id,
                                    kind="plan",
                                    content={
                                        "summary": plan_summary_text,
                                        "plan": plan,
                                        "edited": True,
                                    },
                                )
                                history_entries.append("USER EDITED PLAN: " + " | ".join(plan[:8]))
                            transition(AgentState.EDIT, "plan approved")
                    else:
                        transition(AgentState.EDIT, "plan ready")

                elif sm.state == AgentState.EDIT:
                    step_idx += 1
                    started = utc_now_iso()
                    guard.consume_step()
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.EDIT.value,
                        input_data={
                            "mode": mode.value,
                            "has_pending_repair": pending_repair_action is not None,
                        },
                        started_at=started,
                    )
                    current_step_id = step_rec.id

                    if mode == RunMode.ASK:
                        self.callbacks.on_info(
                            "ASK mode: skipping file edits and moving to verification."
                        )
                        self._save_budget(guard)
                        transition(AgentState.VERIFY, "ask mode makes no edits")
                        continue

                    seed_repair_tool_results: tuple[tuple[str, str, Any], ...] = ()
                    if pending_repair_action is not None:
                        action = pending_repair_action
                        pending_repair_action = None
                        outcome = executor.execute(
                            step_id=current_step_id,
                            action=action,
                            tool_ctx=tool_ctx,
                            mode=mode,
                            touched_files=touched_files,
                            commands_run=commands_run,
                            history_entries=history_entries,
                        )
                        if outcome.failed_explicitly:
                            final_status = VerdictStatus.FAILED
                            final_reason = outcome.error
                            transition(AgentState.FAILED, final_reason)
                            continue
                        if outcome.proceed_to_verify:
                            transition(AgentState.VERIFY, "repair patch applied")
                            continue
                        if outcome.error:
                            latest_error = outcome.error
                            history_entries.append(f"REPAIR PATCH APPLY ERROR: {outcome.error}")
                        if action.action == "tool_calls" and outcome.tool_results:
                            seed_repair_tool_results = outcome.tool_results
                        # tool_calls or patch mismatch falls through into bounded EDIT loop.

                    if context_bundle is None:
                        context_bundle = self.assembler.assemble(
                            self.repo_root,
                            task,
                            latest_error=latest_error,
                            touched_files=touched_files,
                        )
                    if history_entries:
                        prior_block = "## [PRIOR SESSION CONTEXT]\n" + "\n".join(
                            redact_text(e) for e in history_entries[-12:]
                        )
                        if prior_block not in context_bundle.rendered_text:
                            context_bundle = context_bundle.model_copy(
                                update={
                                    "rendered_text": (
                                        prior_block + "\n\n" + context_bundle.rendered_text
                                    )
                                }
                            )

                    compacted = make_compacted()
                    moved_to_verify = False
                    use_native = (
                        self.config.use_native_tools and gateway.has_tool_capable_provider()
                    )
                    tool_specs = (
                        self.registry.specs(
                            include_web=(
                                self.config.web_search_enabled or self.config.web_fetch_enabled
                            )
                        )
                        if use_native
                        else []
                    )
                    native_messages: list[Message] = [
                        Message(role="system", content=SYSTEM_PROMPT),
                        Message(
                            role="user",
                            content=(
                                f"{EDIT_INSTRUCTIONS}\n\n"
                                f"{compacted}\n\n"
                                f"REPOSITORY CONTEXT:\n{context_bundle.rendered_text[:40000]}"
                            ),
                        ),
                    ]
                    if seed_repair_tool_results:
                        from forge.gateway.tools import ToolCall as _TC

                        native_messages.append(
                            make_assistant_tool_calls_message(
                                "Repair inspection tool calls",
                                [
                                    _TC(id=cid, name=cname, arguments={})
                                    for cid, cname, _ in seed_repair_tool_results
                                ],
                            )
                        )
                        for cid, cname, cres in seed_repair_tool_results:
                            payload_seed: object = (
                                cres.data if cres.ok else {"ok": False, "error": cres.error}
                            )
                            native_messages.append(
                                make_tool_result_message(
                                    tool_call_id=cid,
                                    tool_name=cname,
                                    result_payload=payload_seed,
                                )
                            )
                    parse_retries = 0
                    for _ in range(5):
                        live_notes = self._drain_steering()
                        if live_notes:
                            for note in live_notes:
                                steering_notes.append(note)
                                history_entries.append(f"LIVE STEERING: {note}")
                                self.callbacks.on_info(f"Steering applied: {note}")
                                native_messages.append(
                                    Message(
                                        role="user",
                                        content=f"[USER LIVE STEERING]: {note}",
                                    )
                                )
                            compacted = make_compacted()
                        messages = (
                            native_messages
                            if use_native
                            else [
                                Message(role="system", content=SYSTEM_PROMPT),
                                Message(
                                    role="user",
                                    content=(
                                        f"{EDIT_INSTRUCTIONS}\n\n"
                                        f"{compacted}\n\n"
                                        f"REPOSITORY CONTEXT:\n{context_bundle.rendered_text[:40000]}"
                                    ),
                                ),
                            ]
                        )
                        edit_action: AgentAction | None = None
                        native_calls_used = False
                        if use_native:
                            try:
                                resp, native_calls = gateway.complete_with_tools(
                                    messages,
                                    tool_specs,
                                    on_delta=self.callbacks.on_token,
                                    fast=False,
                                    max_tokens=self.config.max_completion_tokens,
                                )
                            except ProviderError as exc:
                                if exc.error_kind != "malformed_tool_call":
                                    raise
                                use_native = False
                                plain_messages = [
                                    Message(role="system", content=SYSTEM_PROMPT),
                                    Message(
                                        role="user",
                                        content=(
                                            f"{EDIT_INSTRUCTIONS}\n\n"
                                            f"{compacted}\n\n"
                                            f"REPOSITORY CONTEXT:\n{context_bundle.rendered_text[:40000]}"
                                        ),
                                    ),
                                ]
                                resp = gateway.complete_stream(
                                    plain_messages,
                                    on_delta=self.callbacks.on_token,
                                    fast=False,
                                    max_tokens=self.config.max_completion_tokens,
                                )
                                native_calls = []
                            except (
                                BudgetExceededError,
                                ConfigError,
                                PolicyError,
                                KeyboardInterrupt,
                                _CancelledRun,
                            ):
                                raise
                            except ForgeError as exc:
                                if type(exc).__name__ == "CancelledError":
                                    raise
                                use_native = False
                                plain_messages = [
                                    Message(role="system", content=SYSTEM_PROMPT),
                                    Message(
                                        role="user",
                                        content=(
                                            f"{EDIT_INSTRUCTIONS}\n\n"
                                            f"{compacted}\n\n"
                                            f"REPOSITORY CONTEXT:\n{context_bundle.rendered_text[:40000]}"
                                        ),
                                    ),
                                ]
                                resp = gateway.complete_stream(
                                    plain_messages,
                                    on_delta=self.callbacks.on_token,
                                    fast=False,
                                    max_tokens=self.config.max_completion_tokens,
                                )
                                native_calls = []
                            record_model(current_step_id, resp)
                            if native_calls:
                                native_calls = native_calls[:8]
                                native_calls_used = True
                                native_messages.append(
                                    make_assistant_tool_calls_message(resp.text, native_calls)
                                )
                                edit_action = AgentAction(
                                    action="tool_calls",
                                    summary=resp.text[:200] or "native tool calls",
                                    tool_calls=[
                                        {
                                            "id": tc.id or f"call_{i}",
                                            "name": tc.name,
                                            "args": tc.arguments,
                                        }
                                        for i, tc in enumerate(native_calls)
                                    ],
                                )
                        else:
                            resp = gateway.complete_stream(
                                messages,
                                on_delta=self.callbacks.on_token,
                                fast=False,
                                max_tokens=self.config.max_completion_tokens,
                            )
                            record_model(current_step_id, resp)

                        if edit_action is None:
                            try:
                                edit_action = parse_agent_action(
                                    resp.text, allowed_actions=_EDIT_ALLOWED_ACTIONS
                                )
                            except ValueError as exc:
                                latest_error = str(exc)
                                history_entries.append(f"EDIT PARSE ERROR: {latest_error}")
                                if parse_retries < 1:
                                    parse_retries += 1
                                    if use_native:
                                        if not resp.text.strip():
                                            reminder = (
                                                "Your previous response was empty and included no tool calls. "
                                                "Respond with either a tool call or a single valid JSON object "
                                                'matching the action schema (e.g. {"action": "verify", '
                                                '"summary": "run verification checks"} or '
                                                '{"action": "apply_patch", ...}).'
                                            )
                                        else:
                                            reminder = (
                                                "Your previous response could not be parsed as a valid "
                                                f"action JSON ({latest_error[:200]}). Respond with either "
                                                "a tool call or a single valid JSON object matching the "
                                                "action schema."
                                            )
                                        native_messages.append(
                                            Message(role="user", content=reminder)
                                        )
                                    compacted = make_compacted()
                                    guard.consume_step()
                                    continue
                                final_status = VerdictStatus.FAILED
                                final_reason = (
                                    f"Could not parse valid edit action JSON: {latest_error}"
                                )
                                transition(AgentState.FAILED, final_reason)
                                moved_to_verify = True
                                break

                        touched_before = len(touched_files)
                        outcome = executor.execute(
                            step_id=current_step_id,
                            action=edit_action,
                            tool_ctx=tool_ctx,
                            mode=mode,
                            touched_files=touched_files,
                            commands_run=commands_run,
                            history_entries=history_entries,
                        )
                        if native_calls_used and outcome.tool_results:
                            for cid, cname, cres in outcome.tool_results:
                                payload_obj: object = (
                                    cres.data if cres.ok else {"ok": False, "error": cres.error}
                                )
                                native_messages.append(
                                    make_tool_result_message(
                                        tool_call_id=cid,
                                        tool_name=cname,
                                        result_payload=payload_obj,
                                    )
                                )
                        if outcome.failed_explicitly:
                            final_status = VerdictStatus.FAILED
                            final_reason = outcome.error
                            transition(AgentState.FAILED, final_reason)
                            moved_to_verify = True
                            break
                        all_batch_ok = all(cres.ok for _, _, cres in outcome.tool_results)
                        if outcome.proceed_to_verify or (
                            native_calls_used
                            and not outcome.error
                            and all_batch_ok
                            and len(touched_files) > touched_before
                        ):
                            transition(
                                AgentState.VERIFY, edit_action.summary or "edit step complete"
                            )
                            moved_to_verify = True
                            break
                        if outcome.error:
                            latest_error = outcome.error
                            history_entries.append(f"EDIT APPLY ERROR: {outcome.error}")
                        guard.consume_step()
                        compacted = make_compacted()

                    if not moved_to_verify and not sm.is_terminal:
                        transition(AgentState.VERIFY, "proceeding to verification")

                elif sm.state == AgentState.VERIFY:
                    step_idx += 1
                    started = utc_now_iso()
                    guard.consume_step()
                    last_verification = self.verifier.run(
                        self.repo_root,
                        explicit_command=verify_command,
                        mode=mode,
                        approvals=self.approvals,
                        permissions=self.permissions,
                        explicit_approve_ask=self.explicit_approve_ask,
                        allow_network_commands=self.config.allow_network_commands,
                    )
                    verification_status = last_verification.status.value
                    for chk in last_verification.checks:
                        commands_run.append(chk.command)
                        audit.command_result(
                            command=chk.command,
                            exit_code=chk.exit_code,
                            duration_ms=chk.duration_ms,
                            output_tail=chk.output_tail,
                        )
                    audit.verification(
                        status=last_verification.status.value,
                        reason=last_verification.reason,
                        checks=[c.model_dump() for c in last_verification.checks],
                    )
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.VERIFY.value,
                        output_data=last_verification.model_dump(),
                        started_at=started,
                    )
                    current_step_id = step_rec.id
                    self.callbacks.on_verify(last_verification)
                    self._save_budget(guard)

                    if last_verification.status == VerdictStatus.VERIFIED_PASS:
                        final_status = VerdictStatus.VERIFIED_PASS
                        final_reason = last_verification.reason
                        transition(AgentState.DONE, final_reason)
                    elif last_verification.status == VerdictStatus.UNVERIFIED:
                        final_status = VerdictStatus.UNVERIFIED
                        final_reason = last_verification.reason
                        transition(AgentState.FAILED, final_reason)
                    else:
                        failed_outputs = [
                            f"CMD: {c.command} (exit {c.exit_code})\n{c.output_tail}"
                            for c in last_verification.checks
                            if not c.passed
                        ]
                        latest_error = "\n\n".join(failed_outputs) or last_verification.reason
                        history_entries.append(f"VERIFY FAILED: {last_verification.reason}")
                        if mode == RunMode.ASK:
                            final_status = VerdictStatus.FAILED
                            final_reason = (
                                f"Verification failed in ask mode: {last_verification.reason}"
                            )
                            transition(AgentState.FAILED, final_reason)
                        elif guard.snapshot().repairs_used < guard.limits.max_repairs:
                            transition(AgentState.REPAIR, "verification failed; attempting repair")
                        else:
                            final_status = VerdictStatus.FAILED
                            final_reason = (
                                f"Verification failed after {guard.snapshot().repairs_used} "
                                f"repair(s): {last_verification.reason}"
                            )
                            transition(AgentState.FAILED, final_reason)

                elif sm.state == AgentState.REPAIR:
                    step_idx += 1
                    started = utc_now_iso()
                    guard.consume_step()

                    import re as _re

                    norm_err = _re.sub(r"\b\d+(?:\.\d+)?s\b", "<T>s", latest_error.strip())
                    err_fp = hashlib.sha256(
                        norm_err[-1500:].encode("utf-8", errors="replace")
                    ).hexdigest()[:12]
                    if err_fp == last_error_fp:
                        same_error_count += 1
                    else:
                        last_error_fp = err_fp
                        same_error_count = 1
                    if same_error_count >= 3:
                        final_status = VerdictStatus.FAILED
                        final_reason = (
                            "Repeated identical verification failure; stopping repair loop early."
                        )
                        transition(AgentState.FAILED, final_reason)
                        continue

                    guard.consume_repair()
                    self._save_budget(guard)

                    diff_now = get_git_diff_text(self.repo_root)
                    refreshed_ctx = self.assembler.assemble(
                        self.repo_root,
                        task,
                        latest_error=latest_error,
                        touched_files=touched_files,
                    )
                    context_bundle = refreshed_ctx
                    conv_state = ConversationState(
                        task=task,
                        constraints=[f"mode={mode.value}", "minimal corrective patch"],
                        chosen_plan=plan,
                        files_changed=touched_files,
                        commands_run=commands_run,
                        latest_error=latest_error,
                        verification_status=verification_status,
                    )
                    extra_model_responses: list[ModelResponse] = []
                    repair_action, resp = generate_repair(
                        gateway,
                        state=conv_state,
                        diff_summary=diff_now,
                        context_text=refreshed_ctx.rendered_text,
                        history_entries=history_entries,
                        max_tokens=self.config.max_completion_tokens,
                        on_delta=self.callbacks.on_token,
                        on_model_response=extra_model_responses.append,
                    )
                    step_rec = self.store.record_step(
                        session_id=session_id,
                        idx=step_idx,
                        state=AgentState.REPAIR.value,
                        output_data={
                            "action": repair_action.action,
                            "summary": repair_action.summary,
                        },
                        started_at=started,
                    )
                    current_step_id = step_rec.id
                    record_model(current_step_id, resp)
                    for extra_resp in extra_model_responses:
                        record_model(current_step_id, extra_resp)

                    if repair_action.action == "fail":
                        final_status = VerdictStatus.FAILED
                        final_reason = (
                            repair_action.summary or "Model could not repair verification failure."
                        )
                        transition(AgentState.FAILED, final_reason)
                    else:
                        pending_repair_action = repair_action
                        history_entries.append(
                            f"REPAIR #{guard.snapshot().repairs_used}: {repair_action.summary}"
                        )
                        transition(
                            AgentState.EDIT, f"applying repair #{guard.snapshot().repairs_used}"
                        )

        except BudgetExceededError as exc:
            final_status = VerdictStatus.BUDGET_HIT
            final_reason = exc.message
            audit.error(exc.message)
            if not sm.is_terminal:
                transition(AgentState.BUDGET_HIT, exc.message)
        except (KeyboardInterrupt, _CancelledRun):
            final_status = VerdictStatus.CANCELLED
            final_reason = "Run cancelled by user interrupt; checkpoint saved for resume."
            audit.error(final_reason)
            if not sm.is_terminal:
                transition(AgentState.CANCELLED, final_reason)
        except (ConfigError, PolicyError) as exc:
            final_status = VerdictStatus.FAILED
            final_reason = redact_text(exc.message)
            audit.error(final_reason)
            if not sm.is_terminal:
                transition(AgentState.FAILED, final_reason)
            re_raise_exc = exc
        except ProviderError as exc:
            provider_unavailable = True
            final_status = VerdictStatus.FAILED
            final_reason = redact_text(exc.message)
            audit.error(final_reason)
            if not sm.is_terminal:
                transition(AgentState.FAILED, final_reason)
        except ForgeError as exc:
            if type(exc).__name__ == "CancelledError":
                final_status = VerdictStatus.CANCELLED
                final_reason = "Run cancelled by user interrupt; checkpoint saved for resume."
                audit.error(final_reason)
                if not sm.is_terminal:
                    transition(AgentState.CANCELLED, final_reason)
            else:
                final_status = VerdictStatus.FAILED
                final_reason = redact_text(exc.message)
                audit.error(final_reason)
                if not sm.is_terminal:
                    transition(AgentState.FAILED, final_reason)
        except Exception as exc:
            final_status = VerdictStatus.FAILED
            final_reason = redact_text(f"Unexpected {type(exc).__name__}: {exc}")
            audit.error(final_reason)
            if not sm.is_terminal:
                transition(AgentState.FAILED, final_reason)
        finally:
            verdict = finalize_run()

        if re_raise_exc is not None:
            raise re_raise_exc
        return verdict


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
