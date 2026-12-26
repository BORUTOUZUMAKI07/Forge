"""Pure-Python loopback-only HTTP + SSE server for the Forge Local Web IDE Workbench."""

from __future__ import annotations

import contextlib
import json
import mimetypes
import os
import queue
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from forge import __version__
from forge.agent.loop import AgentCallbacks, AgentRunner
from forge.agent.parallel import ParallelTaskResult, ParallelTaskSpec, run_parallel_tasks
from forge.agent.walkthrough import load_walkthrough
from forge.config import load_config, resolve_forge_dir
from forge.context.embeddings import LocalEmbeddingStore
from forge.errors import ConfigError, ForgeError
from forge.lsp.manager import LSPManager
from forge.safety.approvals import ApprovalManager
from forge.safety.path_policy import (
    is_protected_write_path,
    is_sensitive_read_path,
    validate_session_id,
)
from forge.safety.policy import evaluate_command_policy
from forge.safety.redact import redact_text
from forge.safety.workspace import WorkspaceJail
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter
from forge.tools.search import _search_python, _search_with_rg
from forge.tools.shell import run_subprocess_command
from forge.types import FinalVerdict, RunMode
from forge.web.git_ops import (
    DiffHunk,
    apply_single_hunk,
    get_structured_diff_hunks,
    gh_create_pr,
    git_checkout_branch,
    git_commit,
    git_push,
    git_stage,
    git_status_summary,
)
from forge.web.security import (
    COOKIE_NAME,
    extract_token,
    generate_session_token,
    is_valid_host,
    is_valid_origin,
    verify_token,
)
from forge.web.updater import check_for_updates

_STATIC_DIR = Path(__file__).parent / "static"
_IGNORED_TREE_DIRS = frozenset(
    {
        ".git",
        ".forge",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)
_MAX_BODY_BYTES = 2 * 1024 * 1024
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_MAX_CHAT_TURNS = 8


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _write_preserving_eol_and_bom(target: Path, content: str) -> None:
    """Atomically write `content` preserving any existing UTF-8 BOM and CRLF/LF convention."""
    has_bom = False
    use_crlf = False
    if target.is_file():
        with contextlib.suppress(OSError):
            existing = target.read_bytes()
            has_bom = existing.startswith(b"\xef\xbb\xbf")
            sample = existing[3:] if has_bom else existing
            use_crlf = b"\r\n" in sample
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if use_crlf:
        normalized = normalized.replace("\n", "\r\n")
    raw = normalized.encode("utf-8")
    if has_bom:
        raw = b"\xef\xbb\xbf" + raw
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.forge_tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, target)


