"""Forge Typer CLI with Rich streaming console output."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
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
from forge.config import ForgeConfig, load_config, resolve_forge_dir
from forge.context.symbols import extract_python_symbols
from forge.errors import ConfigError, ForgeError, PolicyError
from forge.eval.report import render_eval_markdown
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
from forge.mcp.config import MCPServerConfig, load_mcp_config
from forge.mcp.manager import (
    MCPManager,
    mount_configured_mcp,
    remove_mcp_server,
    save_mcp_server,
    set_mcp_server_enabled,
)
from forge.mcp.oauth import (
    build_authorization_url,
    exchange_authorization_code,
    extract_code_and_state,
    generate_pkce_pair,
    load_mcp_token_entry,
    refresh_access_token,
    save_mcp_token,
    verify_oauth_state,
)
from forge.safety.approvals import ApprovalManager
from forge.safety.path_policy import is_sensitive_read_path, validate_session_id
from forge.safety.redact import redact_obj, redact_text
from forge.sandbox.container import DockerSandbox
from forge.sandbox.os_sandbox import OSSandbox
from forge.sandbox.win_sandbox import WindowsRestrictedSandbox
from forge.sandbox.worktree import WorktreeSandbox
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter
from forge.tools.git_tools import get_git_health_warning
from forge.tools.shell import build_sanitized_env
from forge.types import (
    VERDICT_EXIT_CODES,
    AgentState,
    FinalVerdict,
    Message,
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
mcp_app = typer.Typer(
    name="mcp",
    help="Inspect local MCP server configuration (.forge/mcp.json).",
    no_args_is_help=True,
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
            f"[cyan]Mounted {len(all_tools)} MCP capability tool(s):[/cyan] {', '.join(all_tools)}"
        )
    for name, err in manager.last_errors.items():
        console.print(f"[yellow]MCP server '{name}' unavailable:[/yellow] {redact_text(err)}")
    return manager


def _load_or_exit(
    overrides: dict[str, Any] | None = None,
    *,
    repo_root: Path | None = None,
) -> ForgeConfig:
    try:
        return load_config(overrides=overrides, repo_root=repo_root)
    except ConfigError as exc:
        console.print(f"[bold red]Config error:[/bold red] {redact_text(str(exc))}")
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
        console.print(f"[bold red]Repo directory not found:[/bold red] {repo_root}")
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
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    except ForgeError as exc:
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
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


@app.command()
def sessions(
    repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
    limit: int = typer.Option(20, "--limit", help="Maximum sessions to display."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List recent Forge sessions stored locally in .forge/state.db."""
    config = _load_or_exit(repo_root=repo.resolve())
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
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    config = _load_or_exit(repo_root=repo.resolve())
    forge_dir = resolve_forge_dir(repo.resolve(), config)
    db_path = forge_dir / "state.db"
    if not db_path.is_file():
        console.print(f"[red]No Forge state found at {db_path}[/red]")
        raise typer.Exit(code=5)

    with ForgeStore(db_path) as store:
        session = store.get_session(session_id)
        if session is None:
            console.print(f"[red]Session not found: {session_id}[/red]")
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
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    config = _load_or_exit(repo_root=repo.resolve())
    forge_dir = resolve_forge_dir(repo.resolve(), config)
    trace_path = forge_dir / "traces" / f"{session_id}.jsonl"
    events = TraceWriter.read_events(trace_path, tail=tail)
    if not events:
        console.print(f"[yellow]No trace events found for session {session_id}[/yellow]")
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
    config = _load_or_exit()
    gw_factory = None
    eval_mode = "live"
    if offline:
        from forge.eval.offline import build_offline_gateway

        gw_factory = build_offline_gateway
        eval_mode = "offline_scripted"
    try:
        report = run_eval_suite(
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
    config = _load_or_exit(repo_root=repo.resolve())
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


@mcp_app.command(name="list")
def mcp_list(
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    show_all: bool = typer.Option(False, "--all", help="Include disabled MCP servers."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List MCP servers configured in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    try:
        servers = load_mcp_config(mcp_path, include_disabled=show_all)
    except (ConfigError, ValueError) as exc:
        console.print(f"[bold red]MCP config error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc

    if as_json:
        safe_servers = [redact_obj(s.model_dump()) for s in servers]
        typer.echo(json.dumps({"servers": safe_servers}, indent=2))
        return
    if not servers:
        console.print(f"[dim]No MCP servers configured at {mcp_path}[/dim]")
        return

    table = Table(title=f"MCP Servers ({escape(str(mcp_path))})", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Transport")
    table.add_column("Enabled")
    table.add_column("Command / URL")
    table.add_column("CWD", style="dim")
    table.add_column("Timeout")
    for srv in servers:
        table.add_row(
            escape(srv.name),
            "http" if srv.url else "stdio",
            "[green]yes[/green]" if srv.enabled else "[dim]no[/dim]",
            escape(srv.url or " ".join(srv.command)),
            escape(srv.cwd if not srv.url else "-"),
            f"{srv.timeout_seconds:.1f}s",
        )
    console.print(table)


def _parse_mcp_headers(raw_headers: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in raw_headers or []:
        if ":" not in item:
            raise ConfigError(f"Invalid --header {item!r}; expected 'Name: Value'.")
        key, value = item.split(":", 1)
        if not key.strip():
            raise ConfigError(f"Invalid --header {item!r}; header name must not be empty.")
        headers[key.strip()] = value.strip()
    return headers


@mcp_app.command(name="add")
def mcp_add(
    name: str = typer.Argument(..., help="Unique MCP server name."),
    command: list[str] | None = typer.Argument(
        None, help="Command and arguments to launch a stdio MCP server."
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    cwd: str = typer.Option(".", "--cwd", help="Working directory relative to repo."),
    timeout: float = typer.Option(15.0, "--timeout", help="Request timeout in seconds."),
    url: str | None = typer.Option(
        None, "--url", help="Streamable HTTP MCP endpoint URL (instead of a command)."
    ),
    header: list[str] | None = typer.Option(
        None,
        "--header",
        help="Extra HTTP header 'Name: Value' for remote servers (repeatable).",
    ),
) -> None:
    """Register or update a stdio or streamable-HTTP MCP server in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    cmd_list = list(command or [])
    if bool(cmd_list) == bool(url):
        console.print("[bold red]Provide either a command or --url, not both.[/bold red]")
        raise typer.Exit(code=5)
    try:
        headers = _parse_mcp_headers(header)
        server = MCPServerConfig(
            name=name,
            command=cmd_list,
            url=url or "",
            headers=headers,
            cwd=cwd,
            timeout_seconds=timeout,
        )
    except (ConfigError, ValueError) as exc:
        console.print(f"[bold red]MCP config error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    save_mcp_server(mcp_path, server)
    console.print(f"[green]Saved MCP server '{name}' to {mcp_path}[/green]")


@mcp_app.command(name="remove")
def mcp_remove(
    name: str = typer.Argument(..., help="MCP server name to remove."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Remove an MCP server from `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if remove_mcp_server(mcp_path, name):
        console.print(f"[green]Removed MCP server '{name}' from {mcp_path}[/green]")
        return
    console.print(f"[yellow]MCP server '{name}' not found in {mcp_path}[/yellow]")
    raise typer.Exit(code=5)


@mcp_app.command(name="enable")
def mcp_enable(
    name: str = typer.Argument(..., help="MCP server name to enable."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Enable a configured MCP server in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if set_mcp_server_enabled(mcp_path, name, True):
        console.print(f"[green]Enabled MCP server '{name}'[/green]")
        return
    console.print(f"[yellow]MCP server '{name}' not found in {mcp_path}[/yellow]")
    raise typer.Exit(code=5)


@mcp_app.command(name="disable")
def mcp_disable(
    name: str = typer.Argument(..., help="MCP server name to disable."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Disable a configured MCP server in `.forge/mcp.json` without removing it."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if set_mcp_server_enabled(mcp_path, name, False):
        console.print(f"[yellow]Disabled MCP server '{name}'[/yellow]")
        return
    console.print(f"[yellow]MCP server '{name}' not found in {mcp_path}[/yellow]")
    raise typer.Exit(code=5)


@mcp_app.command(name="health")
def mcp_health(
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Probe configured MCP servers (transport, status, tools, capabilities)."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    manager = MCPManager(mcp_path, repo_root=repo_root)
    results = manager.health_check()
    if as_json:
        typer.echo(json.dumps({"servers": results}, indent=2))
        return
    if not results:
        console.print(f"[dim]No MCP servers configured at {mcp_path}[/dim]")
        return
    table = Table(title="MCP Server Health", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Transport")
    table.add_column("Status")
    table.add_column("Tools")
    table.add_column("Capabilities")
    table.add_column("Error")
    for item in results:
        style = (
            "green"
            if item["status"] == "OK"
            else ("dim" if item["status"] == "DISABLED" else "red")
        )
        caps = ", ".join(item.get("capabilities") or []) or "-"
        table.add_row(
            escape(str(item["name"])),
            escape(str(item.get("transport", "-"))),
            f"[{style}]{escape(str(item['status']))}[/{style}]",
            escape(str(item["tools_count"])),
            escape(caps),
            escape(redact_text(str(item["error"] or ""))),
        )
    console.print(table)


@mcp_app.command(name="login")
def mcp_login(
    name: str = typer.Argument(..., help="MCP server name to store token under."),
    authorize_url: str = typer.Option(..., "--authorize-url", help="OAuth 2.0 authorize URL."),
    token_url: str = typer.Option(..., "--token-url", help="OAuth 2.0 token endpoint URL."),
    client_id: str = typer.Option(..., "--client-id", help="OAuth client ID."),
    redirect_uri: str = typer.Option(
        "http://127.0.0.1:8765/callback", "--redirect-uri", help="OAuth redirect URI."
    ),
    scope: str = typer.Option("mcp:read mcp:tools", "--scope", help="Space-delimited OAuth scope."),
    code: str | None = typer.Option(
        None, "--code", help="Authorization code or full callback URL (skips interactive prompt)."
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the authorization URL instead of opening a browser."
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Authenticate a remote HTTP MCP server using RFC 7636 OAuth 2.0 PKCE."""
    import webbrowser

    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    pkce = generate_pkce_pair()
    try:
        auth_url, expected_state = build_authorization_url(
            authorize_endpoint=authorize_url,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            pkce=pkce,
        )
    except ConfigError as exc:
        console.print(f"[bold red]OAuth login failed:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    console.print(f"[cyan]OAuth authorization URL:[/cyan]\n{escape(auth_url)}")
    if not no_browser and code is None:
        webbrowser.open(auth_url)

    raw_response = code if code is not None else typer.prompt("Paste code or callback URL")
    is_callback_url = raw_response.strip().startswith(("http://", "https://"))
    try:
        auth_code, returned_state = extract_code_and_state(raw_response)
        verify_oauth_state(expected_state, returned_state, required=is_callback_url)
        token_data = exchange_authorization_code(
            token_endpoint=token_url,
            client_id=client_id,
            code=auth_code,
            redirect_uri=redirect_uri,
            code_verifier=pkce.verifier,
        )
    except ConfigError as exc:
        console.print(f"[bold red]OAuth login failed:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc

    token_path = resolve_forge_dir(repo_root, config) / "mcp_tokens.json"
    save_mcp_token(token_path, name, token_data)
    console.print(f"[green]Stored OAuth token for MCP server '{name}' at {token_path}[/green]")


@mcp_app.command(name="refresh")
def mcp_refresh(
    name: str = typer.Argument(..., help="MCP server name with a stored refresh token."),
    token_url: str = typer.Option(..., "--token-url", help="OAuth 2.0 token endpoint URL."),
    client_id: str = typer.Option(..., "--client-id", help="OAuth client ID."),
    scope: str | None = typer.Option(None, "--scope", help="Optional OAuth scope."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Refresh a stored OAuth 2.0 access token using its saved refresh_token."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    token_path = resolve_forge_dir(repo_root, config) / "mcp_tokens.json"
    entry = load_mcp_token_entry(token_path, name)
    if entry is None or not entry.get("refresh_token"):
        console.print(f"[red]No stored refresh_token found for MCP server '{name}'.[/red]")
        raise typer.Exit(code=5)
    try:
        refreshed = refresh_access_token(
            token_endpoint=token_url,
            client_id=client_id,
            refresh_token=str(entry["refresh_token"]),
            scope=scope,
        )
    except ConfigError as exc:
        console.print(f"[bold red]OAuth refresh failed:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    save_mcp_token(token_path, name, refreshed)
    console.print(f"[green]Refreshed OAuth token for MCP server '{name}'.[/green]")


@mcp_app.command(name="resources")
def mcp_resources(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List resources exposed by a configured MCP server."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        items = manager.list_server_resources(name)
    except Exception as exc:
        console.print(f"[bold red]MCP resources error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps({"server": name, "resources": items}, indent=2))
        return
    if not items:
        console.print(f"[dim]No resources exposed by '{name}'.[/dim]")
        return
    table = Table(title=f"MCP Resources ({escape(name)})", show_header=True)
    table.add_column("URI", style="cyan")
    table.add_column("Name")
    table.add_column("Description")
    for item in items:
        table.add_row(
            escape(str(item.get("uri", ""))),
            escape(str(item.get("name", ""))),
            escape(redact_text(str(item.get("description", ""))[:100])),
        )
    console.print(table)


@mcp_app.command(name="resource-read")
def mcp_resource_read(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    uri: str = typer.Argument(..., help="Resource URI to read."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Read and display a single resource from a configured MCP server (redacted)."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        data = manager.read_server_resource(name, uri)
    except Exception as exc:
        console.print(f"[bold red]MCP resource-read error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    contents = data.get("contents")
    if isinstance(contents, list) and contents:
        rendered = "\n\n".join(
            redact_text(str(c.get("text", c))) for c in contents if isinstance(c, dict)
        )
    else:
        rendered = redact_text(json.dumps(data, indent=2))
    console.print(
        Panel(
            Text(rendered[:12000]),
            title=escape(f"{name}: {uri}"),
            border_style="cyan",
        )
    )


@mcp_app.command(name="prompts")
def mcp_prompts(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List prompt templates exposed by a configured MCP server."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        items = manager.list_server_prompts(name)
    except Exception as exc:
        console.print(f"[bold red]MCP prompts error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps({"server": name, "prompts": items}, indent=2))
        return
    if not items:
        console.print(f"[dim]No prompts exposed by '{name}'.[/dim]")
        return
    table = Table(title=f"MCP Prompts ({escape(name)})", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Description")
    for item in items:
        table.add_row(
            escape(str(item.get("name", ""))),
            escape(redact_text(str(item.get("description", ""))[:100])),
        )
    console.print(table)


@mcp_app.command(name="prompt-get")
def mcp_prompt_get(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    prompt_name: str = typer.Argument(..., help="Prompt template name."),
    raw_args: str = typer.Option("{}", "--args", help="JSON object of prompt arguments."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Render and display a prompt template from a configured MCP server (redacted)."""
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        console.print(f"[bold red]Invalid --args JSON:[/bold red] {exc}")
        raise typer.Exit(code=5) from exc
    if not isinstance(parsed, dict):
        console.print("[bold red]--args must be a JSON object.[/bold red]")
        raise typer.Exit(code=5)
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        data = manager.get_server_prompt(name, prompt_name, parsed)
    except Exception as exc:
        console.print(f"[bold red]MCP prompt-get error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        Panel(
            Text(redact_text(json.dumps(data, indent=2))[:12000]),
            title=escape(f"{name}: prompt {prompt_name}"),
            border_style="cyan",
        )
    )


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
    config = _load_or_exit(repo_root=repo_root)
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


@app.command(name="export")
def export_cmd(
    session_id: str = typer.Argument(..., help="Session ID to export as a redacted repro bundle."),
    repo: Path = typer.Option(Path("."), "--repo", help="Repository containing .forge state."),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write JSON bundle to file instead of stdout."
    ),
) -> None:
    """Export a redacted reproducibility bundle (config, verdict, diff summary, traces)."""
    try:
        validate_session_id(session_id)
    except ConfigError as exc:
        console.print(f"[bold red]Error:[/bold red] {redact_text(str(exc))}")
        raise typer.Exit(code=5) from exc

    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    forge_dir = resolve_forge_dir(repo_root, config)
    db_path = forge_dir / "state.db"
    if not db_path.is_file():
        console.print(f"[red]No Forge state found at {db_path}[/red]")
        raise typer.Exit(code=5)

    with ForgeStore(db_path) as store:
        session = store.get_session(session_id)
        if session is None:
            console.print(f"[red]Session not found: {session_id}[/red]")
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
        console.print(f"[green]Exported redacted bundle to {output}[/green]")
    else:
        typer.echo(payload)


@app.command()
def review(
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    model: str | None = typer.Option(None, "--model", help="Override DEFAULT_MODEL."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Run an independent, read-only code review over the current git diff."""
    repo_root = repo.resolve()
    if not repo_root.is_dir():
        console.print(f"[bold red]Repo directory not found:[/bold red] {repo_root}")
        raise typer.Exit(code=5)

    config = _load_or_exit(
        overrides={"forge_mode": "ask", "default_model": model}, repo_root=repo_root
    )
    env = build_sanitized_env()
    safe_dir = str(repo_root).replace("\\", "/")

    def _git(*args: str) -> str:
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

    status_out = _git("status", "--short").rstrip("\r\n")
    changed_names: list[str] = []
    for line in status_out.splitlines():
        if len(line) <= 3:
            continue
        raw_entry = line[3:].strip()
        if " -> " in raw_entry:
            raw_entry = raw_entry.rsplit(" -> ", 1)[1].strip()
        norm_entry = raw_entry.strip('"').replace("\\", "/")
        if norm_entry.startswith(".forge/") or is_sensitive_read_path(norm_entry):
            continue
        changed_names.append(norm_entry)
    diff_out = ""
    if changed_names:
        diff_out = _git("diff", "--", *changed_names).strip()
        if not diff_out:
            diff_out = _git("diff", "--staged", "--", *changed_names).strip()
    if not diff_out:
        msg = "No working-tree or staged git changes to review."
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
                preview = ", ".join(f"{s.kind} {s.name}:{s.line}" for s in file_syms.symbols[:12])
                symbol_notes.append(f"- {rel}: {preview}")

    prompt = (
        "You are an independent, read-only senior code reviewer. "
        "Review ONLY the diff below for correctness bugs, security issues, edge cases, and missing tests. "
        "Be concise and honest. Do not invent issues.\n\n"
        f"Changed files:\n{redact_text(status_out[:2000])}\n\n"
        + ("Python symbols:\n" + "\n".join(symbol_notes) + "\n\n" if symbol_notes else "")
        + f"Git diff:\n{redact_text(diff_out[:24000])}"
    )

    gateway = build_gateway(config)
    try:
        resp = gateway.complete(
            [
                Message(role="system", content="You perform concise, evidence-based code reviews."),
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
        console.print(f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}")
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
        console.print(f"[bold red]Repo directory not found:[/bold red] {escape(str(repo_root))}")
        raise typer.Exit(code=5)
    backend = launch_desktop_app(repo_root, port=port)
    console.print(f"[dim]Closed Forge Desktop ({backend}).[/dim]")


@app.command()
def walkthrough(
    session_id: str = typer.Argument(..., help="Session ID whose Walkthrough report to display."),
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
    config = _load_or_exit(repo_root=repo_root)
    md = load_walkthrough(resolve_forge_dir(repo_root, config), session_id)
    if md is None:
        console.print(f"[yellow]No walkthrough artifact found for {escape(session_id)}[/yellow]")
        raise typer.Exit(code=5)
    console.print(
        Panel(
            Text(redact_text(md)), title=f"Walkthrough: {escape(session_id)}", border_style="cyan"
        )
    )


@app.command()
def parallel(
    tasks: list[str] = typer.Argument(..., help="Two or more tasks to run in isolated worktrees."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target local git repository path."),
    max_workers: int = typer.Option(3, "--max-workers", min=1, max=5, help="Concurrent worktrees."),
    verify: str | None = typer.Option(None, "--verify", help="Shared explicit verify command."),
    apply_on_pass: bool = typer.Option(
        False, "--apply-on-pass", help="Apply VERIFIED_PASS diffs back to the main repo."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Run multiple tasks concurrently in isolated temporary git worktrees."""
    from forge.agent.parallel import ParallelTaskSpec, run_parallel_tasks

    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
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


if __name__ == "__main__":
    app()
