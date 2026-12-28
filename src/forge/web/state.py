"""Shared runtime state controller connecting Forge Web IDE routes to AgentRunner & tools."""

from __future__ import annotations

import contextlib
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from forge.agent.loop import AgentCallbacks, AgentRunner
from forge.agent.parallel import ParallelTaskResult, ParallelTaskSpec, run_parallel_tasks
from forge.config import load_config, resolve_forge_dir
from forge.context.embeddings import LocalEmbeddingStore
from forge.context.index import CodeIndex
from forge.gateway.router import ModelGateway, build_gateway
from forge.lsp.manager import LSPManager
from forge.safety.policy import evaluate_command_policy
from forge.safety.redact import redact_text
from forge.safety.workspace import WorkspaceJail
from forge.tools.shell import run_subprocess_command
from forge.types import FinalVerdict, RunMode
from forge.web.events import EventHub, InteractiveApprovalBridge
from forge.web.fs_utils import _IGNORED_TREE_DIRS, strip_ansi
from forge.web.git_ops import DiffHunk, apply_single_hunk, get_structured_diff_hunks
from forge.web.ide_ops import (
    ide_definition,
    ide_edit_selection,
    ide_file_outline,
    ide_inline_complete,
    ide_references,
    ide_rename,
)
from forge.web.pty_session import InteractivePTYSession, is_pty_available

_MAX_CHAT_TURNS = 8