class _EventHub:
    """Thread-safe fan-out hub broadcasting JSON events to active SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[str]] = []
        self._history: list[dict[str, Any]] = []

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._clients.remove(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"type": event_type, "ts": time.time(), "data": data}
        encoded = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            self._history.append(payload)
            if len(self._history) > 200:
                self._history = self._history[-200:]
            for q in list(self._clients):
                with contextlib.suppress(queue.Full):
                    q.put_nowait(encoded)

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history[-limit:])


class _InteractiveApprovalBridge(ApprovalManager):
    """Bridges tool `approve_command()` calls to the Web IDE Approval Inbox modal."""

    def __init__(self, hub: _EventHub) -> None:
        super().__init__(interactive=True)
        self._hub = hub
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending: dict[str, Any] | None = None
        self._decision: str = "deny"
        self._session_allows: set[str] = set()
        self._counter = 0

    def approve_command(self, command: str, reason: str) -> bool:
        key = command.strip()
        with self._lock:
            if key in self._session_allows:
                return True
            self._counter += 1
            req_id = f"apr_{self._counter}"
            self._event.clear()
            self._decision = "deny"
            self._pending = {
                "id": req_id,
                "command": redact_text(command),
                "reason": redact_text(reason),
            }
        self._hub.publish("approval_needed", dict(self._pending))
        self._event.wait(timeout=180.0)
        with self._lock:
            decision = self._decision
            if decision == "session":
                self._session_allows.add(key)
            self._pending = None
        self._hub.publish("approval_resolved", {"id": req_id, "decision": decision})
        return decision in {"once", "session", "project"}

    def resolve(self, req_id: str, decision: str) -> bool:
        with self._lock:
            if self._pending is None or self._pending["id"] != req_id:
                return False
            self._decision = (
                decision if decision in {"once", "session", "project", "deny"} else "deny"
            )
            self._event.set()
            return True

    def cancel_pending(self) -> None:
        """Immediately unblock any waiting approval request with deny."""
        with self._lock:
            if self._pending is not None:
                self._decision = "deny"
                self._event.set()

    def current(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._pending) if self._pending is not None else None


class _WorkbenchState:
    """Shared controller connecting HTTP/SSE handlers to Forge's local AgentRunner."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self.jail = WorkspaceJail(self.repo_root)
        self.hub = _EventHub()
        self.approvals = _InteractiveApprovalBridge(self.hub)
        self._run_lock = threading.Lock()
        self._running = False
        self._active_runner: AgentRunner | None = None
        self._cancel_event = threading.Event()
        self._plan_event = threading.Event()
        self._pending_plan: dict[str, Any] | None = None
        self._plan_decision: tuple[bool, list[str] | None] = (False, None)
        self._last_verdict: dict[str, Any] | None = None

        # Multi-turn conversation continuity
        self._chat_turns: list[dict[str, Any]] = []
        self._last_session_id = ""

        # Async parallel worktree state
        self._parallel_lock = threading.Lock()
        self._parallel_running = False
        self._parallel_cancel = threading.Event()
        self._parallel_results: list[dict[str, Any]] = []

        # Server-side unredacted diff hunk cache (avoids [REDACTED] corrupting `git apply`)
        self._hunk_lock = threading.Lock()
        self._hunk_cache: dict[str, DiffHunk] = {}

        # Persistent terminal working directory (jailed inside repo_root)
        self._term_lock = threading.Lock()
        self._term_cwd = self.repo_root

        # Lazy reusable services (closed cleanly on shutdown)
        self._lsp_lock = threading.Lock()
        self._lsp: LSPManager | None = None
        self._emb_lock = threading.Lock()
        self._emb_store: LocalEmbeddingStore | None = None

    def close(self) -> None:
        self.cancel()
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
        return apply_single_hunk(self.repo_root, patch, reverse=reverse)

    def get_diagnostics(self, rel_path: str) -> dict[str, Any]:
        with self._lsp_lock:
            if self._lsp is None:
                self._lsp = LSPManager(self.repo_root)
            mgr = self._lsp
        report = mgr.get_diagnostics(rel_path, wait_seconds=4.0)
        return report.model_dump()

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

    def run_terminal_command(
        self, cmd: str, *, approved: bool = False
    ) -> tuple[int, dict[str, Any]]:
        cfg = load_config(repo_root=self.repo_root)
        # Persistent jailed `cd` handling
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
        dumped["stdout_tail"] = _strip_ansi(dumped.get("stdout_tail", ""))
        dumped["stderr_tail"] = _strip_ansi(dumped.get("stderr_tail", ""))
        dumped["combined_tail"] = _strip_ansi(dumped.get("combined_tail", ""))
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
                    self._plan_event.clear()
                    self._plan_decision = (False, None)
                    self._pending_plan = {
                        "summary": redact_text(summary),
                        "steps": [redact_text(s) for s in steps],
                    }
                    self.hub.publish("plan_approval_needed", dict(self._pending_plan))
                    self._plan_event.wait(timeout=300.0)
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
        self._cancel_event.set()
        self._parallel_cancel.set()
        self._plan_decision = (False, None)
        self._plan_event.set()
        self.approvals.cancel_pending()
        self.hub.publish("info", {"message": "Cancellation requested."})
        return True

    def resolve_plan(self, approved: bool, edited_steps: list[str] | None) -> bool:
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


