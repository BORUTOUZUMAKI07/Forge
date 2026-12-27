"""Full-screen Textual terminal UI and testable controller for Forge.

The controller (`TUISessionController`) has zero dependency on `textual` so transcript,
diff preview, tool timeline, approval queue, and slash commands are fully unit-tested.
Install optional `textual` (`uv add textual`) to launch the full-screen terminal UI;
otherwise `forge tui` uses the built-in zero-dependency Rich Live interface.

The Textual app is wired to `AgentRunner` (live callbacks, inline approval prompts,
diff updates, MCP auto-mount, and `/resume`). `forge tui` remains the zero-dependency
interactive UI when `textual` is not installed.
"""

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.markup import escape

from forge.config import ForgeConfig, resolve_forge_dir
from forge.errors import ConfigError, ForgeError
from forge.safety.approvals import ApprovalChoice, ApprovalManager
from forge.safety.permissions import PermissionEngine
from forge.safety.redact import redact_text
from forge.store.db import ForgeStore
from forge.store.traces import TraceWriter
from forge.tools.git_tools import get_changed_files, get_git_diff_text, get_git_restore_paths
from forge.types import RunMode

_APPROVAL_CHOICES: dict[str, ApprovalChoice] = {
    "allow_once": "allow_once",
    "allow_session": "allow_session",
    "allow_project": "allow_project",
    "deny": "deny",
}


@dataclass(frozen=True)
class ApprovalRequest:
    """Pending inline approval item displayed in the TUI approval inbox."""

    action: str
    resource: str
    rule_source: str
    reason: str


