"""Wave 6 final audit polish regression tests."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from typer.testing import CliRunner

from forge.agent.loop import AgentRunner
from forge.cli import app
from forge.config import ForgeConfig
from forge.errors import ConfigError
from forge.gateway.groq import GroqProvider
from forge.gateway.openrouter import OpenRouterProvider
from forge.gateway.router import ModelGateway
from forge.mcp.config import load_mcp_config
from forge.safety.workspace import WorkspaceJail
from forge.sandbox.container import DockerSandbox, _run_bounded_command
from forge.store.db import ForgeStore
from forge.tools.base import ToolContext
from forge.tools.search import _search_with_rg
from forge.tools.shell import build_sanitized_env
from forge.tools.symbols import GetDiagnosticsTool
from forge.types import ModelResponse, RunMode


def test_model_gateway_close_closes_all_providers() -> None:
    p1 = MagicMock()
    p1.name = "groq"
    p2 = MagicMock()
    p2.name = "openrouter"
    gw = ModelGateway({"groq": p1, "openrouter": p2}, provider_order=("groq", "openrouter"))
    gw.close()
    p1.close.assert_called_once()
    p2.close.assert_called_once()


def test_agent_runner_close_closes_owned_gateway_and_lsp(tmp_path: Path) -> None:
    cfg = ForgeConfig()
    runner = AgentRunner(config=cfg, repo_root=tmp_path)
    fake_gw = MagicMock()
    fake_lsp = MagicMock()
    runner._owned_gateway = fake_gw
    runner._lsp_manager = fake_lsp
    runner.close()
    fake_gw.close.assert_called_once()
    fake_lsp.close.assert_called_once()
    assert runner._owned_gateway is None
    assert runner._lsp_manager is None


def test_store_prune_removes_trace_files_and_rowid_tiebreaker(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    with ForgeStore(db_path) as store:
        s1 = store.create_session(repo_root=str(tmp_path), task="t1", mode="edit", status="DONE")
        s2 = store.create_session(repo_root=str(tmp_path), task="t2", mode="edit", status="DONE")
        s3 = store.create_session(repo_root=str(tmp_path), task="t3", mode="edit", status="DONE")
        # Force identical timestamps to verify rowid DESC tiebreaker keeps s3/s2.
        store._conn.execute("UPDATE sessions SET updated_at = '2026-01-01T00:00:00+00:00'")
        store._conn.commit()
        for sid in (s1.id, s2.id, s3.id):
            (trace_dir / f"{sid}.jsonl").write_text("{}\n", encoding="utf-8")
            (trace_dir / f"{sid}.jsonl.1").write_text("{}\n", encoding="utf-8")

        listed = store.list_sessions(limit=10)
        assert [r.id for r in listed] == [s3.id, s2.id, s1.id]

        removed = store.prune_old_sessions(keep_latest=2, trace_dir=trace_dir)
        assert removed == [s1.id]
        assert not (trace_dir / f"{s1.id}.jsonl").exists()
        assert not (trace_dir / f"{s1.id}.jsonl.1").exists()
        assert (trace_dir / f"{s2.id}.jsonl").exists()
        assert (trace_dir / f"{s3.id}.jsonl").exists()


def test_store_record_step_rolls_back_on_error(tmp_path: Path) -> None:
    import sqlite3

    with ForgeStore(tmp_path / "state.db") as store:
        s = store.create_session(repo_root=str(tmp_path), task="t", mode="edit")
        # Force the second statement inside record_step() (UPDATE sessions) to abort.
        store._conn.execute(
            """
            CREATE TRIGGER fail_session_update
            BEFORE UPDATE ON sessions
            BEGIN
                SELECT RAISE(ABORT, 'simulated failure');
            END
            """
        )
        store._conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            store.record_step(
                session_id=s.id,
                idx=1,
                state="PLAN",
                input_data={"ok": True},
            )
        steps = store._conn.execute(
            "SELECT COUNT(*) AS n FROM steps WHERE session_id = ?", (s.id,)
        ).fetchone()
        assert int(steps["n"]) == 0


def test_build_sanitized_env_finds_repo_root_venv_from_subdir(tmp_path: Path) -> None:
    venv_bin = tmp_path / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    venv_bin.mkdir(parents=True)
    subdir = tmp_path / "src" / "pkg" / "nested"
    subdir.mkdir(parents=True)
    env = build_sanitized_env(cwd=subdir)
    assert Path(env["VIRTUAL_ENV"]).resolve() == (tmp_path / ".venv").resolve()
    path_head = env["PATH"].split(os.pathsep)[0]
    assert Path(path_head).resolve() == venv_bin.resolve()


def test_search_with_rg_stops_globally_at_max_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_lines = "".join(f"file_{i}.py:{i}:1:match_{i}\n" for i in range(1, 20))
    terminated: list[bool] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = io.StringIO(fake_lines)
            self.stderr = io.StringIO("")
            self.returncode: int | None = None

        def terminate(self) -> None:
            terminated.append(True)
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def poll(self) -> int | None:
            return self.returncode

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _FakeProc())
    matches, truncated = _search_with_rg(
        rg_bin="rg",
        pattern="match",
        search_root=tmp_path,
        repo_root=tmp_path,
        glob=None,
        max_results=3,
        case_sensitive=True,
        timeout=5.0,
    )
    assert len(matches) == 3
    assert truncated is True
    assert terminated == [True]


def test_get_diagnostics_tool_reuses_session_lsp_manager(tmp_path: Path) -> None:
    sample = tmp_path / "app.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    fake_report = MagicMock()
    fake_report.model_dump.return_value = {"engine": "ast_degraded", "diagnostics": []}
    fake_mgr = MagicMock()
    fake_mgr.get_diagnostics.return_value = fake_report

    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        lsp_manager=fake_mgr,
    )
    tool = GetDiagnosticsTool()
    res = tool.run(ctx, {"path": "app.py"})
    assert res.ok is True
    fake_mgr.get_diagnostics.assert_called_once_with("app.py")
    fake_mgr.close.assert_not_called()


def test_run_bounded_command_caps_retained_output() -> None:
    code = "import sys; sys.stdout.write('A' * 200000 + 'TAIL_END')"
    exit_code, stdout, stderr, timed_out = _run_bounded_command(
        [sys.executable, "-c", code],
        timeout_seconds=10.0,
        max_output_chars=1000,
    )
    assert exit_code == 0
    assert timed_out is False
    assert stderr == ""
    assert stdout.endswith("TAIL_END")
    assert len(stdout) <= 16384


def test_docker_sandbox_is_available_caches_result(monkeypatch: pytest.MonkeyPatch) -> None:
    import forge.sandbox.container as container_mod

    container_mod._DOCKER_AVAIL_CACHE = None
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None
    )
    calls = 0

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(args[0], 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert DockerSandbox.is_available() is True
    assert DockerSandbox.is_available() is True
    assert calls == 1
    container_mod._DOCKER_AVAIL_CACHE = None


def test_load_mcp_config_rejects_sensitive_env_allowlist(tmp_path: Path) -> None:
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv": {
                        "command": ["python", "srv.py"],
                        "env_allowlist": ["MY_SAFE_FLAG", "OPENAI_API_KEY"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="sensitive host secret"):
        load_mcp_config(cfg_file)


def test_gateway_resolve_model_colon_and_openrouter_primary() -> None:
    groq = GroqProvider(
        api_key="k1",
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
    )
    openrouter = OpenRouterProvider(
        api_key="k2",
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
    )
    gw = ModelGateway(
        {"groq": groq, "openrouter": openrouter},
        provider_order=("openrouter", "groq"),
        default_model="openai/gpt-4o-mini",
    )
    # OpenRouter primary preserves legitimate <vendor>/<model> IDs.
    assert gw._resolve_model(openrouter, None, fast=False, is_primary=True) == "openai/gpt-4o-mini"
    # Fallback provider uses its own default instead of receiving OpenRouter's ID.
    assert gw._resolve_model(groq, None, fast=False, is_primary=False) == groq.default_model
    # Explicit <provider>:<model> targets only that provider.
    assert (
        gw._resolve_model(
            openrouter, "openrouter:anthropic/claude-3.5-sonnet", fast=False, is_primary=False
        )
        == "anthropic/claude-3.5-sonnet"
    )
    assert (
        gw._resolve_model(
            groq, "openrouter:anthropic/claude-3.5-sonnet", fast=False, is_primary=True
        )
        == groq.default_model
    )
    gw.close()


def test_cli_review_closes_gateway_and_escapes_rich_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import forge.cli as cli_mod

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "demo.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    f.write_text("x = 2  # café\n", encoding="utf-8")

    fake_gw = MagicMock()
    fake_gw.complete.return_value = ModelResponse(
        provider="fake",
        model="fake-m",
        text="[bold red]literal bracket[/bold red]",
        total_tokens=12,
    )
    monkeypatch.setattr(cli_mod, "build_gateway", lambda cfg: fake_gw)

    runner = CliRunner()
    result = runner.invoke(app, ["review", "--repo", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "[bold red]literal bracket[/bold red]" in result.output
    fake_gw.close.assert_called_once()


def test_to_gemini_tools_normalizes_nullable_list_types() -> None:
    from forge.gateway.tools import to_gemini_tools
    from forge.tools.registry import build_default_registry

    specs = build_default_registry(include_web=True).specs(include_web=True)
    gemini_tools = to_gemini_tools(specs)
    decls = gemini_tools[0]["functionDeclarations"]

    def _assert_no_list_type(node: Any) -> None:
        if isinstance(node, dict):
            assert not isinstance(node.get("type"), list), f"list type found in {node}"
            assert "default" not in node, f"default found in {node}"
            assert "additionalProperties" not in node
            for v in node.values():
                _assert_no_list_type(v)
        elif isinstance(node, list):
            for item in node:
                _assert_no_list_type(item)

    _assert_no_list_type(decls)
    git_diff_decl = next(d for d in decls if d["name"] == "git_diff")
    assert git_diff_decl["parameters"]["properties"]["path"]["type"] == "string"
    assert git_diff_decl["parameters"]["properties"]["path"]["nullable"] is True
    read_decl = next(d for d in decls if d["name"] == "read_file")
    assert read_decl["parameters"]["properties"]["end_line"]["type"] == "integer"
    assert read_decl["parameters"]["properties"]["end_line"]["nullable"] is True


def test_gemini_preserves_thought_signature_roundtrip() -> None:
    from forge.gateway.gemini import GeminiProvider
    from forge.gateway.native_tools import (
        make_assistant_tool_calls_message,
        make_tool_result_message,
    )
    from forge.gateway.tools import parse_gemini_tool_calls
    from forge.types import Message

    calls = parse_gemini_tool_calls(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "id": "c1",
                                    "name": "read_file",
                                    "args": {"path": "a.py"},
                                },
                                "thoughtSignature": "sig_abc123",
                            }
                        ]
                    }
                }
            ]
        }
    )
    assert len(calls) == 1
    assert calls[0].thought_signature == "sig_abc123"

    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "DONE"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 7,
                },
            },
        )

    prov = GeminiProvider(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    msgs = [
        Message(role="user", content="read a.py"),
        make_assistant_tool_calls_message("", calls),
        make_tool_result_message(
            tool_call_id="c1", tool_name="read_file", result_payload={"ok": True}
        ),
    ]
    resp, _ = prov.complete_with_tools(msgs, [])
    assert resp.text == "DONE"
    model_parts = seen_payloads[0]["contents"][1]["parts"]
    assert model_parts[0]["thoughtSignature"] == "sig_abc123"
    prov.close()


def test_native_edit_empty_response_appends_reminder_and_recovers(tmp_path: Path) -> None:
    from forge.types import Message, VerdictStatus
    from forge.verify.runner import Verifier

    seen_calls: list[list[Message]] = []

    class _FakeGW:
        def __init__(self) -> None:
            self.budget_guard: Any = None
            self.edit_calls = 0

        def has_tool_capable_provider(self) -> bool:
            return True

        def configured_providers(self) -> list[str]:
            return ["fake"]

        def count_tokens(self, text: str, model: str = "") -> int:
            return len(text) // 4

        def complete(self, messages: Any, **kwargs: Any) -> ModelResponse:
            return ModelResponse(
                provider="fake",
                model="fake-m",
                text='{"action": "plan", "summary": "verify repo", "plan": ["Verify"], "verify_command": "pytest -q"}',
                total_tokens=10,
            )

        def complete_stream(self, messages: Any, **kwargs: Any) -> ModelResponse:
            return self.complete(messages, **kwargs)

        def complete_with_tools(
            self, messages: list[Message], tool_specs: Any, **kwargs: Any
        ) -> tuple[ModelResponse, list[Any]]:
            seen_calls.append(list(messages))
            self.edit_calls += 1
            if self.edit_calls == 1:
                return (
                    ModelResponse(provider="fake", model="fake-m", text="", total_tokens=10),
                    [],
                )
            return (
                ModelResponse(
                    provider="fake",
                    model="fake-m",
                    text='{"action": "verify", "summary": "run verification"}',
                    total_tokens=10,
                ),
                [],
            )

        def close(self) -> None:
            pass

    class _PassVerifier(Verifier):
        def run(self, repo_root: Path, **kwargs: Any) -> Any:
            from forge.types import CommandExecution, VerificationCheck, VerificationResult

            return VerificationResult(
                status=VerdictStatus.VERIFIED_PASS,
                reason="ok",
                checks=[
                    VerificationCheck(
                        command="pytest -q",
                        passed=True,
                        exit_code=0,
                        duration_ms=1,
                        output_tail="1 passed",
                        execution=CommandExecution(
                            command="pytest -q",
                            cwd=str(repo_root),
                            exit_code=0,
                            stdout_tail="1 passed",
                            stderr_tail="",
                            combined_tail="1 passed",
                            duration_ms=1,
                        ),
                    )
                ],
            )

    gw = _FakeGW()
    runner = AgentRunner(
        config=ForgeConfig(use_native_tools=True, max_steps=10),
        repo_root=tmp_path,
        gateway=gw,  # type: ignore[arg-type]
        verifier=_PassVerifier(),
    )
    try:
        verdict = runner.run("check repo", mode=RunMode.EDIT, verify_command="pytest -q")
    finally:
        runner.close()

    assert verdict.status == VerdictStatus.VERIFIED_PASS, verdict.reason
    assert len(seen_calls) == 2
    assert "empty and included no tool calls" in seen_calls[1][-1].content
