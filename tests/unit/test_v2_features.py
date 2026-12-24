"""Tests for OpenAI adapter, AST symbols, worktree sandbox, LiveDashboard, and interactive TUI."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from rich.console import Console
from typer.testing import CliRunner

from forge.cli import app
from forge.config import ForgeConfig
from forge.context.symbols import build_symbol_outline, extract_python_symbols
from forge.errors import ProviderError
from forge.gateway.openai import OpenAIProvider
from forge.gateway.router import build_gateway
from forge.safety.approvals import ApprovalManager
from forge.safety.workspace import WorkspaceJail
from forge.sandbox.worktree import WorktreeSandbox
from forge.tools.base import ToolContext
from forge.tools.symbols import GetSymbolsTool
from forge.types import (
    AgentState,
    Message,
    ModelResponse,
    RunMode,
    VerdictStatus,
    VerificationResult,
)
from forge.ui.dashboard import LiveDashboard
from forge.ui.tui import run_tui


def test_openai_provider_complete_and_wiring() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-oa-1",
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "hello-openai"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            },
        )

    prov = OpenAIProvider(
        api_key="sk-test-placeholder-1234567890",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    resp = prov.complete([Message(role="user", content="hi")])
    assert resp.provider == "openai"
    assert resp.text == "hello-openai"
    assert resp.total_tokens == 18
    assert resp.cost_usd is None

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad key")

    bad_prov = OpenAIProvider(
        api_key="sk-bad-1234567890",
        client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
    )
    with pytest.raises(ProviderError) as exc_info:
        bad_prov.complete([Message(role="user", content="hi")])
    assert exc_info.value.retryable is False

    cfg = ForgeConfig(openai_api_key=SecretStr("sk-test-placeholder-1234567890"))
    assert "openai" in cfg.configured_providers()
    gw = build_gateway(cfg)
    assert "openai" in gw.configured_providers()


def test_ast_symbol_extraction_and_tool(tmp_path: Path) -> None:
    code = (
        "import os\n"
        "from pathlib import Path\n\n"
        "class Calc:\n"
        "    def add(self, a: int, b: int) -> int:\n"
        "        return a + b\n\n"
        "def helper(x: int) -> int:\n"
        "    return x * 2\n"
    )
    parsed = extract_python_symbols(code, rel_path="calc.py")
    assert "os" in parsed.imports
    assert "pathlib" in parsed.imports
    names = [s.name for s in parsed.symbols]
    assert names == ["Calc", "add", "helper"]

    (tmp_path / "calc.py").write_text(code, encoding="utf-8")
    outline = build_symbol_outline(tmp_path, ["calc.py"])
    assert "Calc.add" in outline

    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=False),
    )
    res = GetSymbolsTool().run(ctx, {"path": "calc.py"})
    assert res.ok
    assert isinstance(res.data, dict)
    assert len(res.data["symbols"]) == 3


def test_worktree_sandbox_isolates_edits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    safe_arg = f"safe.directory={repo.resolve().as_posix()}"
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.email", "t@forge.local"], cwd=str(repo), check=True
    )
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.name", "Forge Test"], cwd=str(repo), check=True
    )
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-c", safe_arg, "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "-c", safe_arg, "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    wt = WorktreeSandbox(repo)
    try:
        iso = wt.create()
        assert iso.is_dir()
        (iso / "a.py").write_text("x = 999\n", encoding="utf-8")
        diff_txt = wt.diff()
        assert "999" in diff_txt
        # Main working tree MUST remain untouched!
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    finally:
        wt.cleanup()
    assert wt.worktree_path is None


def test_live_dashboard_renders_cleanly(tmp_path: Path) -> None:
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=100)
    dash = LiveDashboard(
        console=con,
        repo_root=tmp_path,
        task="Fix calculator bug",
        mode=RunMode.EDIT,
        max_tokens=1000,
    )
    cbs = dash.callbacks()
    cbs.on_state(AgentState.PLAN, "planning")
    cbs.on_plan(["Inspect calc.py", "Apply patch"], "Minimal fix")
    cbs.on_model(
        ModelResponse(text="{}", provider="groq", model="m", total_tokens=120, latency_ms=50)
    )
    cbs.on_tool("read_file", True, 12, "calc.py")
    cbs.on_verify(VerificationResult(status=VerdictStatus.VERIFIED_PASS, reason="all pass"))
    layout = dash.render()
    con.print(layout)
    rendered = buf.getvalue()
    assert "FORGE" in rendered
    assert "VERIFIED_PASS" in rendered


def test_tui_commands_and_cli_help(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    cli = CliRunner()
    help_res = cli.invoke(app, ["run", "--help"])
    plain_help = ansi_re.sub("", help_res.output)
    assert help_res.exit_code == 0
    assert "--live" in plain_help
    assert "--worktree" in plain_help

    tui_help = cli.invoke(app, ["tui", "--help"])
    assert tui_help.exit_code == 0

    commands = iter(["/help", "/doctor", "/mode auto", "/worktree on", "/sessions", "/exit"])
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=100)
    monkeypatch.setattr(con, "input", lambda _prompt="": next(commands))
    run_tui(config=ForgeConfig(), repo_root=tmp_path, console=con)
    out = buf.getvalue()
    assert "FORGE" in out
    assert "Switched mode to auto" in out
    assert "Worktree isolation enabled" in out
    assert "Goodbye." in out