@dataclass
class TUISessionController:
    """Headless state controller powering the full-screen Forge Textual app."""

    config: ForgeConfig
    repo_root: Path
    mode: RunMode = field(init=False)
    transcript: list[str] = field(default_factory=list)
    tool_events: list[str] = field(default_factory=list)
    diff_text: str = ""
    pending_approvals: list[ApprovalRequest] = field(default_factory=list)
    permissions: PermissionEngine = field(init=False)
    tokens_used: int = 0
    active_model: str = ""
    last_session_id: str = ""
    cancel_event: threading.Event | None = field(default=None, repr=False)
    on_approval: Callable[[ApprovalRequest], None] | None = field(default=None, repr=False)
    _approval_queues: dict[int, queue.Queue[str]] = field(default_factory=dict, repr=False)
    _approval_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.mode = self.config.forge_mode
        forge_dir = resolve_forge_dir(self.repo_root, self.config)
        self.permissions = PermissionEngine(
            project_rules_path=forge_dir / "permissions.json",
            forge_dir=self.config.forge_dir,
        )

    def list_recent_sessions(self, limit: int = 15) -> list[str]:
        db_path = resolve_forge_dir(self.repo_root, self.config) / "state.db"
        if not db_path.is_file():
            return []
        try:
            with ForgeStore(db_path) as store:
                return [
                    f"{r.id[:8]} [{r.status}] {redact_text(r.task)[:36]}"
                    for r in store.list_sessions(limit=limit)
                ]
        except Exception:
            return []

    def session_info(self, session_id: str) -> str:
        """Return a redacted session/verdict summary for /status <id>."""
        from forge.safety.path_policy import validate_session_id

        validate_session_id(session_id)
        db_path = resolve_forge_dir(self.repo_root, self.config) / "state.db"
        if not db_path.is_file():
            return "No state.db found."
        with ForgeStore(db_path) as store:
            sess = store.get_session(session_id)
            verd = store.get_verdict(session_id)
        if sess is None:
            return f"Session not found: {redact_text(session_id)}"
        text = f"{sess.id} | {sess.status} | {sess.mode} | {redact_text(sess.task)}"
        if verd is not None:
            text += f"\n  verdict={verd.status}: {redact_text(verd.reason)}"
        return text

    def trace_summary(self, session_id: str, tail: int = 20) -> list[str]:
        """Return redacted trace event lines for /logs <id>."""
        from forge.safety.path_policy import validate_session_id

        validate_session_id(session_id)
        path = resolve_forge_dir(self.repo_root, self.config) / "traces" / f"{session_id}.jsonl"
        events = TraceWriter.read_events(path, tail=tail)
        return [
            f"{str(ev.get('ts', ''))[11:19]} {ev.get('event')} {redact_text(str(ev.get('data'))[:120])}"
            for ev in events
        ]

    def push_token(self, delta: str) -> None:
        self.transcript.append(redact_text(delta))

    def push_tool(self, name: str, ok: bool, duration_ms: int, detail: str = "") -> None:
        badge = "PASS" if ok else "FAIL"
        suffix = f" — {redact_text(detail[:100])}" if detail else ""
        self.tool_events.append(f"{badge} {name} ({duration_ms}ms){suffix}")
        if len(self.tool_events) > 100:
            del self.tool_events[:-100]

    def enqueue_approval(self, req: ApprovalRequest) -> None:
        with self._approval_lock:
            self.pending_approvals.append(req)

    def request_approval(self, req: ApprovalRequest, *, timeout: float = 600.0) -> str:
        """Block until the user resolves this approval via /approve (deny on timeout or cancel)."""
        wait_q: queue.Queue[str] = queue.Queue(maxsize=1)
        with self._approval_lock:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return "deny"
            self._approval_queues[id(req)] = wait_q
            self.pending_approvals.append(req)
            cb = self.on_approval
        if cb is not None:
            cb(req)
        try:
            return wait_q.get(timeout=timeout)
        except queue.Empty:
            return "deny"
        finally:
            with self._approval_lock:
                self._approval_queues.pop(id(req), None)
                for idx, pending in enumerate(self.pending_approvals):
                    if pending is req:
                        del self.pending_approvals[idx]
                        break

    def resolve_approval(self, decision: str) -> str:
        """Resolve the oldest pending approval: allow_once | allow_session | allow_project | deny."""
        with self._approval_lock:
            if not self.pending_approvals:
                return "No pending approval."
            req = self.pending_approvals.pop(0)
            wait_q = self._approval_queues.get(id(req))
        choice = decision.strip().lower()
        if choice not in _APPROVAL_CHOICES:
            choice = "deny"
        canonical = _APPROVAL_CHOICES[choice]
        if wait_q is not None:
            with contextlib.suppress(queue.Full):
                wait_q.put_nowait(canonical)
        if canonical == "allow_session":
            self.permissions.remember_for_session(req.action, req.resource)
            return f"Allowed for session: {req.action} {req.resource}"
        if canonical == "allow_project":
            self.permissions.remember_in_project(req.action, req.resource, reason="TUI approved")
            return f"Allowed in project: {req.action} {req.resource}"
        if canonical == "allow_once":
            return f"Allowed once: {req.action} {req.resource}"
        return f"Denied: {req.action} {req.resource}"

    def record_model_usage(self, resp: Any) -> None:
        """Accumulate live token usage and active provider/model for the status bar."""
        self.tokens_used += int(getattr(resp, "total_tokens", 0) or 0)
        provider = str(getattr(resp, "provider", "") or "")
        model = str(getattr(resp, "model", "") or "")
        if provider or model:
            self.active_model = f"{provider}/{model}".strip("/")

    def budget_summary(self) -> str:
        """Render a compact live budget string for the status bar."""
        tok = f"tok {self.tokens_used}/{self.config.max_tokens_per_run}"
        return f"{tok} | {self.active_model}" if self.active_model else tok

    def request_cancel(self) -> str:
        """Signal cooperative cancellation to the active worker and deny pending approvals."""
        if self.cancel_event is None:
            return "No active run to cancel."
        self.cancel_event.set()
        while True:
            with self._approval_lock:
                has_pending = bool(self.pending_approvals)
            if not has_pending:
                break
            self.resolve_approval("deny")
        return "Cancellation requested; waiting for checkpoint save."

    def accept_diff(self) -> str:
        """Acknowledge the current working-tree diff (keeps edits in place)."""
        changed = get_changed_files(self.repo_root)
        if not changed and not self.diff_text:
            return "No uncommitted changes to accept."
        return f"Accepted diff covering {len(changed)} file(s): {', '.join(changed[:10])}"

    def reject_diff(self) -> str:
        """Discard uncommitted changes in tracked non-protected files via git restore."""
        changed = get_changed_files(self.repo_root)
        if not changed:
            self.diff_text = ""
            return "No uncommitted changes to reject."
        restored, skipped = get_git_restore_paths(self.repo_root, changed)
        self.diff_text = redact_text(get_git_diff_text(self.repo_root))
        msg = f"Reverted {len(restored)} file(s)."
        if restored:
            msg += f" ({', '.join(restored[:10])})"
        if skipped:
            msg += f" Skipped {len(skipped)} protected/untracked path(s)."
        return msg

    @staticmethod
    def parse_action_command(line: str) -> tuple[str, str, bool] | None:
        """Parse /run, /plan, /resume into (kind, argument, plan_only), or None."""
        text = line.strip()
        parts = text.split(maxsplit=1)
        if not parts or not parts[0].startswith("/"):
            return None
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in {"/run", "/plan"}:
            return ("plan" if cmd == "/plan" else "run", arg, cmd == "/plan")
        if cmd == "/resume":
            return ("resume", arg, False)
        if cmd == "/followup":
            return ("followup", arg, False)
        return None

    def handle_slash_command(self, line: str) -> str | None:
        """Handle built-in TUI slash commands; return None if line is a regular task."""
        text = line.strip()
        if not text.startswith("/"):
            return None
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd == "/help":
            return (
                "Commands: /help, /mode ask|edit|auto, /status [id], /sessions, /logs <id>, "
                "/diff, /accept, /reject, /run <task>, /plan <task>, /followup <task>, "
                "/resume <id>, /cancel, /approve once|session|project|deny, /clear"
            )
        if cmd == "/cancel":
            return self.request_cancel()
        if cmd == "/accept":
            return self.accept_diff()
        if cmd == "/reject":
            return self.reject_diff()
        if cmd == "/mode":
            if arg not in {"ask", "edit", "auto"}:
                return f"Current mode: {self.mode.value}. Usage: /mode ask|edit|auto"
            self.mode = RunMode(arg)
            return f"Mode switched to: {self.mode.value}"
        if cmd == "/status":
            if arg:
                try:
                    return self.session_info(arg)
                except Exception as exc:
                    return f"Status error: {redact_text(str(exc))}"
            return (
                f"Repo: {self.repo_root.name} | Mode: {self.mode.value} | "
                f"{self.budget_summary()} | Tools: {len(self.tool_events)} | "
                f"Pending approvals: {len(self.pending_approvals)}"
            )
        if cmd == "/sessions":
            sessions = self.list_recent_sessions()
            return "\n".join(sessions) if sessions else "(no sessions yet)"
        if cmd == "/logs":
            if not arg:
                return "Usage: /logs <session_id>"
            try:
                lines = self.trace_summary(arg)
                return "\n".join(lines) if lines else "(no trace events)"
            except Exception as exc:
                return f"Logs error: {redact_text(str(exc))}"
        if cmd == "/diff":
            return self.diff_text or "(no diff loaded)"
        if cmd == "/approve":
            mapping = {
                "once": "allow_once",
                "session": "allow_session",
                "project": "allow_project",
                "deny": "deny",
            }
            return self.resolve_approval(mapping.get(arg.lower(), "deny"))
        if cmd == "/clear":
            self.transcript.clear()
            return "Transcript cleared."
        return f"Unknown command: {cmd}. Try /help."


