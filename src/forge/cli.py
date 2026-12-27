"""Forge Typer CLI with Rich streaming console output."""

from __future__ import annotations

import contextlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from forge.agent.loop import AgentCallbacks, AgentRunner, format_diff_stat
from forge.cli_admin import register_admin_commands
from forge.cli_mcp import mcp_app
from forge.cli_workbench import register_workbench_commands
from forge.config import ForgeConfig, load_config, resolve_forge_dir
from forge.errors import ConfigError, ForgeError, PolicyError
from forge.eval.runner import run_eval_suite
from forge.events import (
    StateTransitionEvent,
    ToolResultEvent,
    VerdictEvent,
    VerifierEvent,
)
from forge.gateway.router import build_gateway
from forge.logging import configure_logging
from forge.mcp.adapter import mount_mcp_capabilities
from forge.mcp.client import MCPStdioClient
from forge.mcp.manager import MCPManager, mount_configured_mcp
from forge.safety.approvals import ApprovalManager
from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_text
from forge.sandbox.container import DockerSandbox
from forge.sandbox.os_sandbox import OSSandbox
from forge.sandbox.win_sandbox import WindowsRestrictedSandbox
from forge.sandbox.worktree import WorktreeSandbox
from forge.tools.git_tools import get_git_health_warning
from forge.types import (
    VERDICT_EXIT_CODES,
    AgentState,
    FinalVerdict,
    ModelResponse,
    RunMode,
    VerdictStatus,
    VerificationResult,
)
from forge.ui.app import launch_textual_app
from forge.ui.dashboard import LiveDashboard
from forge.ui.tui import run_tui

