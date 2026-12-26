"""Regression tests for quote-aware compound shell=False chains, Win32 Low-IL sandbox, and TS LSP discovery."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from forge.errors import ForgeError
from forge.lsp.client import LSPClient
from forge.sandbox.win_sandbox import WindowsRestrictedSandbox
from forge.tools.shell import (
    _split_safe_command_chain,
    _split_top_level_operators,
    build_sanitized_env,
    run_subprocess_command,
)


def test_split_top_level_operators_respects_quotes_and_rejects_unbalanced() -> None:
    py = sys.executable
    segs = _split_top_level_operators(f'{py} -c "print(\'a&&b||c;d\')" && {py} -c "print(2)"')
    assert segs is not None
    assert len(segs) == 2
    assert segs[0][0] == ""
    assert segs[1][0] == "&&"
    assert _split_top_level_operators(f'{py} -c "unterminated') is None
    assert _split_top_level_operators("&& pytest") is None


def test_command_chain_short_circuits_and_or_semicolon_without_shell(tmp_path: Path) -> None:
    py = sys.executable
    cmd_and = f'{py} -c "import sys; sys.exit(1)" && {py} -c "print(\'SHOULD_NOT_RUN\')"'
    res_and = run_subprocess_command(
        cmd_and, cwd=str(tmp_path), timeout_seconds=15.0, max_output_chars=4000
    )
    assert res_and.exit_code == 1
    assert "SHOULD_NOT_RUN" not in res_and.stdout_tail

    cmd_or = f'{py} -c "raise SystemExit(2)" || {py} -c "print(\'FALLBACK_RAN\')"'
    res_or = run_subprocess_command(
        cmd_or, cwd=str(tmp_path), timeout_seconds=15.0, max_output_chars=4000
    )
    assert res_or.exit_code == 0
    assert "FALLBACK_RAN" in res_or.stdout_tail

    cmd_semi = f"{py} -c \"print('FIRST')\" ; {py} -c \"print('SECOND')\""
    res_semi = run_subprocess_command(
        cmd_semi, cwd=str(tmp_path), timeout_seconds=15.0, max_output_chars=4000
    )
    assert res_semi.exit_code == 0
    assert "FIRST" in res_semi.stdout_tail
    assert "SECOND" in res_semi.stdout_tail

    env = build_sanitized_env(cwd=tmp_path)
    parsed = _split_safe_command_chain(cmd_or, env)
    assert parsed is not None
    assert len(parsed) == 2
    assert parsed[1][0] == "||"


def test_command_chain_supports_embedded_pipeline(tmp_path: Path) -> None:
    py = sys.executable
    cmd = (
        f"{py} -c \"print('hello_pipe')\" | "
        f'{py} -c "import sys; print(sys.stdin.read().upper().strip())" && '
        f"{py} -c \"print('AFTER_PIPE')\""
    )
    res = run_subprocess_command(
        cmd, cwd=str(tmp_path), timeout_seconds=15.0, max_output_chars=4000
    )
    assert res.exit_code == 0
    assert "HELLO_PIPE" in res.stdout_tail
    assert "AFTER_PIPE" in res.stdout_tail


def test_detect_tsserver_path_prefers_workspace_then_sibling(tmp_path: Path) -> None:
    ws_lib = tmp_path / "node_modules" / "typescript" / "lib"
    ws_lib.mkdir(parents=True)
    (ws_lib / "tsserver.js").write_text("// ts\n", encoding="utf-8")
    client = LSPClient(
        ["node", "typescript-language-server/lib/cli.mjs", "--stdio"], root_path=tmp_path
    )
    assert client._detect_tsserver_path() == str(ws_lib)

    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    fake_global = tmp_path / "global_nm" / "node_modules"
    ts_server_cli = fake_global / "typescript-language-server" / "lib" / "cli.mjs"
    ts_server_cli.parent.mkdir(parents=True)
    ts_server_cli.write_text("", encoding="utf-8")
    global_ts_lib = fake_global / "typescript" / "lib"
    global_ts_lib.mkdir(parents=True)
    (global_ts_lib / "tsserver.js").write_text("", encoding="utf-8")
    client2 = LSPClient(["node", str(ts_server_cli), "--stdio"], root_path=ws2)
    assert client2._detect_tsserver_path() == str(global_ts_lib)


def test_win_restricted_sandbox_blocks_medium_il_write(tmp_path: Path) -> None:
    sb = WindowsRestrictedSandbox(tmp_path)
    if sys.platform != "win32":
        assert sb.is_available() is False
        with pytest.raises(ForgeError):
            sb.run("echo hi")
        return

    assert sb.is_available() is True
    # Reading stdout and running Python must succeed under Low Integrity.
    read_res = sb.run(f'"{sys.executable}" -c "print(\'LOW_IL_OK\')"', timeout_seconds=15.0)
    assert read_res.exit_code == 0, read_res.stderr_tail
    assert "LOW_IL_OK" in read_res.stdout_tail

    # Writing to a medium-integrity file in tmp_path must be kernel-denied by Windows MIC.
    target = tmp_path / "should_be_blocked.txt"
    py_script = f"import pathlib; pathlib.Path({str(target)!r}).write_text('blocked')"
    write_res = sb.run(f'"{sys.executable}" -c "{py_script}"', timeout_seconds=15.0)
    assert write_res.exit_code != 0
    assert not target.exists()
    assert "PermissionError" in write_res.stderr_tail or "Access is denied" in write_res.stderr_tail

    # Workdir escape must be rejected before spawning any process.
    with pytest.raises(ForgeError, match="escapes repo root"):
        sb.run("echo hi", workdir_rel=f"..{os.sep}outside")


def test_planner_fallback_extracts_clean_summary_from_truncated_json() -> None:
    from forge.agent.planner import _extract_fallback_plan

    truncated = (
        '{\n  "action": "tool_calls",\n'
        '  "summary": "Running pytest on tests/unit/test_redact.py.",\n'
        '  "plan": ["Execute pytest"],\n  "tool_calls": [{"name": "run_command"'
    )
    act = _extract_fallback_plan(truncated)
    assert act.action == "plan"
    assert act.summary == "Running pytest on tests/unit/test_redact.py."
    assert act.plan == ["Running pytest on tests/unit/test_redact.py."]
    assert "{" not in act.plan[0]

    wrong_action = '{"action": "tool_calls", "summary": "Inspect auth", "plan": ["Read auth.py"]}'
    act2 = _extract_fallback_plan(wrong_action)
    assert act2.summary == "Inspect auth"
    assert act2.plan == ["Read auth.py"]