def is_textual_available() -> bool:
    """Return True if the optional `textual` library is installed."""
    try:
        import importlib.util

        return importlib.util.find_spec("textual") is not None
    except Exception:
        return False


def build_textual_app(
    *,
    config: ForgeConfig,
    repo_root: Path,
    verify_command: str | None = None,
    use_worktree: bool = False,
    explicit_approve_ask: bool = False,
    docker_sandbox: object | None = None,
) -> tuple[object, TUISessionController]:
    """Construct the full-screen 3-pane Textual App and its headless controller."""
    if not is_textual_available():
        raise ConfigError(
            "Optional dependency 'textual' is not installed for --fullscreen mode.",
            hint="Install it with `uv add textual`, or run `forge tui` for the built-in Rich Live TUI.",
        )

    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical
    from textual.widgets import Footer, Header, Input, RichLog, Static

    ctrl = TUISessionController(config=config, repo_root=repo_root)
    busy = threading.Lock()
    forge_dir = resolve_forge_dir(repo_root, config)

    class ForgeTextualApp(App[None]):  # type: ignore[misc]
        TITLE = f"Forge — {repo_root.name}"
        CSS = """
        #left_pane { width: 22%; border-right: solid $surface-lighten-2; padding: 0 1; }
        #center_pane { width: 50%; padding: 0 1; }
        #right_pane { width: 28%; border-left: solid $surface-lighten-2; padding: 0 1; }
        #sessions_title { text-style: bold; margin-bottom: 1; }
        #status { text-style: bold; margin-bottom: 1; }
        #tools { height: 55%; border-bottom: solid $surface-lighten-2; }
        #diff { height: 45%; }
        """
        BINDINGS = [
            ("ctrl+q", "quit", "Quit"),
            ("ctrl+l", "clear_log", "Clear"),
            ("ctrl+r", "refresh_sessions", "Sessions"),
        ]

        def compose(self) -> ComposeResult:
            yield Header()
            with Horizontal():
                with Vertical(id="left_pane"):
                    yield Static("Sessions", id="sessions_title")
                    yield RichLog(id="sessions", wrap=False, markup=True)
                with Vertical(id="center_pane"):
                    yield RichLog(id="transcript", wrap=True, highlight=True, markup=True)
                with Vertical(id="right_pane"):
                    yield Static(self._status_text(), id="status")
                    yield RichLog(id="tools", wrap=True, highlight=True, markup=True)
                    yield RichLog(id="diff", wrap=True, highlight=True, markup=False)
            yield Input(placeholder="Task or /command (/help)...", id="composer")
            yield Footer()

        def _status_text(self, state: str = "") -> str:
            base = (
                f"Mode: {ctrl.mode.value} | Repo: {escape(repo_root.name)} "
                f"| {escape(ctrl.budget_summary())} "
                f"| Approvals: {len(ctrl.pending_approvals)}"
            )
            return f"{base} | {escape(state)}" if state else base

        def _update_status(self, state: str = "") -> None:
            self.query_one("#status", Static).update(self._status_text(state))

        def _write_transcript(self, line: str) -> None:
            self.query_one("#transcript", RichLog).write(line)
            self._update_status()

        def _write_diff(self, diff: str) -> None:
            log = self.query_one("#diff", RichLog)
            log.clear()
            if diff:
                log.write(diff[:12000])

        def on_mount(self) -> None:
            self.action_refresh_sessions()
            self._write_transcript(
                "[dim]Type a task or /help. /approve resolves inline prompts.[/dim]"
            )

        def on_unmount(self) -> None:
            ctrl.request_cancel()

        def action_refresh_sessions(self) -> None:
            log = self.query_one("#sessions", RichLog)
            log.clear()
            for item in ctrl.list_recent_sessions():
                log.write(escape(item))

        def action_clear_log(self) -> None:
            ctrl.transcript.clear()
            self.query_one("#transcript", RichLog).clear()

        def on_input_submitted(self, event: Input.Submitted) -> None:
            line = event.value.strip()
            event.input.value = ""
            if not line:
                return
            action = ctrl.parse_action_command(line)
            if action is not None:
                kind, arg, plan_only = action
                if kind in {"run", "plan"} and not arg:
                    self._write_transcript(f"[yellow]Usage: {line.split()[0]} <task>[/yellow]")
                    return
                if kind == "resume" and not arg:
                    self._write_transcript("[yellow]Usage: /resume <session_id>[/yellow]")
                    return
                if kind == "followup" and not arg:
                    self._write_transcript("[yellow]Usage: /followup <follow-up task>[/yellow]")
                    return
                if kind == "followup" and not ctrl.last_session_id:
                    self._write_transcript(
                        "[yellow]No previous session in this TUI yet; use /run first.[/yellow]"
                    )
                    return
                ctrl.push_token(line)
                self._write_transcript(f"[bold cyan]{escape(line)}[/]")
                self._run_action_async(kind, arg, plan_only=plan_only)
                return
            slash_reply = ctrl.handle_slash_command(line)
            if slash_reply is not None:
                for msg_line in slash_reply.splitlines():
                    self._write_transcript(f"[dim]{escape(msg_line)}[/]")
                self._update_status()
                if line.lower().startswith("/approve"):
                    self.action_refresh_sessions()
                return
            ctrl.push_token(line)
            self._write_transcript(f"[bold cyan]Task:[/] {escape(redact_text(line))}")
            self._run_action_async("run", line, plan_only=False)

        def _run_action_async(self, kind: str, arg: str, *, plan_only: bool = False) -> None:
            from forge.agent.loop import AgentCallbacks, AgentRunner
            from forge.mcp.manager import mount_configured_mcp

            if not busy.acquire(blocking=False):
                self._write_transcript(
                    "[yellow]A run is already active. Use /approve or wait for completion.[/yellow]"
                )
                return
            app_ref = self

            def _call_ui(fn: Callable[..., Any], *args: Any) -> None:
                with contextlib.suppress(Exception):
                    app_ref.call_from_thread(fn, *args)

            def _write(line: str) -> None:
                _call_ui(app_ref._write_transcript, line)

            def _status(state: str) -> None:
                _call_ui(app_ref._update_status, state)

            active_repo = repo_root

            def _refresh_diff() -> None:
                try:
                    diff = redact_text(get_git_diff_text(active_repo))
                except Exception:
                    diff = ""
                ctrl.diff_text = diff
                _call_ui(app_ref._write_diff, diff)

            def _approval_prompt(req: ApprovalRequest) -> None:
                _write(
                    f"[bold yellow]Approval required:[/] {escape(req.action)} "
                    f"{escape(redact_text(req.resource)[:160])} "
                    f"[{escape(req.rule_source)}: {escape(redact_text(req.reason)[:100])}] "
                    "— use /approve once|session|project|deny"
                )
                _status("awaiting approval")

            ctrl.on_approval = _approval_prompt

            def _action_approval(
                action: str, resource: str, rule_source: str, reason: str
            ) -> ApprovalChoice:
                choice = ctrl.request_approval(
                    ApprovalRequest(
                        action=action, resource=resource, rule_source=rule_source, reason=reason
                    )
                )
                return _APPROVAL_CHOICES.get(choice, "deny")

            def _command_approval(message: str) -> bool:
                choice = ctrl.request_approval(
                    ApprovalRequest(
                        action="command",
                        resource=message,
                        rule_source="interactive",
                        reason="command approval",
                    )
                )
                return choice.startswith("allow")

            def _on_tool(name: str, ok: bool, ms: int, detail: str) -> None:
                ctrl.push_tool(name, ok, ms, detail)
                badge = "[green]PASS[/]" if ok else "[red]FAIL[/]"
                _write(f"{badge} {escape(name)} ({ms}ms) {escape(redact_text(detail[:100]))}")
                if name in {"apply_patch", "write_file", "git_restore"}:
                    _refresh_diff()

            def _on_token(delta: str) -> None:
                ctrl.push_token(delta)
                _write(escape(redact_text(delta[:1000])))

            def _on_state(state: Any, reason: str) -> None:
                state_name = getattr(state, "value", str(state))
                _status(f"{state_name}: {redact_text(reason[:60])}")

            def _on_verify(result: Any) -> None:
                status = getattr(getattr(result, "status", None), "value", "UNKNOWN")
                reason = redact_text(str(getattr(result, "reason", "")))
                _write(f"[bold]Verification:[/] {escape(status)} — {escape(reason[:200])}")

            def _on_model(resp: Any) -> None:
                ctrl.record_model_usage(resp)
                _status(ctrl.budget_summary())

            def _on_info(msg: str) -> None:
                _write(f"[dim]{escape(redact_text(msg[:300]))}[/]")

            def _worker() -> None:
                from forge.sandbox.worktree import WorktreeSandbox

                nonlocal active_repo
                wt: WorktreeSandbox | None = None
                runner: AgentRunner | None = None
                mcp_manager: Any = None
                ctrl.cancel_event = threading.Event()
                try:
                    if use_worktree and kind == "run" and not plan_only:
                        wt = WorktreeSandbox(repo_root)
                        active_repo = wt.create()
                        _write(f"[dim]Isolated worktree: {escape(active_repo.name)}[/dim]")
                    approvals = ApprovalManager(
                        interactive=True,
                        action_prompt_fn=_action_approval,
                        prompt_fn=_command_approval,
                    )
                    runner = AgentRunner(
                        config=config,
                        repo_root=active_repo,
                        approvals=approvals,
                        explicit_approve_ask=explicit_approve_ask,
                        docker_sandbox=docker_sandbox,
                        cancel_event=ctrl.cancel_event,
                        callbacks=AgentCallbacks(
                            on_tool=_on_tool,
                            on_token=_on_token,
                            on_state=_on_state,
                            on_verify=_on_verify,
                            on_model=_on_model,
                            on_info=_on_info,
                        ),
                    )
                    mcp_manager = mount_configured_mcp(
                        runner.registry, forge_dir=forge_dir, repo_root=active_repo
                    )
                    _status("running")
                    if kind == "resume":
                        verdict = runner.resume(arg)
                    elif kind == "followup":
                        verdict = runner.continue_session(
                            ctrl.last_session_id,
                            arg,
                            mode=ctrl.mode,
                            verify_command=verify_command,
                        )
                    else:
                        verdict = runner.run(
                            arg,
                            mode=ctrl.mode,
                            plan_only=plan_only,
                            verify_command=verify_command,
                        )
                    ctrl.last_session_id = verdict.session_id
                    ctrl.diff_text = redact_text(get_git_diff_text(active_repo))
                    _write(
                        f"[bold]Verdict:[/] {escape(verdict.status.value)} — "
                        f"{escape(redact_text(verdict.reason))} "
                        f"[dim](session {escape(verdict.session_id)})[/]"
                    )
                    if verdict.provider_unavailable:
                        _write(
                            "[yellow]Provider unavailable: this run did not reach the agent's "
                            "verification logic. Check `forge doctor` and provider quotas.[/yellow]"
                        )
                    _refresh_diff()
                    _call_ui(app_ref.action_refresh_sessions)
                except ForgeError as exc:
                    _write(f"[bold red]Run error:[/] {escape(redact_text(str(exc)))}")
                except Exception as exc:
                    _write(f"[bold red]Unexpected error:[/] {escape(redact_text(str(exc)))}")
                finally:
                    if mcp_manager is not None:
                        with contextlib.suppress(Exception):
                            mcp_manager.close()
                    if runner is not None:
                        with contextlib.suppress(Exception):
                            runner.close()
                    if wt is not None:
                        with contextlib.suppress(Exception):
                            wt.cleanup()
                    active_repo = repo_root
                    with ctrl._approval_lock:
                        ctrl.on_approval = None
                        ctrl.cancel_event = None
                    _status("ready")
                    busy.release()

            try:
                threading.Thread(target=_worker, daemon=True).start()
            except Exception as exc:
                busy.release()
                self._write_transcript(
                    f"[bold red]Failed to start worker thread:[/] {escape(redact_text(str(exc)))}"
                )

    return ForgeTextualApp(), ctrl


def launch_textual_app(
    *,
    config: ForgeConfig,
    repo_root: Path,
    verify_command: str | None = None,
    use_worktree: bool = False,
    explicit_approve_ask: bool = False,
    docker_sandbox: object | None = None,
) -> None:
    """Launch the full-screen 3-pane Textual app if installed, else raise ConfigError."""
    app, _ = build_textual_app(
        config=config,
        repo_root=repo_root,
        verify_command=verify_command,
        use_worktree=use_worktree,
        explicit_approve_ask=explicit_approve_ask,
        docker_sandbox=docker_sandbox,
    )
    app.run()  # type: ignore[attr-defined]