app = typer.Typer(
    name="forge",
    help="Local-first, verifiable terminal coding agent.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(mcp_app, name="mcp")
console = Console()


def _make_callbacks() -> AgentCallbacks:
    def on_state(state: AgentState, reason: str) -> None:
        style = {
            AgentState.DONE: "bold green",
            AgentState.FAILED: "bold red",
            AgentState.BUDGET_HIT: "bold yellow",
            AgentState.CANCELLED: "yellow",
            AgentState.REPAIR: "magenta",
            AgentState.VERIFY: "cyan",
        }.get(state, "blue")
        suffix = f" — {escape(redact_text(reason))}" if reason else ""
        console.print(f"[{style}]STATE {state.value}[/{style}]{suffix}")

    def on_plan(steps: list[str], summary: str) -> None:
        body = (f"{redact_text(summary)}\n\n" if summary else "") + "\n".join(
            f"{i}. {redact_text(s)}" for i, s in enumerate(steps, 1)
        )
        console.print(Panel(Text(body or "(no plan steps)"), title="Plan", border_style="cyan"))

    def on_tool(name: str, ok: bool, duration_ms: int, detail: str) -> None:
        status = "[green]PASS[/green]" if ok else "[red]FAIL[/red]"
        extra = f" — {escape(redact_text(detail[:160]))}" if detail else ""
        console.print(f"  TOOL [bold]{escape(name)}[/bold] {status} ({duration_ms}ms){extra}")

    def on_model(resp: ModelResponse) -> None:
        cost_txt = f"${resp.cost_usd:.5f}" if resp.cost_usd is not None else "n/a"
        est_tag = " (est)" if resp.tokens_estimated else ""
        console.print(
            f"  MODEL {escape(resp.provider)}/{escape(resp.model)} — {resp.total_tokens} tok{est_tag}, "
            f"{resp.latency_ms}ms, cost={cost_txt}"
        )

    def on_verify(res: VerificationResult) -> None:
        color = "green" if res.status == VerdictStatus.VERIFIED_PASS else "red"
        console.print(
            f"  VERIFY [{color}]{res.status.value}[/{color}]: {escape(redact_text(res.reason))}"
        )
        for chk in res.checks:
            tag = "[green]PASS[/green]" if chk.passed else "[red]FAIL[/red]"
            console.print(
                f"    {tag} `{escape(chk.command)}` (exit={chk.exit_code}, {chk.duration_ms}ms)"
            )

    def on_info(msg: str) -> None:
        console.print(f"[dim]{escape(redact_text(msg))}[/dim]")

    return AgentCallbacks(
        on_state=on_state,
        on_plan=on_plan,
        on_tool=on_tool,
        on_model=on_model,
        on_verify=on_verify,
        on_info=on_info,
    )


def _render_verdict(verdict: FinalVerdict) -> None:
    color = {
        VerdictStatus.VERIFIED_PASS: "green",
        VerdictStatus.FAILED: "red",
        VerdictStatus.UNVERIFIED: "yellow",
        VerdictStatus.BUDGET_HIT: "yellow",
        VerdictStatus.CANCELLED: "yellow",
    }.get(verdict.status, "white")
    cost_str = f"${verdict.cost_usd:.6f}" if verdict.cost_usd is not None else "not measured"
    diff_stat = format_diff_stat(verdict.diff_summary)
    lines = [
        f"Session:   {escape(verdict.session_id)}",
        f"Verdict:   [{color}]{verdict.status.value}[/{color}]",
        f"Reason:    {escape(redact_text(verdict.reason))}",
        f"Changes:   {escape(diff_stat)}",
        f"Steps:     {verdict.steps_used} | Repairs: {verdict.repairs_used} | Tokens: {verdict.total_tokens}",
        f"Wall time: {verdict.wall_time_seconds:.2f}s | Cost: {cost_str}",
    ]
    if verdict.changed_files:
        lines.append("Files:     " + escape(", ".join(verdict.changed_files[:15])))
    if verdict.status != VerdictStatus.VERIFIED_PASS:
        lines.append(
            f"Next:      forge logs {escape(verdict.session_id)}  |  forge resume {escape(verdict.session_id)}"
        )
    console.print(Panel("\n".join(lines), title="Final Verdict", border_style=color))


def _warn_workspace_hygiene(repo_root: Path) -> None:
    """Warn (without reading .env values) about non-git workspace or unignored .env files."""
    if not (repo_root / ".git").exists():
        console.print(
            "[yellow]Warning:[/yellow] Target directory is not a git repo; diff/rollback guarantees are limited."
        )
    if (repo_root / ".env").is_file():
        gitignore = repo_root / ".gitignore"
        ignored = False
        if gitignore.is_file():
            try:
                lines = {ln.strip() for ln in gitignore.read_text(encoding="utf-8").splitlines()}
                ignored = any(p in lines for p in (".env", "/.env", ".env*"))
            except OSError:
                ignored = False
        if not ignored:
            console.print(
                "[yellow]Warning:[/yellow] `.env` exists but is not ignored by `.gitignore`."
            )


def _resolve_command_sandbox(
    sandbox: str, repo_root: Path, *, allow_network: bool = False
) -> DockerSandbox | OSSandbox | WindowsRestrictedSandbox | None:
    choice = sandbox.strip().lower()
    if choice in {"host", "worktree", ""}:
        return None
    if choice == "docker":
        ds = DockerSandbox(repo_root, network_enabled=allow_network)
        if not ds.is_available():
            raise ConfigError(
                "Docker sandbox requested but Docker CLI is not available on PATH.",
                hint="Use `--sandbox host`, `--sandbox worktree`, or install Docker.",
            )
        return ds
    if choice == "win-restricted":
        wsb = WindowsRestrictedSandbox(repo_root)
        if not wsb.is_available():
            raise ConfigError(
                "Windows restricted-token sandbox is only available on Windows.",
                hint="Use `--sandbox os` (bwrap/sandbox-exec) or `--sandbox docker`.",
            )
        return wsb
    if choice == "os":
        os_sb = OSSandbox(repo_root, network_enabled=allow_network)
        if not os_sb.is_available():
            raise ConfigError(
                "Native OS sandbox (bwrap / sandbox-exec) is unavailable on this platform.",
                hint=(
                    "Use `--sandbox win-restricted`, `--sandbox docker`, "
                    "`--sandbox worktree`, or `--sandbox host`."
                ),
            )
        return os_sb
    raise ConfigError(
        f"Invalid --sandbox value: {sandbox!r} (expected host|worktree|docker|os|win-restricted).",
    )


def _mount_configured_mcp(
    runner: AgentRunner, forge_dir: Path, repo_root: Path, *, quiet: bool = False
) -> MCPManager:
    """Mount `.forge/mcp.json` servers into the active runner registry."""
    manager = mount_configured_mcp(runner.registry, forge_dir=forge_dir, repo_root=repo_root)
    if quiet:
        return manager
    all_tools = [name for names in manager.mounted_tools.values() for name in names]
    if all_tools:
        console.print(
            f"[cyan]Mounted {len(all_tools)} MCP capability tool(s):[/cyan] "
            + escape(", ".join(all_tools))
        )
    for name, err in manager.last_errors.items():
        console.print(
            f"[yellow]MCP server '{escape(name)}' unavailable:[/yellow] {escape(redact_text(err))}"
        )
    return manager


def _load_or_exit(
    overrides: dict[str, Any] | None = None,
    *,
    repo_root: Path | None = None,
) -> ForgeConfig:
    try:
        return load_config(overrides=overrides, repo_root=repo_root)
    except ConfigError as exc:
        console.print(f"[bold red]Config error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc


@app.command()
def followup(
    session_id: str = typer.Argument(..., help="Prior session ID to continue from."),
    task: str = typer.Argument(..., help="Follow-up instruction to execute."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    mode: str | None = typer.Option(None, "--mode", help="Execution mode: ask | edit | auto."),
    verify: str | None = typer.Option(None, "--verify", help="Override verification command."),
    max_steps: int | None = typer.Option(None, "--max-steps", help="Maximum agent steps."),
    max_repairs: int | None = typer.Option(None, "--max-repairs", help="Maximum repair attempts."),
    approve_ask: bool = typer.Option(
        False, "--approve-ask", help="Allow ASK commands in auto mode."
    ),
) -> None:
    """Run a multi-turn follow-up task seeded with a prior session's history and files."""
    repo_root = repo.resolve()
    config = _load_or_exit(
        overrides={
            "forge_mode": mode,
            "verify_command": verify,
            "max_steps": max_steps,
            "max_repairs": max_repairs,
        },
        repo_root=repo_root,
    )
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}")
        raise typer.Exit(code=5)
    forge_dir = resolve_forge_dir(repo_root, config)
    configure_logging(log_file=forge_dir / "forge.log")
    effective_mode = RunMode(mode.lower()) if mode else config.forge_mode
    runner = AgentRunner(
        config=config,
        repo_root=repo_root,
        callbacks=_make_callbacks(),
        approvals=ApprovalManager(interactive=(effective_mode != RunMode.AUTO)),
        explicit_approve_ask=approve_ask,
    )
    try:
        verdict = runner.continue_session(
            session_id,
            task,
            mode=effective_mode,
            verify_command=verify,
        )
    except (ConfigError, PolicyError) as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=exc.exit_code) from exc
    finally:
        runner.close()
    _render_verdict(verdict)
    raise typer.Exit(code=VERDICT_EXIT_CODES.get(verdict.status, 2))


@app.command()
def doctor(
    repo: Path = typer.Option(Path("."), "--repo", help="Repository path to check."),
    check_connectivity: bool = typer.Option(
        True,
        "--connectivity/--no-connectivity",
        help="Run lightweight provider connectivity checks.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect local toolchain, config, provider readiness, and writable .forge directory."""
    repo_root = repo.resolve()
    checks: list[dict[str, str]] = []
    critical_failed = False

    def add_check(name: str, status: str, details: str) -> None:
        checks.append({"check": name, "status": status, "details": redact_text(details)})

    try:
        config = load_config(repo_root=repo_root)
        add_check("Configuration", "OK", "validated")
    except ConfigError as exc:
        add_check("Configuration", "FAIL", str(exc))
        critical_failed = True
        config = ForgeConfig()

    # Python version
    py_ok = sys.version_info >= (3, 12)
    add_check(
        "Python >= 3.12",
        "OK" if py_ok else "FAIL",
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    )
    if not py_ok:
        critical_failed = True

    # Git (required)
    git_bin = shutil.which("git")
    add_check("git (required)", "OK" if git_bin else "FAIL", git_bin or "not found in PATH")
    if not git_bin:
        critical_failed = True
    elif (repo_root / ".git").exists():
        git_warn = get_git_health_warning(repo_root)
        if git_warn:
            add_check("git repo health", "WARN", git_warn[:160])
        else:
            add_check("git repo health", "OK", str(repo_root))

    # ripgrep (optional)
    rg_bin = shutil.which("rg")
    add_check(
        "rg / ripgrep (optional)",
        "OK" if rg_bin else "WARN",
        rg_bin or "not installed (pure-Python search fallback will be used)",
    )

    # uv (optional)
    uv_bin = shutil.which("uv")
    add_check("uv (optional)", "OK" if uv_bin else "INFO", uv_bin or "not found in PATH")

    # Writable .forge directory
    forge_dir = resolve_forge_dir(repo_root, config)
    try:
        forge_dir.mkdir(parents=True, exist_ok=True)
        probe = forge_dir / ".doctor_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        add_check("Writable .forge dir", "OK", str(forge_dir))
    except OSError as exc:
        add_check("Writable .forge dir", "FAIL", f"{forge_dir}: {exc}")
        critical_failed = True

    # Provider config (never print secret values)
    gw = build_gateway(config)
    try:
        configured = gw.configured_providers()
        if configured:
            add_check("Configured providers", "OK", ", ".join(configured))
        else:
            add_check(
                "Configured providers",
                "WARN",
                "none (set GROQ_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY, or OLLAMA_MODEL in .env)",
            )

        # Lightweight connectivity checks
        if check_connectivity:
            for name in config.provider_order:
                prov = gw.providers.get(name)
                if prov is None:
                    continue
                if not prov.is_configured() and name != "ollama":
                    add_check(f"Provider: {name}", "SKIP", "key not set")
                    continue
                ok, msg = prov.healthcheck(timeout_seconds=3.0)
                add_check(f"Provider: {name}", "OK" if ok else "WARN", msg)
    finally:
        gw.close()

    # .env hygiene check
    env_file = repo_root / ".env"
    if env_file.is_file():
        gitignore = repo_root / ".gitignore"
        gi_text = (
            gitignore.read_text(encoding="utf-8", errors="replace") if gitignore.is_file() else ""
        )
        if ".env" in gi_text:
            add_check(".env hygiene", "OK", ".env present and referenced in .gitignore")
        else:
            add_check(
                ".env hygiene",
                "WARN",
                ".env exists but '.env' was not found in .gitignore (risk of accidental commit)",
            )

    # Token budget consistency
    if config.max_prompt_tokens + config.max_completion_tokens > config.max_tokens_per_run:
        add_check(
            "Token budget bounds",
            "WARN",
            (
                f"MAX_PROMPT_TOKENS ({config.max_prompt_tokens}) + "
                f"MAX_COMPLETION_TOKENS ({config.max_completion_tokens}) > "
                f"MAX_TOKENS_PER_RUN ({config.max_tokens_per_run})"
            ),
        )

    # Safe config summary
    add_check(
        "Mode / Max steps / repairs",
        "OK",
        f"{config.forge_mode.value} / {config.max_steps} / {config.max_repairs}",
    )

    if as_json:
        typer.echo(json.dumps({"ok": not critical_failed, "checks": checks}, indent=2))
    else:
        style_map = {
            "OK": "[green]OK[/green]",
            "WARN": "[yellow]WARN[/yellow]",
            "FAIL": "[red]FAIL[/red]",
            "SKIP": "[dim]SKIP[/dim]",
            "INFO": "[dim]INFO[/dim]",
        }
        table = Table(title="Forge Doctor", show_header=True, header_style="bold cyan")
        table.add_column("Check")
        table.add_column("Status")
        table.add_column("Details")
        for c in checks:
            table.add_row(
                escape(c["check"]),
                style_map.get(c["status"], escape(c["status"])),
                escape(c["details"]),
            )
        console.print(table)

    if critical_failed:
        raise typer.Exit(code=5)


@app.command()
def run(
    task: str = typer.Argument(..., help="Software engineering task to execute."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    mode: str | None = typer.Option(None, "--mode", help="Execution mode: ask | edit | auto."),
    verify: str | None = typer.Option(None, "--verify", help="Explicit verification command."),
    max_steps: int | None = typer.Option(None, "--max-steps", help="Maximum agent steps."),
    max_repairs: int | None = typer.Option(None, "--max-repairs", help="Maximum repair attempts."),
    model: str | None = typer.Option(None, "--model", help="Override DEFAULT_MODEL."),
    fast_model: str | None = typer.Option(None, "--fast-model", help="Override FAST_MODEL."),
    approve_ask: bool = typer.Option(
        False, "--approve-ask", help="Allow ASK commands in auto mode."
    ),
    rollback_on_fail: bool = typer.Option(
        False, "--rollback-on-fail", help="Restore modified files if verdict is FAILED/BUDGET_HIT."
    ),
    live: bool = typer.Option(
        False, "--live", help="Render the Rich Live dashboard with timeline and diff preview."
    ),
    worktree: bool = typer.Option(
        False,
        "--worktree",
        help="Run inside an isolated temporary git worktree (main working tree stays untouched).",
    ),
    apply_worktree: bool = typer.Option(
        False,
        "--apply-worktree",
        help="When using --worktree, apply the verified diff back to the main repo on VERIFIED_PASS.",
    ),
    sandbox: str = typer.Option(
        "host",
        "--sandbox",
        help="Command execution sandbox: host | worktree | docker | os | win-restricted.",
    ),
    mcp_cmd: str | None = typer.Option(
        None,
        "--mcp-cmd",
        help="Optional local MCP stdio server command (e.g. 'python server.py') whose tools are mounted.",
    ),
    continue_session: str | None = typer.Option(
        None,
        "--continue-session",
        help="Seed this run with context, history, and touched files from a prior session ID.",
    ),
    approve_plan: bool = typer.Option(
        False,
        "--approve-plan",
        help="Pause after PLAN and ask for interactive approval before editing.",
    ),
) -> None:
    """Run the full Forge agent loop on a task inside a local repository."""
    repo_root = repo.resolve()
    config = _load_or_exit(
        overrides={
            "forge_mode": mode,
            "verify_command": verify,
            "max_steps": max_steps,
            "max_repairs": max_repairs,
            "default_model": model,
            "fast_model": fast_model,
            "rollback_on_fail": rollback_on_fail or None,
        },
        repo_root=repo_root,
    )
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {repo_root}")
        raise typer.Exit(code=5)

    sandbox_mode = sandbox.strip().lower()
    if sandbox_mode not in {"host", "worktree", "docker", "os", "win-restricted"}:
        console.print(
            f"[bold red]Invalid --sandbox value:[/bold red] {escape(sandbox)} "
            "(expected host|worktree|docker|os|win-restricted)"
        )
        raise typer.Exit(code=5)

    effective_mode = RunMode(mode.lower()) if mode else config.forge_mode
    forge_dir = resolve_forge_dir(repo_root, config)
    configure_logging(log_file=forge_dir / "forge.log")

    wt_sandbox: WorktreeSandbox | None = None
    cmd_sb: DockerSandbox | OSSandbox | WindowsRestrictedSandbox | None = None
    run_root = repo_root
    if worktree or sandbox_mode == "worktree":
        wt_sandbox = WorktreeSandbox(repo_root)
        try:
            run_root = wt_sandbox.create()
        except ForgeError as exc:
            console.print(f"[bold red]Worktree error:[/bold red] {redact_text(str(exc))}")
            raise typer.Exit(code=5) from exc
    if sandbox_mode in {"docker", "os", "win-restricted"}:
        try:
            cmd_sb = _resolve_command_sandbox(
                sandbox_mode, run_root, allow_network=config.allow_network_commands
            )
        except ConfigError as exc:
            if wt_sandbox is not None:
                wt_sandbox.cleanup()
            console.print(f"[bold red]Sandbox unavailable:[/bold red] {redact_text(str(exc))}")
            raise typer.Exit(code=5) from exc

    dash: LiveDashboard | None = None
    callbacks = _make_callbacks()
    if live:
        dash = LiveDashboard(
            console=console,
            repo_root=run_root,
            task=task,
            mode=effective_mode,
            max_tokens=config.max_tokens_per_run,
        )
        callbacks = dash.callbacks()
    if approve_plan:

        def _cli_approve_plan(steps: list[str], summary: str) -> tuple[bool, list[str] | None]:
            console.print(
                Panel(
                    Text(
                        (f"{summary}\n\n" if summary else "")
                        + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
                    ),
                    title="Approve Plan Before Editing",
                    border_style="yellow",
                )
            )
            ok = typer.confirm("Proceed with this plan?", default=True)
            return ok, None

        callbacks.on_approve_plan = _cli_approve_plan

    mcp_client: MCPStdioClient | None = None
    mcp_manager: MCPManager | None = None
    runner = AgentRunner(
        config=config,
        repo_root=run_root,
        callbacks=callbacks,
        explicit_approve_ask=approve_ask,
        docker_sandbox=cmd_sb,
    )
    mcp_manager = _mount_configured_mcp(runner, forge_dir, run_root, quiet=live)
    if mcp_cmd:
        import shlex

        try:
            mcp_client = MCPStdioClient(shlex.split(mcp_cmd), cwd=str(run_root))
            init = mcp_client.start()
            caps = init.get("capabilities") if isinstance(init, dict) else None
            mounted = mount_mcp_capabilities(
                runner.registry,
                mcp_client,
                namespace="mcp_cli",
                capabilities=caps if isinstance(caps, dict) else None,
            )
            console.print(
                f"[cyan]Mounted {len(mounted)} MCP tool(s):[/cyan] {', '.join(mounted) or '(none)'}"
            )
        except Exception as exc:
            if mcp_client is not None:
                mcp_client.close()
            mcp_manager.close()
            runner.close()
            if wt_sandbox is not None:
                wt_sandbox.cleanup()
            console.print(f"[bold red]MCP error:[/bold red] {redact_text(str(exc))}")
            raise typer.Exit(code=5) from exc
    try:
        if dash is not None:
            with dash:
                if continue_session:
                    verdict = runner.continue_session(
                        continue_session,
                        task,
                        mode=effective_mode,
                        verify_command=verify,
                        rollback_on_fail=rollback_on_fail or config.rollback_on_fail,
                    )
                else:
                    verdict = runner.run(
                        task,
                        mode=effective_mode,
                        verify_command=verify,
                        rollback_on_fail=rollback_on_fail or config.rollback_on_fail,
                    )
        elif continue_session:
            verdict = runner.continue_session(
                continue_session,
                task,
                mode=effective_mode,
                verify_command=verify,
                rollback_on_fail=rollback_on_fail or config.rollback_on_fail,
            )
        else:
            verdict = runner.run(
                task,
                mode=effective_mode,
                verify_command=verify,
                rollback_on_fail=rollback_on_fail or config.rollback_on_fail,
            )
    except (ConfigError, PolicyError) as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=exc.exit_code) from exc
    finally:
        if mcp_client is not None:
            with contextlib.suppress(Exception):
                mcp_client.close()
        with contextlib.suppress(Exception):
            mcp_manager.close()
        with contextlib.suppress(Exception):
            runner.close()
        if wt_sandbox is not None:
            wt_diff = ""
            with contextlib.suppress(ForgeError):
                wt_diff = wt_sandbox.diff()
            if wt_diff.strip():
                console.print(
                    Panel(
                        Text(redact_text(wt_diff[:8000])),
                        title="Isolated Worktree Diff (main tree untouched)",
                        border_style="cyan",
                    )
                )
                if (
                    apply_worktree
                    and "verdict" in locals()
                    and verdict.status == VerdictStatus.VERIFIED_PASS
                ):
                    try:
                        if wt_sandbox.apply_to_main():
                            console.print(
                                "[green]Applied verified worktree diff to main repo.[/green]"
                            )
                    except ForgeError as apply_exc:
                        console.print(
                            f"[bold red]Failed to apply worktree diff:[/bold red] {escape(redact_text(str(apply_exc)))}"
                        )
            with contextlib.suppress(Exception):
                wt_sandbox.cleanup()

    _render_verdict(verdict)
    raise typer.Exit(code=VERDICT_EXIT_CODES.get(verdict.status, 2))


@app.command()
def tui(
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    verify: str | None = typer.Option(None, "--verify", help="Default verification command."),
    worktree: bool = typer.Option(
        False, "--worktree", help="Start with isolated git worktree sandbox enabled."
    ),
    sandbox: str = typer.Option(
        "host",
        "--sandbox",
        help="Execution backend: host|worktree|docker|os|win-restricted.",
    ),
    approve_ask: bool = typer.Option(
        False, "--approve-ask", help="Allow ASK commands in auto mode."
    ),
    fullscreen: bool = typer.Option(
        False,
        "--fullscreen",
        help="Launch the optional full-screen Textual app (requires `uv add textual`).",
    ),
) -> None:
    """Launch the interactive Forge terminal UI (slash commands + live diff dashboard)."""
    config = _load_or_exit(overrides={"verify_command": verify}, repo_root=repo.resolve())
    repo_root = repo.resolve()
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {repo_root}")
        raise typer.Exit(code=5)
    _warn_workspace_hygiene(repo_root)
    try:
        docker_sandbox = _resolve_command_sandbox(
            sandbox, repo_root, allow_network=config.allow_network_commands
        )
    except ConfigError as exc:
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    if fullscreen:
        try:
            launch_textual_app(
                config=config,
                repo_root=repo_root,
                verify_command=verify or None,
                use_worktree=worktree or sandbox.strip().lower() == "worktree",
                explicit_approve_ask=approve_ask,
                docker_sandbox=docker_sandbox,
            )
        except ConfigError as exc:
            console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
            raise typer.Exit(code=5) from exc
        return
    run_tui(
        config=config,
        repo_root=repo_root,
        verify_command=verify,
        use_worktree=worktree or sandbox.strip().lower() == "worktree",
        explicit_approve_ask=approve_ask,
        docker_sandbox=docker_sandbox,
        console=console,
    )


@app.command()
def plan(
    task: str = typer.Argument(..., help="Software engineering task to plan."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    model: str | None = typer.Option(None, "--model", help="Override DEFAULT_MODEL."),
    fast_model: str | None = typer.Option(None, "--fast-model", help="Override FAST_MODEL."),
) -> None:
    """Gather context and generate a minimal plan without making any edits."""
    repo_root = repo.resolve()
    config = _load_or_exit(
        overrides={"forge_mode": "ask", "default_model": model, "fast_model": fast_model},
        repo_root=repo_root,
    )
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {repo_root}")
        raise typer.Exit(code=5)

    forge_dir = resolve_forge_dir(repo_root, config)
    configure_logging(log_file=forge_dir / "forge.log")

    runner = AgentRunner(config=config, repo_root=repo_root, callbacks=_make_callbacks())
    try:
        verdict = runner.run(task, mode=RunMode.ASK, plan_only=True)
    except (ConfigError, PolicyError) as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=exc.exit_code) from exc
    finally:
        runner.close()

    _render_verdict(verdict)
    raise typer.Exit(code=0)


@app.command()
def resume(
    session_id: str = typer.Argument(..., help="Session ID to resume."),
    repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
    sandbox: str = typer.Option(
        "host", "--sandbox", help="Execution backend: host|docker|os|win-restricted."
    ),
) -> None:
    """Resume an interrupted or checkpointed Forge session."""
    try:
        validate_session_id(session_id)
    except ConfigError as exc:
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    repo_root = repo.resolve()
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}")
        raise typer.Exit(code=5)
    config = _load_or_exit(repo_root=repo_root)
    forge_dir = resolve_forge_dir(repo_root, config)
    configure_logging(log_file=forge_dir / "forge.log")
    try:
        docker_sandbox = _resolve_command_sandbox(
            sandbox, repo_root, allow_network=config.allow_network_commands
        )
    except ConfigError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    runner: AgentRunner | None = None
    mcp_manager: MCPManager | None = None
    try:
        runner = AgentRunner(
            config=config,
            repo_root=repo_root,
            callbacks=_make_callbacks(),
            docker_sandbox=docker_sandbox,
        )
        mcp_manager = _mount_configured_mcp(runner, forge_dir, repo_root)
        verdict = runner.resume(session_id)
    except (ConfigError, PolicyError) as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=exc.exit_code) from exc
    finally:
        if mcp_manager is not None:
            with contextlib.suppress(Exception):
                mcp_manager.close()
        if runner is not None:
            with contextlib.suppress(Exception):
                runner.close()

    _render_verdict(verdict)
    raise typer.Exit(code=VERDICT_EXIT_CODES.get(verdict.status, 2))


@app.command(name="exec")
def exec_cmd(
    task: str = typer.Argument(..., help="Task to execute non-interactively."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    mode: str | None = typer.Option(None, "--mode", help="Run mode: ask|edit|auto."),
    verify: str | None = typer.Option(None, "--verify", help="Explicit verification command."),
    max_steps: int | None = typer.Option(None, "--max-steps", help="Maximum state transitions."),
    max_repairs: int | None = typer.Option(None, "--max-repairs", help="Maximum repair attempts."),
    model: str | None = typer.Option(None, "--model", help="Override DEFAULT_MODEL."),
    sandbox: str = typer.Option(
        "host",
        "--sandbox",
        help="Execution backend: host|worktree|docker|os|win-restricted.",
    ),
    worktree: bool = typer.Option(False, "--worktree", help="Isolate run in a git worktree."),
    approve_ask: bool = typer.Option(
        False, "--approve-ask", help="Allow ASK commands in auto mode."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit unified forge.events JSONL events on stdout."
    ),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress non-event output."),
) -> None:
    """Run Forge non-interactively for scripts and CI with structured event output."""
    repo_root = repo.resolve()
    if not repo_root.is_dir():
        typer.echo(f"Repo directory not found: {repo_root}", err=True)
        raise typer.Exit(code=5)

    config = _load_or_exit(
        overrides={
            "forge_mode": mode,
            "verify_command": verify,
            "max_steps": max_steps,
            "max_repairs": max_repairs,
            "default_model": model,
        },
        repo_root=repo_root,
    )
    forge_dir = resolve_forge_dir(repo_root, config)
    configure_logging(log_file=forge_dir / "forge.log")

    def _emit_event(payload: str) -> None:
        typer.echo(payload)

    if as_json:
        current_state = {"value": AgentState.INTAKE.value}

        def _on_state(state: AgentState, reason: str) -> None:
            ev = StateTransitionEvent(
                from_state=current_state["value"],
                to_state=state.value,
                reason=redact_text(reason),
            )
            current_state["value"] = state.value
            _emit_event(ev.model_dump_json())

        def _on_tool(name: str, ok: bool, duration_ms: int, detail: str) -> None:
            ev = ToolResultEvent(
                tool_name=name,
                ok=ok,
                duration_ms=duration_ms,
                error=redact_text(detail[:300]) if not ok and detail else None,
            )
            _emit_event(ev.model_dump_json())

        def _on_verify(res: VerificationResult) -> None:
            ev = VerifierEvent(status=res.status.value, reason=redact_text(res.reason))
            _emit_event(ev.model_dump_json())

        callbacks = AgentCallbacks(on_state=_on_state, on_tool=_on_tool, on_verify=_on_verify)
    elif quiet:
        callbacks = AgentCallbacks()
    else:
        callbacks = _make_callbacks()

    use_wt = worktree or sandbox.strip().lower() == "worktree"
    wt_sandbox = WorktreeSandbox(repo_root) if use_wt else None
    run_repo = repo_root
    runner: AgentRunner | None = None
    mcp_manager: MCPManager | None = None
    try:
        if wt_sandbox is not None:
            run_repo = wt_sandbox.create()
        docker_sandbox = _resolve_command_sandbox(
            sandbox, run_repo, allow_network=config.allow_network_commands
        )
        runner = AgentRunner(
            config=config,
            repo_root=run_repo,
            approvals=ApprovalManager(interactive=False),
            callbacks=callbacks,
            explicit_approve_ask=approve_ask,
            docker_sandbox=docker_sandbox,
        )
        mcp_manager = _mount_configured_mcp(runner, forge_dir, run_repo, quiet=as_json or quiet)
        verdict = runner.run(task, mode=config.forge_mode, verify_command=verify)
    except (ConfigError, PolicyError) as exc:
        typer.echo(redact_text(str(exc)), err=True)
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        typer.echo(redact_text(str(exc)), err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    finally:
        if mcp_manager is not None:
            with contextlib.suppress(Exception):
                mcp_manager.close()
        if runner is not None:
            with contextlib.suppress(Exception):
                runner.close()
        if wt_sandbox is not None:
            with contextlib.suppress(Exception):
                wt_sandbox.cleanup()

    exit_code = VERDICT_EXIT_CODES.get(verdict.status, 2)
    if as_json:
        ev = VerdictEvent(
            session_id=verdict.session_id,
            status=verdict.status.value,
            reason=redact_text(verdict.reason),
            exit_code=exit_code,
            total_tokens=verdict.total_tokens,
            wall_time_seconds=verdict.wall_time_seconds,
        )
        _emit_event(ev.model_dump_json())
    elif not quiet:
        _render_verdict(verdict)
    raise typer.Exit(code=exit_code)


register_admin_commands(
    app,
    console=console,
    load_or_exit=_load_or_exit,
    eval_runner=lambda *a, **kw: run_eval_suite(*a, **kw),
)
register_workbench_commands(
    app,
    console=console,
    load_or_exit=_load_or_exit,
    gateway_factory=lambda cfg: build_gateway(cfg),
)


if __name__ == "__main__":
    app()
