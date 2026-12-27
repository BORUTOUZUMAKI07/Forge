"""Session inspection, logs, eval, cleanup, memory, and version CLI commands."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from forge.config import ForgeConfig, resolve_forge_dir
from forge.errors import ConfigError
from forge.eval.report import render_eval_markdown
from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_text
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter


def register_admin_commands(
    app: typer.Typer,
    *,
    console: Console,
    load_or_exit: Callable[..., ForgeConfig],
    eval_runner: Callable[..., Any],
) -> None:
    """Register sessions/status/logs/eval/clean/memory/version subcommands on `app`."""

    @app.command()
    def sessions(
        repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
        limit: int = typer.Option(20, "--limit", help="Maximum sessions to display."),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """List recent Forge sessions stored locally in .forge/state.db."""
        config = load_or_exit(repo_root=repo.resolve())
        forge_dir = resolve_forge_dir(repo.resolve(), config)
        db_path = forge_dir / "state.db"
        if not db_path.is_file():
            if as_json:
                typer.echo(json.dumps({"sessions": []}))
                return
            console.print(f"[dim]No Forge state found at {db_path}[/dim]")
            return

        with ForgeStore(db_path) as store:
            records = store.list_sessions(limit=max(1, min(limit, 500)))

        if as_json:
            typer.echo(json.dumps({"sessions": [r.model_dump() for r in records]}, indent=2))
            return

        table = Table(title=f"Forge Sessions (latest {len(records)})", show_header=True)
        table.add_column("Session ID", style="cyan")
        table.add_column("Status")
        table.add_column("Mode")
        table.add_column("Updated", style="dim")
        table.add_column("Task")
        for r in records:
            table.add_row(
                escape(r.id),
                escape(r.status),
                escape(r.mode),
                escape(r.updated_at[:19]),
                escape(redact_text(r.task)[:60]),
            )
        console.print(table)

    @app.command()
    def status(
        session_id: str = typer.Argument(..., help="Session ID to inspect."),
        repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """Show session state, budgets, last verdict, and changed files."""
        try:
            validate_session_id(session_id)
        except ConfigError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
            raise typer.Exit(code=5) from exc
        config = load_or_exit(repo_root=repo.resolve())
        forge_dir = resolve_forge_dir(repo.resolve(), config)
        db_path = forge_dir / "state.db"
        if not db_path.is_file():
            console.print(f"[red]No Forge state found at {escape(str(db_path))}[/red]")
            raise typer.Exit(code=5)

        with ForgeStore(db_path) as store:
            session = store.get_session(session_id)
            if session is None:
                console.print(f"[red]Session not found: {escape(session_id)}[/red]")
                raise typer.Exit(code=5)
            budget = store.get_budget(session_id)
            verdict = store.get_verdict(session_id)
            cp = store.get_latest_artifact(session_id, "checkpoint")

        touched: list[str] = []
        if cp:
            cp_data = json.loads(cp.content_json)
            touched = [str(f) for f in cp_data.get("touched_files", [])]

        if as_json:
            payload = {
                "session": session.model_dump(),
                "budget": budget.model_dump() if budget else None,
                "verdict": verdict.model_dump() if verdict else None,
                "touched_files": touched,
            }
            typer.echo(json.dumps(payload, indent=2))
            return

        lines = [
            f"Session ID: {session.id}",
            f"Repo:       {session.repo_root}",
            f"Mode:       {session.mode}",
            f"State:      {session.status}",
            f"Task:       {redact_text(session.task)}",
            f"Updated:    {session.updated_at}",
        ]
        if budget:
            lines.append(
                f"Budget:     steps={budget.steps_used}, repairs={budget.repairs_used}, "
                f"tokens={budget.total_tokens}, wall={budget.wall_time_seconds:.2f}s"
            )
        if verdict:
            lines.append(f"Verdict:    {verdict.status} — {redact_text(verdict.reason)}")
        if touched:
            lines.append("Files:      " + ", ".join(touched))
        console.print(Panel(Text("\n".join(lines)), title="Session Status", border_style="cyan"))

    @app.command()
    def logs(
        session_id: str = typer.Argument(..., help="Session ID to display redacted traces for."),
        repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
        tail: int = typer.Option(50, "--tail", help="Number of trailing trace events to show."),
    ) -> None:
        """Show redacted JSONL trace summary for a session."""
        try:
            validate_session_id(session_id)
        except ConfigError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
            raise typer.Exit(code=5) from exc
        config = load_or_exit(repo_root=repo.resolve())
        forge_dir = resolve_forge_dir(repo.resolve(), config)
        trace_path = forge_dir / "traces" / f"{session_id}.jsonl"
        events = TraceWriter.read_events(trace_path, tail=tail)
        if not events:
            console.print(
                f"[yellow]No trace events found for session {escape(session_id)}[/yellow]"
            )
            return

        table = Table(title=f"Trace: {escape(session_id)} (last {len(events)})", show_header=True)
        table.add_column("Time", style="dim")
        table.add_column("Event", style="cyan")
        table.add_column("Summary")

        for ev in events:
            ts = str(ev.get("ts", ""))[11:19]
            event_name = str(ev.get("event", ""))
            data_str = redact_text(json.dumps(ev.get("data", {}), ensure_ascii=False))
            table.add_row(escape(ts), escape(event_name), escape(data_str[:140]))
        console.print(table)

    @app.command(name="eval")
    def eval_cmd(
        suite: Path = typer.Option(
            Path("tasks"), "--suite", help="Path to YAML task suite directory or file."
        ),
        limit: int | None = typer.Option(None, "--limit", help="Maximum number of tasks to run."),
        provider_error_retries: int | None = typer.Option(
            None,
            "--provider-error-retries",
            min=0,
            max=5,
            help="Retries for provider-unavailable eval tasks only (default: EVAL_PROVIDER_ERROR_RETRIES=1).",
        ),
        offline: bool = typer.Option(
            False,
            "--offline",
            help="Run deterministic scripted replay mode (no API keys/network; NOT a live LLM benchmark).",
        ),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """Run golden eval tasks and print measured summary report."""
        config = load_or_exit()
        gw_factory = None
        eval_mode = "live"
        if offline:
            from forge.eval.offline import build_offline_gateway

            gw_factory = build_offline_gateway
            eval_mode = "offline_scripted"
        try:
            report = eval_runner(
                suite.resolve(),
                base_config=config,
                limit=limit,
                gateway_factory=gw_factory,
                provider_error_retries=0 if offline else provider_error_retries,
                mode=eval_mode,
            )
        except FileNotFoundError as exc:
            console.print(f"[bold red]{exc}[/bold red]")
            raise typer.Exit(code=5) from exc
        if as_json:
            typer.echo(report.model_dump_json(indent=2))
        else:
            console.print(render_eval_markdown(report))
        if report.failed > 0:
            raise typer.Exit(code=2)

    @app.command()
    def clean(
        repo: Path = typer.Option(
            Path("."), "--repo", help="Repository whose .forge directory will be removed."
        ),
        keep_sessions: int | None = typer.Option(
            None,
            "--keep-sessions",
            help="Prune oldest terminal sessions and keep only the latest N (instead of removing all).",
        ),
        yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive confirmation."),
    ) -> None:
        """Remove local .forge artifacts for a repository (or prune old sessions)."""
        config = load_or_exit(repo_root=repo.resolve())
        forge_dir = resolve_forge_dir(repo.resolve(), config)
        if not forge_dir.exists():
            console.print(f"[dim]Nothing to clean at {forge_dir}[/dim]")
            return

        if keep_sessions is not None:
            db_path = forge_dir / "state.db"
            if not db_path.is_file():
                console.print(f"[dim]No database found at {db_path}[/dim]")
                return
            with ForgeStore(db_path) as store:
                removed = store.prune_old_sessions(keep_latest=max(0, keep_sessions))
            for sid in removed:
                for suffix in (".jsonl", ".jsonl.1"):
                    (forge_dir / "traces" / f"{sid}{suffix}").unlink(missing_ok=True)
            console.print(
                f"[green]Pruned {len(removed)} old terminal session(s); kept latest {max(0, keep_sessions)}.[/green]"
            )
            return

        if not yes:
            confirmed = typer.confirm(f"Remove all Forge local state at {forge_dir}?")
            if not confirmed:
                console.print("[yellow]Aborted.[/yellow]")
                return
        shutil.rmtree(forge_dir)
        console.print(f"[green]Removed {forge_dir}[/green]")

    @app.command()
    def memory(
        repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
        show: bool = typer.Option(True, "--show/--no-show", help="Print project memory file."),
        add: str | None = typer.Option(
            None, "--add", help="Append a concise note to `.forge/memory.md`."
        ),
    ) -> None:
        """View or append durable project memory loaded by ContextAssembler."""
        repo_root = repo.resolve()
        config = load_or_exit(repo_root=repo_root)
        mem_path = resolve_forge_dir(repo_root, config) / "memory.md"
        if add is not None:
            existing = mem_path.read_text(encoding="utf-8") if mem_path.is_file() else ""
            note = f"- {redact_text(add.strip())}\n"
            atomic_write_text(mem_path, existing + note)
            console.print(f"[green]Added note to {mem_path}[/green]")
            return
        if show:
            if not mem_path.is_file():
                console.print(f"[dim]No project memory yet at {mem_path}[/dim]")
                return
            console.print(
                Panel(
                    redact_text(mem_path.read_text(encoding="utf-8")[:8000]),
                    title=f"Project Memory ({mem_path.name})",
                    border_style="cyan",
                )
            )

    @app.command()
    def version() -> None:
        """Show installed Forge version and local upgrade instructions."""
        from forge import __version__

        console.print(f"forge {__version__}")
        console.print(
            "[dim]Upgrade locally with: uv tool upgrade forge  (or)  pipx upgrade forge[/dim]"
        )
