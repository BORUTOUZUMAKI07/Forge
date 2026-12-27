"""Workbench, review, export, walkthrough, and parallel worktree CLI commands."""

from __future__ import annotations

import json
import subprocess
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
from forge.context.symbols import extract_python_symbols
from forge.errors import ConfigError, ForgeError
from forge.safety.path_policy import is_sensitive_read_path, validate_session_id
from forge.safety.redact import redact_obj, redact_text
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter
from forge.tools.shell import build_sanitized_env
from forge.types import Message


def register_workbench_commands(
    app: typer.Typer,
    *,
    console: Console,
    load_or_exit: Callable[..., ForgeConfig],
    gateway_factory: Callable[[ForgeConfig], Any],
) -> None:
    """Register export/review/web/desktop/walkthrough/parallel subcommands on `app`."""

    @app.command(name="export")
    def export_cmd(
        session_id: str = typer.Argument(
            ..., help="Session ID to export as a redacted repro bundle."
        ),
        repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
        output: Path | None = typer.Option(
            None, "--output", "-o", help="Write JSON bundle to file instead of stdout."
        ),
    ) -> None:
        """Export a redacted reproducibility bundle (config, verdict, diff summary, traces)."""
        try:
            validate_session_id(session_id)
        except ConfigError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
            raise typer.Exit(code=5) from exc

        repo_root = repo.resolve()
        config = load_or_exit(repo_root=repo_root)
        forge_dir = resolve_forge_dir(repo_root, config)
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

        trace_path = forge_dir / "traces" / f"{session_id}.jsonl"
        raw_events = TraceWriter.read_events(trace_path, tail=500)
        redacted_events = redact_obj(raw_events)

        bundle: dict[str, Any] = {
            "schema_version": "1.0",
            "session": {
                **session.model_dump(),
                "task": redact_text(session.task),
            },
            "config_summary": config.safe_summary(),
            "budget": budget.model_dump() if budget else None,
            "verdict": (
                {
                    **verdict.model_dump(),
                    "reason": redact_text(verdict.reason),
                    "diff_summary": redact_text(verdict.diff_summary),
                }
                if verdict
                else None
            ),
            "trace_events": redacted_events,
        }
        payload = json.dumps(bundle, indent=2, ensure_ascii=False)
        if output is not None:
            atomic_write_text(output, payload)
            console.print(f"[green]Exported redacted bundle to {escape(str(output))}[/green]")
        else:
            typer.echo(payload)

    @app.command()
    def review(
        repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
        base: str | None = typer.Option(
            None,
            "--base",
            help="Optional base git ref (e.g. origin/main) to review committed `base...HEAD` diff.",
        ),
        model: str | None = typer.Option(None, "--model", help="Override DEFAULT_MODEL."),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """Run an independent, read-only code review over working-tree, staged, or `base...HEAD` diff."""
        repo_root = repo.resolve()
        if not repo_root.is_dir():
            console.print(
                f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}"
            )
            raise typer.Exit(code=5)

        config = load_or_exit(
            overrides={"forge_mode": "ask", "default_model": model}, repo_root=repo_root
        )
        env = build_sanitized_env()
        safe_dir = str(repo_root).replace("\\", "/")

        def _git(*args: str) -> str:
            try:
                proc = subprocess.run(
                    ["git", "-c", f"safe.directory={safe_dir}", *args],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    env=env,
                    check=False,
                )
                return proc.stdout if proc.returncode == 0 else ""
            except (subprocess.TimeoutExpired, OSError):
                return ""

        if base is not None and base.strip():
            base_ref = base.strip()
            if base_ref.startswith("-") or " " in base_ref:
                console.print(f"[bold red]Invalid --base ref:[/bold red] {escape(base_ref)}")
                raise typer.Exit(code=5)
            raw_names = _git("diff", "--name-only", f"{base_ref}...HEAD")
            changed_names = [
                ln.strip().replace("\\", "/")
                for ln in raw_names.splitlines()
                if ln.strip()
                and not ln.strip().replace("\\", "/").startswith(".forge/")
                and not is_sensitive_read_path(ln.strip().replace("\\", "/"))
            ]
            status_out = "\n".join(changed_names)
            diff_out = (
                _git("diff", f"{base_ref}...HEAD", "--", *changed_names).strip()
                if changed_names
                else ""
            )
        else:
            status_out = _git("status", "--short").rstrip("\r\n")
            changed_names = []
            for line in status_out.splitlines():
                if len(line) <= 3:
                    continue
                raw_entry = line[3:].strip()
                if " -> " in raw_entry:
                    raw_entry = raw_entry.rsplit(" -> ", 1)[1].strip()
                from forge.tools.git_tools import _unquote_git_path

                norm_entry = _unquote_git_path(raw_entry).replace("\\", "/")
                if norm_entry.startswith(".forge/") or is_sensitive_read_path(norm_entry):
                    continue
                changed_names.append(norm_entry)
            diff_out = ""
            if changed_names:
                diff_out = _git("diff", "--", *changed_names).strip()
                if not diff_out:
                    diff_out = _git("diff", "--staged", "--", *changed_names).strip()
        if not diff_out:
            msg = (
                f"No committed changes between {base}...HEAD to review."
                if base
                else "No working-tree or staged git changes to review."
            )
            if as_json:
                typer.echo(json.dumps({"status": "clean", "findings": [], "summary": msg}))
            else:
                console.print(f"[green]{msg}[/green]")
            return

        symbol_notes: list[str] = []
        for rel in changed_names[:10]:
            candidate = repo_root / rel
            if rel.endswith(".py") and candidate.is_file():
                try:
                    file_syms = extract_python_symbols(
                        candidate.read_text(encoding="utf-8", errors="replace"),
                        rel_path=rel,
                    )
                except OSError:
                    continue
                if file_syms.symbols:
                    preview = ", ".join(
                        f"{s.kind} {s.name}:{s.line}" for s in file_syms.symbols[:12]
                    )
                    symbol_notes.append(f"- {rel}: {preview}")

        prompt = (
            "You are an independent, read-only senior code reviewer. "
            "Review ONLY the diff below for correctness bugs, security issues, edge cases, and missing tests. "
            "Be concise and honest. Do not invent issues.\n\n"
            f"Changed files:\n{redact_text(status_out[:2000])}\n\n"
            + ("Python symbols:\n" + "\n".join(symbol_notes) + "\n\n" if symbol_notes else "")
            + f"Git diff:\n{redact_text(diff_out[:24000])}"
        )

        gateway = gateway_factory(config)
        try:
            resp = gateway.complete(
                [
                    Message(
                        role="system", content="You perform concise, evidence-based code reviews."
                    ),
                    Message(role="user", content=prompt),
                ],
                model=model,
            )
        except ForgeError as exc:
            console.print(f"[bold red]Review failed:[/bold red] {escape(redact_text(str(exc)))}")
            raise typer.Exit(code=5) from exc
        finally:
            gateway.close()

        text = redact_text(resp.text.strip())
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "status": "reviewed",
                        "changed_files": changed_names,
                        "provider": resp.provider,
                        "model": resp.model,
                        "tokens": resp.total_tokens,
                        "review": text,
                    },
                    indent=2,
                )
            )
            return

        console.print(
            Panel(
                Text(text or "(empty review)"),
                title=escape(f"Forge Review ({resp.provider}/{resp.model})"),
                border_style="cyan",
            )
        )

    @app.command()
    def web(
        repo: Path = typer.Option(Path("."), "--repo", help="Target local repository path."),
        port: int = typer.Option(0, "--port", help="Loopback port on 127.0.0.1 (0 = auto)."),
        no_open: bool = typer.Option(False, "--no-open", help="Do not auto-open browser window."),
    ) -> None:
        """Launch the secure, local-only Forge Web IDE Workbench on 127.0.0.1."""
        from forge.web.server import start_web_server

        repo_root = repo.resolve()
        if not repo_root.is_dir():
            console.print(
                f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}"
            )
            raise typer.Exit(code=5)
        start_web_server(repo_root, port=port, open_browser=not no_open)

    @app.command()
    def desktop(
        repo: Path = typer.Option(Path("."), "--repo", help="Target local repository path."),
        port: int = typer.Option(0, "--port", help="Loopback port on 127.0.0.1 (0 = auto)."),
    ) -> None:
        """Launch Forge IDE in a native desktop window (optional pywebview) or default browser."""
        from forge.web.desktop import launch_desktop_app

        repo_root = repo.resolve()
        if not repo_root.is_dir():
            console.print(
                f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}"
            )
            raise typer.Exit(code=5)
        backend = launch_desktop_app(repo_root, port=port)
        console.print(f"[dim]Closed Forge Desktop ({backend}).[/dim]")

    @app.command()
    def walkthrough(
        session_id: str = typer.Argument(
            ..., help="Session ID whose Walkthrough report to display."
        ),
        repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
    ) -> None:
        """Display the auto-generated Markdown Walkthrough artifact for a session."""
        from forge.agent.walkthrough import load_walkthrough

        try:
            validate_session_id(session_id)
        except ConfigError as exc:
            console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
            raise typer.Exit(code=5) from exc
        repo_root = repo.resolve()
        config = load_or_exit(repo_root=repo_root)
        md = load_walkthrough(resolve_forge_dir(repo_root, config), session_id)
        if md is None:
            console.print(
                f"[yellow]No walkthrough artifact found for {escape(session_id)}[/yellow]"
            )
            raise typer.Exit(code=5)
        console.print(
            Panel(
                Text(redact_text(md)),
                title=f"Walkthrough: {escape(session_id)}",
                border_style="cyan",
            )
        )

    @app.command()
    def parallel(
        tasks: list[str] = typer.Argument(
            ..., help="Two or more tasks to run in isolated worktrees."
        ),
        repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
        max_workers: int = typer.Option(
            3, "--max-workers", min=1, max=5, help="Concurrent worktrees."
        ),
        verify: str | None = typer.Option(None, "--verify", help="Shared explicit verify command."),
        apply_on_pass: bool = typer.Option(
            False, "--apply-on-pass", help="Apply VERIFIED_PASS diffs back to the main repo."
        ),
        as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
    ) -> None:
        """Run multiple tasks concurrently in isolated temporary git worktrees."""
        from forge.agent.parallel import ParallelTaskSpec, run_parallel_tasks

        repo_root = repo.resolve()
        config = load_or_exit(repo_root=repo_root)
        specs = [
            ParallelTaskSpec(
                id=f"task_{i}",
                task=t,
                verify_command=verify or "",
                apply_on_pass=apply_on_pass,
            )
            for i, t in enumerate(tasks, 1)
        ]
        results = run_parallel_tasks(repo_root, specs, config=config, max_workers=max_workers)
        if as_json:
            typer.echo(json.dumps({"results": [r.model_dump() for r in results]}, indent=2))
            return
        table = Table(title=f"Parallel Worktree Runs ({len(results)})", show_header=True)
        table.add_column("ID", style="cyan")
        table.add_column("Status")
        table.add_column("Time")
        table.add_column("Tokens")
        table.add_column("Task / Reason")
        for r in results:
            table.add_row(
                escape(r.id),
                escape(r.status),
                f"{r.wall_time_seconds:.2f}s",
                str(r.total_tokens),
                escape(redact_text((r.task + (" — " + r.reason if r.reason else ""))[:120])),
            )
        console.print(table)
