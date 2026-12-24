"""Tests for v10 wiring: OSSandbox, CLI --sandbox os, forge mcp login, and live LSP detection."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.config import ForgeConfig
from forge.errors import ConfigError, ForgeError
from forge.lsp.client import LSPClient
from forge.mcp.oauth import extract_code_and_state, save_mcp_token
from forge.safety.workspace import WorkspaceJail
from forge.sandbox.os_sandbox import OSSandbox
from forge.tools.base import ToolContext
from forge.tools.shell import RunCommandTool
from forge.types import CommandExecution, RunMode

runner = CliRunner()


def test_os_sandbox_executes_via_run_command_tool(tmp_path: Path) -> None:
    seen: list[str] = []

    class _FakeOSSandbox:
        def run(
            self,
            shell_cmd: str,
            *,
            workdir_rel: str = ".",
            timeout_seconds: float = 120.0,
            max_output_chars: int = 20_000,
        ) -> CommandExecution:
            del workdir_rel, timeout_seconds, max_output_chars
            seen.append(shell_cmd)
            return CommandExecution(
                command=shell_cmd,
                cwd="os-sandbox:bwrap:.",
                exit_code=0,
                stdout_tail="sandboxed ok",
                stderr_tail="",
                combined_tail="sandboxed ok",
                duration_ms=5,
            )

    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(forge_mode=RunMode.AUTO),
        mode=RunMode.AUTO,
        docker_sandbox=_FakeOSSandbox(),
    )
    res = RunCommandTool().run(ctx, {"cmd": "python -m pytest -q"})
    assert res.ok is True
    assert seen == ["python -m pytest -q"]
    assert isinstance(res.data, dict)
    assert res.data["cwd"] == "os-sandbox:bwrap:."


def test_os_sandbox_unavailable_reports_clear_error_on_windows(tmp_path: Path) -> None:
    sb = OSSandbox(tmp_path, backend="none")
    assert sb.is_available() is False
    with pytest.raises(ForgeError):
        sb.build_command("pytest -q")


def test_cli_sandbox_os_option_present_and_mcp_login_help() -> None:
    import re

    ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    for cmd in ("run", "exec", "resume", "tui"):
        res = runner.invoke(app, [cmd, "--help"])
        plain = ansi_re.sub("", res.stdout)
        assert res.exit_code == 0, plain
        assert "|os" in plain or "| os" in plain

    if sys.platform == "win32":
        # Honest fail-closed behavior on Windows where bwrap/sandbox-exec are unavailable.
        exec_os = runner.invoke(app, ["exec", "noop", "--sandbox", "os"])
        assert exec_os.exit_code == 5

    login_help = runner.invoke(app, ["mcp", "login", "--help"])
    plain_login = ansi_re.sub("", login_help.stdout)
    assert login_help.exit_code == 0, plain_login
    assert "--authorize-url" in plain_login
    assert "--token-url" in plain_login


def test_oauth_extract_code_state_and_save_token(tmp_path: Path) -> None:
    code, state = extract_code_and_state("http://127.0.0.1:8765/callback?code=abc123&state=xyz")
    assert code == "abc123"
    assert state == "xyz"

    bare_code, bare_state = extract_code_and_state("just_a_code")
    assert bare_code == "just_a_code"
    assert bare_state is None

    with pytest.raises(ConfigError):
        extract_code_and_state("http://127.0.0.1:8765/callback?state=xyz")

    token_file = tmp_path / ".forge" / "mcp_tokens.json"
    save_mcp_token(
        token_file,
        "remote_srv",
        {"access_token": "tok_demo_secret", "token_type": "Bearer", "scope": "mcp:read"},
    )
    loaded: dict[str, Any] = json.loads(token_file.read_text(encoding="utf-8"))
    assert loaded["remote_srv"]["access_token"] == "tok_demo_secret"


def test_lsp_detect_server_returns_resolved_launchable_path() -> None:
    for suffix in (".py", ".ts"):
        cmd = LSPClient.detect_server_for_suffix(suffix)
        if cmd is not None:
            assert Path(cmd[0]).is_file()
            assert not cmd[0].lower().endswith(".ps1")


def test_lsp_wait_for_diagnostics_receives_async_push_and_times_out(tmp_path: Path) -> None:
    import threading
    import time

    client = LSPClient(["fake"], root_path=tmp_path)
    uri = (tmp_path / "demo.py").as_uri()
    assert client.diagnostics_version(uri) == 0

    # Timeout path returns [] cleanly
    empty = client.wait_for_diagnostics(uri, since_version=0, timeout_seconds=0.05)
    assert empty == []

    # Async background push wakes wait_for_diagnostics immediately (including `%3A` URI normalization)
    encoded_uri = uri.replace("C:", "c%3A")

    def _push() -> None:
        from forge.lsp.client import _norm_uri

        time.sleep(0.05)
        norm = _norm_uri(encoded_uri)
        with client._cond:
            client.diagnostics[norm] = [{"message": "type mismatch", "severity": 1}]
            client._diag_versions[norm] = client._diag_versions.get(norm, 0) + 1
            client._cond.notify_all()

    t = threading.Thread(target=_push, daemon=True)
    t.start()
    pushed = client.wait_for_diagnostics(uri, since_version=0, timeout_seconds=2.0)
    t.join(timeout=1.0)
    assert len(pushed) == 1
    assert pushed[0]["message"] == "type mismatch"
    assert client.diagnostics_version(uri) == 1
