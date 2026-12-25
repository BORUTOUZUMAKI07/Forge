"""Interactive Forge terminal UI (Claude Code / OpenCode style slash-command shell)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from forge.agent.loop import AgentRunner, format_diff_stat
from forge.config import ForgeConfig, resolve_forge_dir
from forge.errors import ForgeError
from forge.gateway.router import build_gateway
from forge.mcp.manager import mount_configured_mcp
from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_text
from forge.sandbox.worktree import WorktreeSandbox
from forge.store.db import ForgeStore
from forge.store.traces import TraceWriter
from forge.tools.git_tools import get_git_diff_text, get_git_health_warning
from forge.types import FinalVerdict, RunMode, VerdictStatus
from forge.ui.dashboard import LiveDashboard

_HELP_TEXT = """[bold cyan]Slash commands:[/bold cyan]
  [bold]/plan <task>[/bold]        Generate a plan without making edits
  [bold]/run <task>[/bold]         Run task in current mode (same as plain text)
  [bold]/mode ask|edit|auto[/bold] Switch execution mode
  [bold]/worktree on|off[/bold]    Toggle isolated git worktree sandbox
  [bold]/diff[/bold]               Show syntax-highlighted git diff
  [bold]/sessions[/bold]           List recent local sessions
  [bold]/status <id>[/bold]        Show session status and verdict
  [bold]/logs <id>[/bold]          Show redacted trace summary
  [bold]/resume <id>[/bold]        Resume a checkpointed session
  [bold]/doctor[/bold]             Show toolchain & provider readiness
  [bold]/clear[/bold]              Clear terminal screen
  [bold]/exit[/bold]               Quit interactive shell"""


def _render_banner(
    console: Console, config: ForgeConfig, repo_root: Path, mode: RunMode, worktree: bool
) -> None:
    providers = build_gateway(config).configured_providers()
    prov_str = ", ".join(providers) if providers else "none configured"
    git_warn = get_git_health_warning(repo_root) if (repo_root / ".git").exists() else "no .git"
    git_str = (
        "[green]clean/ready[/green]"
        if git_warn is None
        else f"[yellow]{escape(redact_text(git_warn[:60]))}[/yellow]"
    )
    wt_str = "[green]ON[/green]" if worktree else "[dim]OFF[/dim]"
    body = (
        f"[bold bright_cyan]FORGE[/bold bright_cyan] [dim]v0.1.0 — local-first verifiable coding agent[/dim]\n"
        f"Repo:      [bold]{escape(str(repo_root))}[/bold] ({git_str})\n"
        f"Providers: [cyan]{escape(prov_str)}[/cyan] | Mode: [bold]{mode.value}[/bold] | Worktree: {wt_str}\n"
        f"[dim]Type a coding task or /help for commands.[/dim]"
    )
    console.print(Panel(body, border_style="bright_cyan", padding=(0, 1)))


def _print_verdict(console: Console, verdict: FinalVerdict) -> None:
    color = {
        VerdictStatus.VERIFIED_PASS: "green",
        VerdictStatus.FAILED: "red",
        VerdictStatus.UNVERIFIED: "yellow",
        VerdictStatus.BUDGET_HIT: "yellow",
        VerdictStatus.CANCELLED: "yellow",
    }.get(verdict.status, "white")
    cost = f"${verdict.cost_usd:.6f}" if verdict.cost_usd is not None else "not measured"
    lines = [
        f"Session:   {escape(verdict.session_id)}",
        f"Verdict:   [{color}]{verdict.status.value}[/{color}]",
        f"Reason:    {escape(redact_text(verdict.reason))}",
        f"Changes:   {escape(format_diff_stat(verdict.diff_summary))}",
        f"Stats:     steps={verdict.steps_used} repairs={verdict.repairs_used} tok={verdict.total_tokens} time={verdict.wall_time_seconds:.2f}s cost={cost}",
    ]
    if verdict.status != VerdictStatus.VERIFIED_PASS:
        lines.append(
            f"Next:      /logs {escape(verdict.session_id)}  |  /resume {escape(verdict.session_id)}"
        )
    console.print(Panel("\n".join(lines), title="Final Verdict", border_style=color))


def _execute_task(
    *,
    console: Console,
    config: ForgeConfig,
    repo_root: Path,
    task: str,
    mode: RunMode,
    plan_only: bool,
    verify_command: str | None,
    use_worktree: bool,
    explicit_approve_ask: bool,
    docker_sandbox: object | None = None,
) -> None:
    if use_worktree and not plan_only:
        wt = WorktreeSandbox(repo_root)
        try:
            isolated = wt.create()
        except ForgeError as exc:
            console.print(f"[bold red]Worktree error:[/bold red] {escape(redact_text(str(exc)))}")
            return
        try:
            _run_with_dashboard(
                console=console,
                config=config,
                repo_root=isolated,
                mcp_forge_dir=resolve_forge_dir(repo_root, config),
                task=task,
                mode=mode,
                plan_only=False,
                verify_command=verify_command,
                explicit_approve_ask=explicit_approve_ask,
                docker_sandbox=docker_sandbox,
            )
            diff_txt = wt.diff()
            if diff_txt.strip():
                console.print(
                    Panel(
                        Syntax(redact_text(diff_txt[:12000]), "diff", theme="monokai"),
                        title="Isolated Worktree Diff (main tree untouched)",
                        border_style="cyan",
                    )
                )
        finally:
            wt.cleanup()
        return

    _run_with_dashboard(
        console=console,
        config=config,
        repo_root=repo_root,
        task=task,
        mode=mode,
        plan_only=plan_only,
        verify_command=verify_command,
        explicit_approve_ask=explicit_approve_ask,
        docker_sandbox=docker_sandbox,
    )


def _run_with_dashboard(
    *,
    console: Console,
    config: ForgeConfig,
    repo_root: Path,
    mcp_forge_dir: Path | None = None,
    task: str,
    mode: RunMode,
    plan_only: bool,
    verify_command: str | None,
    explicit_approve_ask: bool,
    docker_sandbox: object | None = None,
) -> None:
    dash = LiveDashboard(
        console=console,
        repo_root=repo_root,
        task=task,
        mode=RunMode.ASK if plan_only else mode,
        max_tokens=config.max_tokens_per_run,
    )
    runner = AgentRunner(
        config=config,
        repo_root=repo_root,
        callbacks=dash.callbacks(),
        explicit_approve_ask=explicit_approve_ask,
        docker_sandbox=docker_sandbox,
    )
    mcp_manager = None
    try:
        mcp_manager = mount_configured_mcp(
            runner.registry,
            forge_dir=mcp_forge_dir or resolve_forge_dir(repo_root, config),
            repo_root=repo_root,
        )
        with dash:
            verdict = runner.run(
                task,
                mode=mode,
                plan_only=plan_only,
                verify_command=verify_command,
            )
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        return
    finally:
        if mcp_manager is not None:
            mcp_manager.close()
        runner.close()
    _print_verdict(console, verdict)


def _show_sessions(console: Console, config: ForgeConfig, repo_root: Path) -> None:
    db_path = resolve_forge_dir(repo_root, config) / "state.db"
    if not db_path.is_file():
        console.print("[dim]No sessions yet.[/dim]")
        return
    with ForgeStore(db_path) as store:
        rows = store.list_sessions(limit=15)
    table = Table(title="Recent Sessions", show_header=True)
    table.add_column("Session ID", style="cyan")
    table.add_column("Status")
    table.add_column("Mode")
    table.add_column("Updated", style="dim")
    table.add_column("Task")
    for r in rows:
        table.add_row(
            escape(r.id),
            escape(r.status),
            escape(r.mode),
            escape(r.updated_at[:19]),
            escape(redact_text(r.task)[:50]),
        )
    console.print(table)


def _show_doctor_mini(console: Console, config: ForgeConfig) -> None:
    gw = build_gateway(config)
    provs = gw.configured_providers()
    console.print(
        f"Python {sys.version_info.major}.{sys.version_info.minor} | "
        f"git={'OK' if shutil.which('git') else 'MISSING'} | "
        f"rg={'OK' if shutil.which('rg') else 'fallback'} | "
        f"providers={', '.join(provs) or 'none'}"
    )


def run_tui(
    *,
    config: ForgeConfig,
    repo_root: Path,
    verify_command: str | None = None,
    use_worktree: bool = False,
    explicit_approve_ask: bool = False,
    docker_sandbox: object | None = None,
    console: Console | None = None,
) -> None:
    """Launch the interactive Forge REPL terminal UI."""
    out = console or Console()
    resolved_repo = repo_root.resolve()
    mode = config.forge_mode
    worktree = use_worktree

    _render_banner(out, config, resolved_repo, mode, worktree)
    while True:
        try:
            raw = out.input(
                f"[bold bright_cyan]forge[/bold bright_cyan] [dim][{mode.value}][/dim] > "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            out.print("\n[dim]Goodbye.[/dim]")
            break
        if not raw:
            continue

        if raw in {"/exit", "/quit", "exit", "quit"}:
            out.print("[dim]Goodbye.[/dim]")
            break
        if raw == "/help":
            out.print(_HELP_TEXT)
            continue
        if raw == "/clear":
            out.clear()
            _render_banner(out, config, resolved_repo, mode, worktree)
            continue
        if raw == "/doctor":
            _show_doctor_mini(out, config)
            continue
        if raw == "/sessions":
            _show_sessions(out, config, resolved_repo)
            continue
        if raw == "/diff":
            diff_txt = redact_text(get_git_diff_text(resolved_repo))
            if not diff_txt.strip():
                out.print("[dim]No uncommitted changes.[/dim]")
            else:
                out.print(Syntax(diff_txt[:15000], "diff", theme="monokai"))
            continue
        if raw.startswith("/mode "):
            target = raw[6:].strip().lower()
            try:
                mode = RunMode(target)
                out.print(f"[green]Switched mode to {mode.value}[/green]")
            except ValueError:
                out.print("[red]Usage: /mode ask|edit|auto[/red]")
            continue
        if raw.startswith("/worktree "):
            arg = raw[10:].strip().lower()
            if arg in {"on", "true", "1"}:
                worktree = True
                out.print("[green]Worktree isolation enabled.[/green]")
            elif arg in {"off", "false", "0"}:
                worktree = False
                out.print("[yellow]Worktree isolation disabled.[/yellow]")
            else:
                out.print("[red]Usage: /worktree on|off[/red]")
            continue
        if raw.startswith("/logs "):
            sid = raw[6:].strip()
            try:
                validate_session_id(sid)
            except ForgeError as exc:
                out.print(f"[red]{escape(redact_text(str(exc)))}[/red]")
                continue
            trace_path = resolve_forge_dir(resolved_repo, config) / "traces" / f"{sid}.jsonl"
            events = TraceWriter.read_events(trace_path, tail=20)
            for ev in events:
                out.print(
                    f"[dim]{escape(str(ev.get('ts', ''))[11:19])}[/dim] "
                    f"[cyan]{escape(str(ev.get('event')))}[/cyan] "
                    f"{escape(redact_text(str(ev.get('data'))[:120]))}"
                )
            continue
        if raw.startswith("/status "):
            sid = raw[8:].strip()
            try:
                validate_session_id(sid)
            except ForgeError as exc:
                out.print(f"[red]{escape(redact_text(str(exc)))}[/red]")
                continue
            db_path = resolve_forge_dir(resolved_repo, config) / "state.db"
            if not db_path.is_file():
                out.print("[red]No state.db found.[/red]")
                continue
            with ForgeStore(db_path) as store:
                sess = store.get_session(sid)
                verd = store.get_verdict(sid)
            if sess is None:
                out.print(f"[red]Session not found: {escape(sid)}[/red]")
            else:
                out.print(
                    escape(f"{sess.id} | {sess.status} | {sess.mode} | {redact_text(sess.task)}")
                )
                if verd:
                    out.print(escape(f"  verdict={verd.status}: {redact_text(verd.reason)}"))
            continue
        if raw.startswith("/resume "):
            sid = raw[8:].strip()
            try:
                validate_session_id(sid)
            except ForgeError as exc:
                out.print(f"[red]{escape(redact_text(str(exc)))}[/red]")
                continue
            dash = LiveDashboard(
                console=out,
                repo_root=resolved_repo,
                task=f"resume {sid}",
                mode=mode,
                max_tokens=config.max_tokens_per_run,
            )
            runner = AgentRunner(
                config=config,
                repo_root=resolved_repo,
                callbacks=dash.callbacks(),
                explicit_approve_ask=explicit_approve_ask,
                docker_sandbox=docker_sandbox,
            )
            mcp_manager = None
            try:
                mcp_manager = mount_configured_mcp(
                    runner.registry,
                    forge_dir=resolve_forge_dir(resolved_repo, config),
                    repo_root=resolved_repo,
                )
                with dash:
                    verdict = runner.resume(sid)
            except ForgeError as exc:
                out.print(f"[red]{escape(redact_text(str(exc)))}[/red]")
                continue
            finally:
                if mcp_manager is not None:
                    mcp_manager.close()
                runner.close()
            _print_verdict(out, verdict)
            continue
        if raw.startswith("/plan "):
            _execute_task(
                console=out,
                config=config,
                repo_root=resolved_repo,
                task=raw[6:].strip(),
                mode=RunMode.ASK,
                plan_only=True,
                verify_command=verify_command,
                use_worktree=False,
                explicit_approve_ask=explicit_approve_ask,
            )
            continue
        if raw.startswith("/run "):
            _execute_task(
                console=out,
                config=config,
                repo_root=resolved_repo,
                task=raw[5:].strip(),
                mode=mode,
                plan_only=False,
                verify_command=verify_command,
                use_worktree=worktree,
                explicit_approve_ask=explicit_approve_ask,
                docker_sandbox=docker_sandbox,
            )
            continue
        if raw.startswith("/"):
            out.print(f"[yellow]Unknown command: {escape(raw)}. Type /help.[/yellow]")
            continue

        _execute_task(
            console=out,
            config=config,
            repo_root=resolved_repo,
            task=raw,
            mode=mode,
            plan_only=False,
            verify_command=verify_command,
            use_worktree=worktree,
            explicit_approve_ask=explicit_approve_ask,
            docker_sandbox=docker_sandbox,
        )