def _list_repo_tree(repo_root: Path, max_files: int = 800) -> list[str]:
    """List repo files using pruned `os.walk` so huge ignored dirs are never descended into."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_TREE_DIRS)
        base = Path(dirpath)
        for fname in sorted(filenames):
            if len(files) >= max_files:
                return files
            fp = base / fname
            try:
                rel = fp.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if is_sensitive_read_path(rel):
                continue
            files.append(rel)
    return files


def _read_safe_env_status(repo_root: Path) -> dict[str, Any]:
    """Return safe config & provider readiness (NEVER returns raw API key values)."""
    cfg = load_config(repo_root=repo_root)
    return {
        "version": __version__,
        "repo_name": repo_root.name,
        "repo_root": str(repo_root),
        "mode": cfg.forge_mode.value,
        "default_model": cfg.default_model,
        "fast_model": cfg.fast_model,
        "max_steps": cfg.max_steps,
        "max_repairs": cfg.max_repairs,
        "ollama_base_url": cfg.ollama_base_url,
        "ollama_model": cfg.ollama_model,
        "ollama_embed_model": cfg.ollama_embed_model,
        "providers": {
            "groq": bool(cfg.groq_api_key and cfg.groq_api_key.get_secret_value().strip()),
            "gemini": bool(cfg.gemini_api_key and cfg.gemini_api_key.get_secret_value().strip()),
            "openrouter": bool(
                cfg.openrouter_api_key and cfg.openrouter_api_key.get_secret_value().strip()
            ),
            "openai": bool(cfg.openai_api_key and cfg.openai_api_key.get_secret_value().strip()),
            "anthropic": bool(
                cfg.anthropic_api_key and cfg.anthropic_api_key.get_secret_value().strip()
            ),
            "ollama": bool(cfg.ollama_model.strip()),
        },
        "sandboxes": _available_sandboxes(),
    }


def _available_sandboxes() -> list[str]:
    import sys

    options = ["host", "worktree"]
    if sys.platform == "win32":
        options.append("win-restricted")
    else:
        from forge.sandbox.os_sandbox import detect_os_sandbox_backend

        if detect_os_sandbox_backend() != "none":
            options.append("os")
    from forge.sandbox.container import DockerSandbox

    if DockerSandbox.is_available():
        options.append("docker")
    return options


def _update_local_env(repo_root: Path, updates: dict[str, str]) -> dict[str, Any]:
    """Safely update allowlisted keys in `<repo_root>/.env` without echoing secret values."""
    allowed_keys = {
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "OLLAMA_EMBED_MODEL",
        "DEFAULT_MODEL",
        "FAST_MODEL",
        "FORGE_MODE",
    }
    clean_updates: dict[str, str] = {}
    for k, v in updates.items():
        key = str(k).strip().upper()
        if key not in allowed_keys:
            continue
        val = str(v).replace("\r", "").replace("\n", "").strip()
        if val:
            clean_updates[key] = val
    if not clean_updates:
        return {"ok": False, "error": "No valid settings provided."}
    env_path = repo_root / ".env"
    existing_lines = (
        env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if env_path.is_file()
        else []
    )
    written: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            k_part = line.split("=", 1)[0].strip().upper()
            if k_part in clean_updates:
                new_lines.append(f"{k_part}={clean_updates[k_part]}")
                written.add(k_part)
                continue
        new_lines.append(line)
    for key, val in clean_updates.items():
        if key not in written:
            new_lines.append(f"{key}={val}")
    atomic_write_text(env_path, "\n".join(new_lines) + "\n")
    return {"ok": True, "updated_keys": sorted(clean_updates.keys())}


def _make_handler(server_ref: ForgeWebServer) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: Any, *, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            *,
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_host_origin(self) -> bool:
            host = self.headers.get("Host", "")
            if not is_valid_host(host, server_ref.port):
                self._send_json({"error": "Invalid Host header."}, status=HTTPStatus.FORBIDDEN)
                return False
            origin = self.headers.get("Origin")
            if not is_valid_origin(origin, server_ref.port):
                self._send_json(
                    {"error": "Cross-origin request blocked."}, status=HTTPStatus.FORBIDDEN
                )
                return False
            return True

        def _require_auth(self, query: dict[str, list[str]]) -> bool:
            q_tok = query.get("token", [None])[0]
            provided = extract_token(dict(self.headers.items()), query_token=q_tok)
            if not verify_token(provided, server_ref.token):
                self._send_json(
                    {"error": "Unauthorized: valid launch token required."},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return {}
            if length <= 0 or length > _MAX_BODY_BYTES:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:
            if not self._check_host_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/":
                q_tok = query.get("token", [None])[0]
                provided = extract_token(dict(self.headers.items()), query_token=q_tok)
                if not verify_token(provided, server_ref.token):
                    html = (
                        b"<!doctype html><html><body style='font-family:sans-serif;background:#0c0c0e;"
                        b"color:#ececef;padding:48px'><h2>Forge Local Web IDE</h2>"
                        b"<p>Unauthorized. Open the exact authenticated launch URL printed by "
                        b"<code>forge web</code>.</p></body></html>"
                    )
                    self._send_bytes(
                        html, "text/html; charset=utf-8", status=HTTPStatus.UNAUTHORIZED
                    )
                    return
                index_file = _STATIC_DIR / "index.html"
                cookie_hdr = f"{COOKIE_NAME}={server_ref.token}; HttpOnly; SameSite=Strict; Path=/"
                self._send_bytes(
                    index_file.read_bytes(),
                    "text/html; charset=utf-8",
                    extra_headers={"Set-Cookie": cookie_hdr},
                )
                return

            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                if ".." in rel or "/" in rel or "\\" in rel:
                    self._send_json({"error": "Invalid static path."}, status=HTTPStatus.FORBIDDEN)
                    return
                target = (_STATIC_DIR / rel).resolve()
                if not target.is_file() or target.parent != _STATIC_DIR.resolve():
                    self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                    return
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                self._send_bytes(target.read_bytes(), ctype)
                return

            if not path.startswith("/api/"):
                self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                return
            if not self._require_auth(query):
                return

            ws = server_ref.state
            repo = ws.repo_root

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = ws.hub.subscribe()
                try:
                    hello = json.dumps({"running": ws.is_running()})
                    self.wfile.write(f"event: connected\ndata: {hello}\n\n".encode())
                    self.wfile.flush()
                    while not server_ref._stop_event.is_set():
                        try:
                            msg = q.get(timeout=15.0)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    ws.hub.unsubscribe(q)
                return

            if path == "/api/status":
                self._send_json(
                    {
                        "running": ws.is_running(),
                        "parallel_running": ws.is_parallel_running(),
                        "parallel_results": list(ws._parallel_results),
                        "chat_turns": len(ws._chat_turns),
                        "last_session_id": ws._last_session_id,
                        "settings": _read_safe_env_status(repo),
                        "pending_plan": ws._pending_plan,
                        "pending_approval": ws.approvals.current(),
                        "last_verdict": ws._last_verdict,
                        "recent_events": ws.hub.recent(60),
                    }
                )
                return

            if path == "/api/files":
                self._send_json({"files": _list_repo_tree(repo)})
                return

            if path == "/api/file":
                rel = (query.get("path", [""])[0] or "").strip()
                if not rel:
                    self._send_json({"error": "path is required"}, status=HTTPStatus.BAD_REQUEST)
                    return
                try:
                    resolved = ws.jail.resolve(rel, must_exist=True)
                    norm_rel = ws.jail.relative(resolved)
                except ForgeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                    return
                if is_sensitive_read_path(norm_rel):
                    self._send_json(
                        {"error": "Sensitive file read blocked."}, status=HTTPStatus.FORBIDDEN
                    )
                    return
                if not resolved.is_file():
                    self._send_json({"error": "Not a file."}, status=HTTPStatus.NOT_FOUND)
                    return
                text = resolved.read_text(encoding="utf-8", errors="replace")
                self._send_json(
                    {"path": norm_rel, "content": text[:200_000], "truncated": len(text) > 200_000}
                )
                return

            if path == "/api/diagnostics":
                rel = (query.get("path", [""])[0] or "").strip()
                if not rel:
                    self._send_json({"error": "path is required"}, status=HTTPStatus.BAD_REQUEST)
                    return
                try:
                    resolved = ws.jail.resolve(rel, must_exist=True)
                    norm_rel = ws.jail.relative(resolved)
                except ForgeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                    return
                if is_sensitive_read_path(norm_rel):
                    self._send_json(
                        {"error": "Sensitive file access blocked."}, status=HTTPStatus.FORBIDDEN
                    )
                    return
                self._send_json(ws.get_diagnostics(norm_rel))
                return

            if path == "/api/search":
                pattern = (query.get("q", [""])[0] or "").strip()
                if not pattern:
                    self._send_json({"matches": [], "truncated": False})
                    return
                import shutil

                rg_bin = shutil.which("rg")
                try:
                    if rg_bin:
                        matches, trunc = _search_with_rg(
                            rg_bin=rg_bin,
                            pattern=pattern,
                            search_root=repo,
                            repo_root=repo,
                            glob=None,
                            max_results=80,
                            case_sensitive=False,
                            timeout=10.0,
                        )
                    else:
                        matches, trunc = _search_python(
                            pattern=pattern,
                            search_root=repo,
                            repo_root=repo,
                            glob=None,
                            max_results=80,
                            case_sensitive=False,
                        )
                    self._send_json({"matches": matches, "truncated": trunc})
                except Exception as exc:
                    self._send_json({"error": redact_text(str(exc)), "matches": []})
                return

            if path == "/api/semantic":
                q_text = (query.get("q", [""])[0] or "").strip()
                if not q_text:
                    self._send_json({"results": []})
                    return
                self._send_json({"results": ws.semantic_search(q_text)})
                return

            if path == "/api/parallel/status":
                self._send_json(
                    {
                        "running": ws.is_parallel_running(),
                        "results": list(ws._parallel_results),
                    }
                )
                return

            if path == "/api/sessions":
                cfg = load_config(repo_root=repo)
                db_path = resolve_forge_dir(repo, cfg) / "state.db"
                if not db_path.is_file():
                    self._send_json({"sessions": []})
                    return
                with ForgeStore(db_path) as store:
                    items = [r.model_dump() for r in store.list_sessions(limit=50)]
                self._send_json({"sessions": items})
                return

            if path == "/api/walkthrough":
                sid = (query.get("session_id", [""])[0] or "").strip()
                try:
                    validate_session_id(sid)
                except ConfigError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = load_config(repo_root=repo)
                fdir = resolve_forge_dir(repo, cfg)
                md = load_walkthrough(fdir, sid)
                if md is None:
                    self._send_json({"session_id": sid, "markdown": None})
                    return
                self._send_json({"session_id": sid, "markdown": redact_text(md)})
                return

            if path == "/api/logs":
                sid = (query.get("session_id", [""])[0] or "").strip()
                try:
                    validate_session_id(sid)
                except ConfigError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = load_config(repo_root=repo)
                fdir = resolve_forge_dir(repo, cfg)
                events = TraceWriter.read_events(fdir / "traces" / f"{sid}.jsonl", tail=100)
                self._send_json({"session_id": sid, "events": events})
                return

            if path == "/api/git/status":
                self._send_json(git_status_summary(repo))
                return

            if path == "/api/git/diff":
                staged = query.get("staged", ["0"])[0] in {"1", "true", "yes"}
                hunks, raw = ws.refresh_hunks(staged=staged)
                self._send_json({"staged": staged, "hunks": hunks, "raw": raw})
                return

            if path == "/api/rules":
                rules_file = repo / "AGENTS.md"
                mem_file = resolve_forge_dir(repo, load_config(repo_root=repo)) / "memory.md"
                self._send_json(
                    {
                        "agents_md": rules_file.read_text(encoding="utf-8", errors="replace")
                        if rules_file.is_file()
                        else "",
                        "memory_md": mem_file.read_text(encoding="utf-8", errors="replace")
                        if mem_file.is_file()
                        else "",
                    }
                )
                return

            if path == "/api/update-check":
                self._send_json(check_for_updates())
                return

            if path == "/api/settings":
                self._send_json(_read_safe_env_status(repo))
                return

            self._send_json({"error": "Unknown API endpoint."}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._check_host_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if not path.startswith("/api/"):
                self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                return
            if not self._require_auth(query):
                return
            body = self._read_json_body()
            ws = server_ref.state
            repo = ws.repo_root

            if path == "/api/file/save":
                rel = str(body.get("path") or "").strip()
                content = body.get("content")
                if not rel or not isinstance(content, str):
                    self._send_json(
                        {"ok": False, "error": "path and string content are required."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                try:
                    resolved = ws.jail.resolve(rel, must_exist=False)
                    norm_rel = ws.jail.relative(resolved)
                except ForgeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                    return
                if is_sensitive_read_path(norm_rel):
                    self._send_json(
                        {"ok": False, "error": "Sensitive file write blocked."},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return
                blocked, reason = is_protected_write_path(norm_rel)
                if blocked:
                    self._send_json({"ok": False, "error": reason}, status=HTTPStatus.FORBIDDEN)
                    return
                _write_preserving_eol_and_bom(resolved, content)
                self._send_json(
                    {"ok": True, "path": norm_rel, "bytes": len(content.encode("utf-8"))}
                )
                return

            if path == "/api/run":
                task = str(body.get("task") or "").strip()
                if not task:
                    self._send_json(
                        {"ok": False, "error": "Task is required."}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                ok, msg = ws.start_run(
                    task=task,
                    mode=str(body.get("mode") or "edit"),
                    sandbox=str(body.get("sandbox") or "host"),
                    verify_command=str(body.get("verify_command") or ""),
                    approve_plan=bool(body.get("approve_plan", True)),
                    plan_only=bool(body.get("plan_only", False)),
                    context_refs=list(body.get("context_refs") or []),
                    continue_chat=bool(body.get("continue_chat", True)),
                )
                self._send_json(
                    {"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT
                )
                return

            if path == "/api/chat/new":
                ws.reset_chat()
                self._send_json({"ok": True})
                return

            if path == "/api/steer":
                instruction = str(body.get("instruction") or "").strip()
                ok = ws.steer(instruction) if instruction else False
                self._send_json({"ok": ok})
                return

            if path == "/api/cancel":
                self._send_json({"ok": ws.cancel()})
                return

            if path == "/api/plan/decision":
                approved = bool(body.get("approved", False))
                raw_steps = body.get("steps")
                steps = [str(s) for s in raw_steps] if isinstance(raw_steps, list) else None
                self._send_json({"ok": ws.resolve_plan(approved, steps)})
                return

            if path == "/api/approval/decision":
                req_id = str(body.get("id") or "")
                decision = str(body.get("decision") or "deny")
                self._send_json({"ok": ws.approvals.resolve(req_id, decision)})
                return

            if path == "/api/parallel":
                raw_tasks = body.get("tasks") or []
                if not isinstance(raw_tasks, list) or not raw_tasks:
                    self._send_json(
                        {"ok": False, "error": "tasks list required"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                ok, msg = ws.start_parallel(raw_tasks)
                self._send_json(
                    {"ok": ok, "message": msg},
                    status=HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT,
                )
                return

            if path == "/api/git/checkout":
                self._send_json(
                    git_checkout_branch(
                        repo, str(body.get("branch") or ""), create=bool(body.get("create", False))
                    )
                )
                return

            if path == "/api/git/stage":
                self._send_json(
                    git_stage(
                        repo, str(body.get("path") or ""), unstage=bool(body.get("unstage", False))
                    )
                )
                return

            if path == "/api/git/hunk":
                self._send_json(
                    ws.apply_hunk(
                        hunk_id=str(body.get("id") or ""),
                        patch=str(body.get("patch") or ""),
                        reverse=bool(body.get("reverse", False)),
                    )
                )
                return

            if path == "/api/git/commit":
                self._send_json(git_commit(repo, str(body.get("message") or "")))
                return

            if path == "/api/git/push":
                self._send_json(git_push(repo, approved=bool(body.get("approved", False))))
                return

            if path == "/api/git/pr":
                self._send_json(
                    gh_create_pr(
                        repo,
                        title=str(body.get("title") or ""),
                        body=str(body.get("body") or ""),
                        approved=bool(body.get("approved", False)),
                    )
                )
                return

            if path == "/api/rules":
                target = str(body.get("target") or "memory_md")
                content = str(body.get("content") or "")
                if target == "agents_md":
                    blocked, reason = is_protected_write_path("AGENTS.md")
                    if blocked:
                        self._send_json({"ok": False, "error": reason}, status=HTTPStatus.FORBIDDEN)
                        return
                    atomic_write_text(repo / "AGENTS.md", redact_text(content))
                else:
                    fdir = resolve_forge_dir(repo, load_config(repo_root=repo))
                    atomic_write_text(fdir / "memory.md", redact_text(content))
                self._send_json({"ok": True})
                return

            if path == "/api/settings":
                res = _update_local_env(repo, body.get("values") or {})
                self._send_json(
                    res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                )
                return

            if path == "/api/terminal":
                cmd = str(body.get("command") or "").strip()
                if not cmd:
                    self._send_json(
                        {"ok": False, "error": "command is required"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                status_code, payload = ws.run_terminal_command(
                    cmd, approved=bool(body.get("approved", False))
                )
                self._send_json(payload, status=status_code)
                return

            self._send_json({"error": "Unknown API endpoint."}, status=HTTPStatus.NOT_FOUND)

    return _Handler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses noisy tracebacks on benign client disconnects."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys

        exc = sys.exc_info()[1]
        if isinstance(
            exc, ConnectionAbortedError | ConnectionResetError | BrokenPipeError | TimeoutError
        ):
            return
        super().handle_error(request, client_address)


class ForgeWebServer:
    """Loopback-only local Web IDE server bound strictly to `127.0.0.1`."""

    def __init__(self, *, repo_root: Path, port: int = 0, token: str | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.token = token or generate_session_token()
        self.state = _WorkbenchState(self.repo_root)
        self._stop_event = threading.Event()
        self._serving = False
        handler_cls = _make_handler(self)
        self._httpd: ThreadingHTTPServer = _QuietThreadingHTTPServer(
            ("127.0.0.1", port), handler_cls
        )
        self.port = int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def launch_url(self) -> str:
        return f"{self.base_url}/?token={self.token}"

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self._httpd.serve_forever()
        finally:
            self._serving = False

    def shutdown(self) -> None:
        self._stop_event.set()
        self.state.close()
        if self._serving:
            with contextlib.suppress(Exception):
                self._httpd.shutdown()
        with contextlib.suppress(Exception):
            self._httpd.server_close()


def start_web_server(repo_root: Path, *, port: int = 0, open_browser: bool = True) -> None:
    """Run `forge web` on `127.0.0.1` until Ctrl-C."""
    import webbrowser

    srv = ForgeWebServer(repo_root=repo_root, port=port)
    print(
        f"Forge Web IDE running locally at:\n  {srv.launch_url}\nPress Ctrl-C to stop.", flush=True
    )
    if open_browser:
        webbrowser.open(srv.launch_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Forge Web IDE...")
    finally:
        srv.shutdown()