class WorkbenchState:
    """Shared controller connecting HTTP/SSE handlers to Forge's local AgentRunner."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self.jail = WorkspaceJail(self.repo_root)
        self.hub = EventHub()
        self.approvals = InteractiveApprovalBridge(self.hub)
        self._run_lock = threading.Lock()
        self._running = False
        self._active_runner: AgentRunner | None = None
        self._cancel_event = threading.Event()
        self._plan_event = threading.Event()
        self._pending_plan: dict[str, Any] | None = None
        self._plan_decision: tuple[bool, list[str] | None] = (False, None)
        self._last_verdict: dict[str, Any] | None = None

        self._chat_turns: list[dict[str, Any]] = []
        self._last_session_id = ""

        self._parallel_lock = threading.Lock()
        self._parallel_running = False
        self._parallel_cancel = threading.Event()
        self._parallel_results: list[dict[str, Any]] = []

        self._hunk_lock = threading.Lock()
        self._hunk_cache: dict[str, DiffHunk] = {}

        self._term_lock = threading.Lock()
        self._term_cwd = self.repo_root
        self._pty_lock = threading.Lock()
        self._pty: InteractivePTYSession | None = None

        self._lsp_lock = threading.Lock()
        self._lsp: LSPManager | None = None
        self._emb_lock = threading.Lock()
        self._emb_store: LocalEmbeddingStore | None = None
        self._idx_lock = threading.Lock()
        self._code_index: CodeIndex | None = None
        self._idx_last_sync: float = 0.0
        self._gw_lock = threading.Lock()
        self._inline_gw: ModelGateway | None = None
        self._inline_env_sig: tuple[int, int] | None = None

    def close(self) -> None:
        self.cancel()
        self.pty_stop()
        with self._gw_lock:
            if self._inline_gw is not None:
                with contextlib.suppress(Exception):
                    self._inline_gw.close()
                self._inline_gw = None
                self._inline_env_sig = None
        with self._lsp_lock:
            if self._lsp is not None:
                with contextlib.suppress(Exception):
                    self._lsp.close()
                self._lsp = None
        with self._emb_lock:
            if self._emb_store is not None:
                with contextlib.suppress(Exception):
                    self._emb_store.close()
                self._emb_store = None
        with self._idx_lock:
            if self._code_index is not None:
                with contextlib.suppress(Exception):
                    self._code_index.close()
                self._code_index = None

    def is_running(self) -> bool:
        with self._run_lock:
            return self._running

    def is_parallel_running(self) -> bool:
        with self._parallel_lock:
            return self._parallel_running

    def reset_chat(self) -> None:
        with self._run_lock:
            self._chat_turns.clear()
            self._last_session_id = ""
        self.hub.publish("chat_reset", {})

    def _build_prompt_with_history(self, task: str, *, continue_chat: bool) -> str:
        if not continue_chat:
            return task.strip()
        with self._run_lock:
            turns = list(self._chat_turns[-_MAX_CHAT_TURNS:])
        if not turns:
            return task.strip()
        lines = ["Prior conversation context in this workspace:"]
        for i, t in enumerate(turns, 1):
            changed = ", ".join(t.get("changed_files") or [])[:200]
            line = f"{i}. User: {t['task']} -> {t['status']}: {t['reason']}"
            if changed:
                line += f" (changed: {changed})"
            lines.append(line)
        lines.append("")
        lines.append(f"Follow-up request:\n{task.strip()}")
        return "\n".join(lines)

    def refresh_hunks(self, *, staged: bool = False) -> tuple[list[dict[str, Any]], str]:
        hunks, raw_redacted = get_structured_diff_hunks(
            self.repo_root, staged=staged, include_untracked=not staged
        )
        with self._hunk_lock:
            self._hunk_cache = {h.id: h for h in hunks}
        return [h.to_public_dict() for h in hunks], raw_redacted

    def apply_hunk(
        self, *, hunk_id: str = "", patch: str = "", reverse: bool = False
    ) -> dict[str, Any]:
        if hunk_id:
            with self._hunk_lock:
                cached = self._hunk_cache.get(hunk_id)
            if cached is not None:
                return apply_single_hunk(
                    self.repo_root,
                    cached.raw_patch,
                    reverse=reverse,
                    untracked_path=cached.path if cached.untracked else "",
                )
            return {"ok": False, "error": f"Unknown or stale hunk id: {hunk_id}"}
        return apply_single_hunk(self.repo_root, patch, reverse=reverse)

    def get_diagnostics(self, rel_path: str) -> dict[str, Any]:
        with self._lsp_lock:
            if self._lsp is None:
                self._lsp = LSPManager(self.repo_root)
            mgr = self._lsp
        report = mgr.get_diagnostics(rel_path, wait_seconds=4.0)
        return report.model_dump()

    def _get_synced_index(self, *, force: bool = False) -> CodeIndex:
        if self._code_index is None:
            self._code_index = CodeIndex(self.repo_root)
            force = True
        now = time.monotonic()
        if force or (now - self._idx_last_sync) > 15.0:
            self._code_index.sync()
            self._idx_last_sync = now
        return self._code_index

    def invalidate_index(self) -> None:
        with self._idx_lock:
            self._idx_last_sync = 0.0

    def ide_definition(self, name: str, *, current_path: str = "") -> dict[str, Any]:
        with self._idx_lock:
            return ide_definition(self._get_synced_index(), name, current_path=current_path)

    def ide_references(self, name: str) -> dict[str, Any]:
        with self._idx_lock:
            return ide_references(self._get_synced_index(), name)

    def ide_rename(
        self, old_name: str, new_name: str, *, dry_run: bool = True, approved: bool = False
    ) -> dict[str, Any]:
        with self._idx_lock:
            return ide_rename(
                self.repo_root,
                self._get_synced_index(),
                old_name,
                new_name,
                dry_run=dry_run,
                approved=approved,
            )

    def invalidate_gateway(self) -> None:
        """Close and clear the cached inline-completion gateway after settings changes."""
        with self._gw_lock:
            if self._inline_gw is not None:
                with contextlib.suppress(Exception):
                    self._inline_gw.close()
                self._inline_gw = None
                self._inline_env_sig = None

    def _env_signature(self) -> tuple[int, int] | None:
        env_path = self.repo_root / ".env"
        try:
            st = env_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def ide_complete(self, *, rel_path: str, prefix: str, suffix: str) -> dict[str, Any]:
        from forge.safety.path_policy import is_sensitive_read_path

        if rel_path and is_sensitive_read_path(rel_path):
            return {"ok": False, "error": "Refusing inline completion on sensitive file."}
        with self._gw_lock:
            sig = self._env_signature()
            if self._inline_gw is None or sig != self._inline_env_sig:
                if self._inline_gw is not None:
                    with contextlib.suppress(Exception):
                        self._inline_gw.close()
                cfg = load_config(repo_root=self.repo_root)
                self._inline_gw = build_gateway(cfg)
                self._inline_env_sig = sig
            return ide_inline_complete(
                self.repo_root,
                rel_path=rel_path,
                prefix=prefix,
                suffix=suffix,
                gateway=self._inline_gw,
            )

    def ide_outline(self, rel_path: str) -> dict[str, Any]:
        return ide_file_outline(self.repo_root, rel_path)

    def ide_edit_selection(
        self,
        *,
        rel_path: str,
        selection: str,
        instruction: str,
        before: str = "",
        after: str = "",
    ) -> dict[str, Any]:
        from forge.safety.path_policy import is_sensitive_read_path

        if rel_path and is_sensitive_read_path(rel_path):
            return {"ok": False, "error": "Refusing inline edit on sensitive file."}
        with self._gw_lock:
            sig = self._env_signature()
            if self._inline_gw is None or sig != self._inline_env_sig:
                if self._inline_gw is not None:
                    with contextlib.suppress(Exception):
                        self._inline_gw.close()
                cfg = load_config(repo_root=self.repo_root)
                self._inline_gw = build_gateway(cfg)
                self._inline_env_sig = sig
            return ide_edit_selection(
                self.repo_root,
                rel_path=rel_path,
                selection=selection,
                instruction=instruction,
                before=before,
                after=after,
                gateway=self._inline_gw,
            )

    def semantic_search(self, query: str) -> list[dict[str, Any]]:
        cfg = load_config(repo_root=self.repo_root)
        fdir = resolve_forge_dir(self.repo_root, cfg)
        with self._emb_lock:
            if (
                self._emb_store is None
                or self._emb_store.ollama_embed_model != cfg.ollama_embed_model.strip()
            ):
                if self._emb_store is not None:
                    with contextlib.suppress(Exception):
                        self._emb_store.close()
                self._emb_store = LocalEmbeddingStore(
                    fdir / "embeddings.db",
                    ollama_base_url=cfg.ollama_base_url,
                    ollama_embed_model=cfg.ollama_embed_model,
                )
            store = self._emb_store
            store.index_repo_incremental(self.repo_root, ignored_dirs=_IGNORED_TREE_DIRS)
            return store.search(query, limit=12)

    def pty_status(self) -> dict[str, Any]:
        with self._pty_lock:
            alive = self._pty is not None and self._pty.is_alive
        return {"available": is_pty_available(), "running": alive}

    def pty_start(self, *, cols: int = 120, rows: int = 30) -> tuple[int, dict[str, Any]]:
        if not is_pty_available():
            return HTTPStatus.NOT_IMPLEMENTED, {
                "ok": False,
                "available": False,
                "error": "Interactive PTY requires optional `pywinpty` on Windows (`pip install forge-agent[pty]`).",
            }
        with self._pty_lock:
            if self._pty is not None and self._pty.is_alive:
                return HTTPStatus.OK, {
                    "ok": True,
                    "running": True,
                    "message": "PTY already running.",
                }
            session = InteractivePTYSession(self.repo_root, cols=cols, rows=rows)
            ok, msg = session.start()
            if not ok:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False,
                    "running": False,
                    "error": msg,
                }
            self._pty = session
        return HTTPStatus.OK, {"ok": True, "running": True, "message": msg}

    def pty_write(self, data: str) -> tuple[int, dict[str, Any]]:
        with self._pty_lock:
            session = self._pty
        if session is None or not session.is_alive:
            return HTTPStatus.CONFLICT, {"ok": False, "error": "PTY is not running."}
        ok = session.write(data)
        return (
            (HTTPStatus.OK, {"ok": True})
            if ok
            else (
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": "Failed to write to PTY."},
            )
        )

    def pty_read(self, *, raw: bool = False) -> dict[str, Any]:
        with self._pty_lock:
            session = self._pty
        if session is None:
            return {"available": is_pty_available(), "running": False, "output": ""}
        return {
            "available": is_pty_available(),
            "running": session.is_alive,
            "output": session.read_output(raw=raw),
        }

    def pty_resize(self, cols: int, rows: int) -> dict[str, Any]:
        with self._pty_lock:
            session = self._pty
        if session is not None and session.is_alive:
            session.resize(cols, rows)
            return {"ok": True}
        return {"ok": False}

    def pty_stop(self) -> dict[str, Any]:
        with self._pty_lock:
            session = self._pty
            self._pty = None
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()
        return {"ok": True, "running": False}

    def run_terminal_command(
        self, cmd: str, *, approved: bool = False
    ) -> tuple[int, dict[str, Any]]:
        cfg = load_config(repo_root=self.repo_root)
        if cmd == "cd" or cmd.startswith("cd "):
            target_raw = cmd[2:].strip().strip('"').strip("'")
            with self._term_lock:
                cur_cwd = self._term_cwd
            target = (self.repo_root if not target_raw else (cur_cwd / target_raw)).resolve()
            try:
                target.relative_to(self.repo_root)
            except ValueError:
                return HTTPStatus.FORBIDDEN, {
                    "ok": False,
                    "error": "Blocked: cannot cd outside repository root.",
                }
            if not target.is_dir():
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "error": f"Directory not found: {target_raw}",
                }
            with self._term_lock:
                self._term_cwd = target
            rel_cwd = target.relative_to(self.repo_root).as_posix() or "."
            return HTTPStatus.OK, {
                "ok": True,
                "cwd": rel_cwd,
                "execution": {
                    "command": cmd,
                    "cwd": str(target),
                    "exit_code": 0,
                    "stdout_tail": rel_cwd,
                    "stderr_tail": "",
                    "combined_tail": rel_cwd,
                    "duration_ms": 1,
                },
            }

        pol_decision = evaluate_command_policy(
            cmd,
            mode=RunMode.AUTO,
            allow_network_commands=cfg.allow_network_commands,
            auto_approve_safe_commands=True,
            explicit_approve_ask=approved,
        )
        if not pol_decision.allowed:
            return HTTPStatus.FORBIDDEN, {
                "ok": False,
                "blocked": True,
                "requires_approval": pol_decision.requires_approval,
                "error": f"{pol_decision.command_class.value}: {pol_decision.reason}",
            }
        with self._term_lock:
            cwd = self._term_cwd
        exec_res = run_subprocess_command(
            cmd,
            cwd=str(cwd),
            timeout_seconds=30.0,
            max_output_chars=16_000,
        )
        dumped = exec_res.model_dump()
        dumped["stdout_tail"] = strip_ansi(dumped.get("stdout_tail", ""))
        dumped["stderr_tail"] = strip_ansi(dumped.get("stderr_tail", ""))
        dumped["combined_tail"] = strip_ansi(dumped.get("combined_tail", ""))
        rel_cwd = cwd.relative_to(self.repo_root).as_posix() or "."
        return HTTPStatus.OK, {
            "ok": exec_res.exit_code == 0,
            "cwd": rel_cwd,
            "execution": dumped,
        }

    def start_run(
        self,
        *,
        task: str,
        mode: str = "edit",
        sandbox: str = "host",
        verify_command: str = "",
        approve_plan: bool = True,
        plan_only: bool = False,
        context_refs: list[str] | None = None,
        continue_chat: bool = True,
    ) -> tuple[bool, str]:
        with self._run_lock:
            if self._running:
                return False, "An agent run is already active."
            self._running = True
            self._cancel_event.clear()

        full_task = self._build_prompt_with_history(task, continue_chat=continue_chat)
        if context_refs:
            refs_line = "Context references: " + ", ".join(
                redact_text(r) for r in context_refs[:12]
            )
            full_task = f"{full_task}\n\n{refs_line}"

        def _worker() -> None:
            runner: AgentRunner | None = None
            try:
                cfg = load_config(repo_root=self.repo_root)
                run_mode = (
                    RunMode(mode.lower())
                    if mode.lower() in {"ask", "edit", "auto"}
                    else cfg.forge_mode
                )
                cmd_sb: Any = None
                if sandbox == "win-restricted":
                    from forge.sandbox.win_sandbox import WindowsRestrictedSandbox

                    cmd_sb = WindowsRestrictedSandbox(self.repo_root)
                elif sandbox == "docker":
                    from forge.sandbox.container import DockerSandbox

                    cmd_sb = DockerSandbox(
                        self.repo_root, network_enabled=cfg.allow_network_commands
                    )
                elif sandbox == "os":
                    from forge.sandbox.os_sandbox import OSSandbox

                    cmd_sb = OSSandbox(self.repo_root, network_enabled=cfg.allow_network_commands)

                def _on_approve_plan(
                    steps: list[str], summary: str
                ) -> tuple[bool, list[str] | None]:
                    with self._run_lock:
                        if self._cancel_event.is_set():
                            return (False, None)
                        self._plan_event.clear()
                        self._plan_decision = (False, None)
                        self._pending_plan = {
                            "summary": redact_text(summary),
                            "steps": [redact_text(s) for s in steps],
                        }
                        pending_copy = dict(self._pending_plan)
                    self.hub.publish("plan_approval_needed", pending_copy)
                    self._plan_event.wait(timeout=300.0)
                    with self._run_lock:
                        dec = self._plan_decision
                        self._pending_plan = None
                    self.hub.publish("plan_approval_resolved", {"approved": dec[0]})
                    return dec

                callbacks = AgentCallbacks(
                    on_state=lambda s, r: self.hub.publish(
                        "state", {"state": s.value, "reason": redact_text(r)}
                    ),
                    on_plan=lambda steps, summary: self.hub.publish(
                        "plan",
                        {"steps": [redact_text(s) for s in steps], "summary": redact_text(summary)},
                    ),
                    on_tool=lambda n, ok, ms, detail: self.hub.publish(
                        "tool",
                        {
                            "name": n,
                            "ok": ok,
                            "duration_ms": ms,
                            "detail": redact_text(detail[:300]),
                        },
                    ),
                    on_verify=lambda v: self.hub.publish("verify", v.model_dump()),
                    on_model=lambda r: self.hub.publish(
                        "model",
                        {
                            "provider": r.provider,
                            "model": r.model,
                            "prompt_tokens": r.prompt_tokens,
                            "completion_tokens": r.completion_tokens,
                            "total_tokens": r.total_tokens,
                            "latency_ms": r.latency_ms,
                            "cost_usd": r.cost_usd,
                        },
                    ),
                    on_token=lambda d: self.hub.publish("token", {"delta": redact_text(d)}),
                    on_info=lambda m: self.hub.publish("info", {"message": redact_text(m)}),
                    on_approve_plan=_on_approve_plan if (approve_plan and not plan_only) else None,
                )
                runner = AgentRunner(
                    config=cfg,
                    repo_root=self.repo_root,
                    callbacks=callbacks,
                    approvals=self.approvals,
                    docker_sandbox=cmd_sb,
                    cancel_event=self._cancel_event,
                )
                with self._run_lock:
                    self._active_runner = runner
                self.hub.publish(
                    "run_started",
                    {"task": redact_text(task), "mode": run_mode.value, "sandbox": sandbox},
                )
                verdict: FinalVerdict = runner.run(
                    full_task,
                    mode=run_mode,
                    plan_only=plan_only,
                    verify_command=verify_command.strip() or None,
                )
                self._last_verdict = verdict.model_dump()
                with self._run_lock:
                    self._last_session_id = verdict.session_id
                    self._chat_turns.append(
                        {
                            "task": redact_text(task[:300]),
                            "status": verdict.status.value,
                            "reason": redact_text(verdict.reason[:240]),
                            "changed_files": list(verdict.changed_files[:12]),
                            "session_id": verdict.session_id,
                        }
                    )
                    if len(self._chat_turns) > _MAX_CHAT_TURNS:
                        self._chat_turns = self._chat_turns[-_MAX_CHAT_TURNS:]
                self.hub.publish("verdict", self._last_verdict)
            except Exception as exc:
                self.hub.publish("error", {"message": redact_text(f"{type(exc).__name__}: {exc}")})
            finally:
                if runner is not None:
                    runner.close()
                with self._run_lock:
                    self._active_runner = None
                    self._running = False
                    self._pending_plan = None
                self.hub.publish("run_finished", {"running": False})

        threading.Thread(target=_worker, daemon=True).start()
        return True, "Run started."

    def steer(self, instruction: str) -> bool:
        with self._run_lock:
            runner = self._active_runner
        if runner is None:
            return False
        runner.steer(instruction)
        self.hub.publish("info", {"message": f"Queued steering: {redact_text(instruction)}"})
        return True

    def cancel(self) -> bool:
        with self._run_lock:
            self._cancel_event.set()
            self._plan_decision = (False, None)
            self._plan_event.set()
        self.approvals.cancel_pending()
        self.hub.publish("info", {"message": "Cancellation requested."})
        return True

    def cancel_parallel(self) -> bool:
        self._parallel_cancel.set()
        self.hub.publish("info", {"message": "Parallel batch cancellation requested."})
        return True

    def snapshot_status(self) -> dict[str, Any]:
        with self._run_lock:
            return {
                "running": self._running,
                "parallel_running": self._parallel_running,
                "parallel_results": list(self._parallel_results),
                "chat_turns": len(self._chat_turns),
                "last_session_id": self._last_session_id,
                "pending_plan": dict(self._pending_plan) if self._pending_plan else None,
                "last_verdict": dict(self._last_verdict) if self._last_verdict else None,
            }

    def snapshot_parallel_status(self) -> dict[str, Any]:
        with self._run_lock:
            return {
                "running": self._parallel_running,
                "results": list(self._parallel_results),
            }

    def resolve_plan(self, approved: bool, edited_steps: list[str] | None) -> bool:
        with self._run_lock:
            if self._pending_plan is None:
                return False
            self._plan_decision = (approved, edited_steps)
            self._plan_event.set()
        return True

    def start_parallel(self, specs_raw: list[dict[str, Any]]) -> tuple[bool, str]:
        specs = [
            ParallelTaskSpec(
                id=str(item.get("id") or f"wt_{i + 1}"),
                task=str(item.get("task") or "").strip(),
                verify_command=str(item.get("verify_command") or "").strip(),
                mode=str(item.get("mode") or "edit"),
                apply_on_pass=bool(item.get("apply_on_pass", False)),
            )
            for i, item in enumerate(specs_raw[:5])
            if str(item.get("task") or "").strip()
        ]
        if not specs:
            return False, "At least one non-empty task is required."
        with self._parallel_lock:
            if self._parallel_running:
                return False, "Parallel worktree batch already running."
            self._parallel_running = True
            self._parallel_cancel.clear()
            self._parallel_results = []

        def _on_progress(res: ParallelTaskResult) -> None:
            dumped = res.model_dump()
            with self._parallel_lock:
                self._parallel_results.append(dumped)
            self.hub.publish("parallel_progress", dumped)

        def _worker() -> None:
            try:
                cfg = load_config(repo_root=self.repo_root)
                self.hub.publish("parallel_started", {"count": len(specs)})
                results = run_parallel_tasks(
                    self.repo_root,
                    specs,
                    config=cfg,
                    max_workers=min(3, len(specs)),
                    cancel_event=self._parallel_cancel,
                    on_progress=_on_progress,
                )
                dumped = [r.model_dump() for r in results]
                with self._parallel_lock:
                    self._parallel_results = dumped
                self.hub.publish("parallel_finished", {"results": dumped})
            except Exception as exc:
                self.hub.publish("error", {"message": redact_text(f"{type(exc).__name__}: {exc}")})
                self.hub.publish("parallel_finished", {"results": list(self._parallel_results)})
            finally:
                with self._parallel_lock:
                    self._parallel_running = False

        threading.Thread(target=_worker, daemon=True).start()
        return True, f"Started {len(specs)} parallel worktree task(s)."
