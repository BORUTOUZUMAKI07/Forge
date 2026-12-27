"""Unit and CLI tests for Forge v5 parity layers."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.config import ForgeConfig, load_config
from forge.errors import ConfigError
from forge.events import (
    ApprovalNeededEvent,
    ModelDeltaEvent,
    StateTransitionEvent,
    ToolCallRequestedEvent,
    ToolResultEvent,
    VerdictEvent,
    VerifierEvent,
)
from forge.gateway.anthropic import AnthropicProvider
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.gateway.capabilities import PROVIDER_CAPABILITIES, get_capabilities
from forge.gateway.native_tools import format_tool_result_message
from forge.gateway.openai import OpenAIProvider
from forge.gateway.router import ModelGateway
from forge.mcp.config import load_mcp_config
from forge.safety.approvals import ApprovalManager
from forge.safety.permissions import PermissionEngine
from forge.safety.workspace import WorkspaceJail
from forge.store.db import ForgeStore
from forge.store.traces import TraceWriter
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.tools.workspace_tools import AskUserTool, GlobFilesTool, TodoTool
from forge.types import Message, RunMode

runner = CliRunner()


def _make_tool_ctx(repo_root: Path, *, interactive: bool = False) -> ToolContext:
    cfg = ForgeConfig(forge_mode=RunMode.EDIT)
    return ToolContext(
        jail=WorkspaceJail(repo_root),
        config=cfg,
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=interactive),
    )


def test_events_serialization_and_schema_version() -> None:
    events = [
        ModelDeltaEvent(session_id="s1", delta="hi"),
        ToolCallRequestedEvent(session_id="s1", tool_name="read_file", args={"path": "a.py"}),
        ToolResultEvent(session_id="s1", tool_name="read_file", ok=True, duration_ms=5),
        ApprovalNeededEvent(
            session_id="s1",
            action="shell",
            resource="pip install x",
            rule_source="builtin:policy",
            reason="needs approval",
        ),
        VerifierEvent(session_id="s1", status="VERIFIED_PASS", reason="ok"),
        StateTransitionEvent(session_id="s1", from_state="INTAKE", to_state="CONTEXT"),
        VerdictEvent(session_id="s1", status="VERIFIED_PASS", reason="ok", exit_code=0),
    ]
    for ev in events:
        data = json.loads(ev.model_dump_json())
        assert data["schema_version"] == "1.0"
        assert data["session_id"] == "s1"
        assert data["type"]


def test_capabilities_matrix_all_providers_and_unknown() -> None:
    expected = {"openai", "anthropic", "groq", "openrouter", "gemini", "ollama"}
    assert set(PROVIDER_CAPABILITIES.keys()) == expected
    assert get_capabilities("openai").supports_tools is True
    assert get_capabilities("anthropic").supports_tools is True
    assert get_capabilities("groq").supports_tools is True
    assert get_capabilities("openrouter").supports_tools is True
    assert get_capabilities("gemini").supports_tools is True
    assert get_capabilities("ollama").supports_tools is True

    unknown = get_capabilities("custom-llm")
    assert unknown.supports_tools is False
    assert unknown.supports_stream is False
    assert unknown.supports_vision is False


def test_permission_engine_precedence_and_persistence(tmp_path: Path) -> None:
    rules_path = tmp_path / ".forge" / "permissions.json"
    engine = PermissionEngine(project_rules_path=rules_path)

    # Builtin deny > ask > allow
    assert engine.evaluate("read", ".env").effect == "deny"
    assert engine.evaluate("read", ".env.local").effect == "deny"
    # Exact allow overrides .env.* glob
    assert engine.evaluate("read", ".env.example").effect == "allow"
    assert engine.evaluate("write", ".git/config").effect == "deny"
    assert engine.evaluate("edit", ".forge/state.db").effect == "deny"
    assert engine.evaluate("mcp", "github:create_issue").effect == "ask"

    # Session remember
    engine.remember_for_session("mcp", "github:list_issues")
    d = engine.evaluate("mcp", "github:list_issues")
    assert d.effect == "allow"
    assert d.rule_source == "session:remembered"

    # Project remember persists atomically
    engine.remember_in_project("mcp", "local:*", reason="trusted local server")
    assert rules_path.is_file()
    reloaded = PermissionEngine(project_rules_path=rules_path)
    d2 = reloaded.evaluate("mcp", "local:ping")
    assert d2.effect == "allow"
    assert "permissions.json" in d2.rule_source


def test_load_mcp_config_valid_disabled_and_invalid(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert load_mcp_config(missing) == []

    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "enabled_srv": {
                        "command": "python",
                        "args": ["srv.py"],
                        "cwd": ".",
                        "timeout_seconds": 10,
                    },
                    "disabled_srv": {
                        "command": ["node", "off.js"],
                        "enabled": False,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    servers = load_mcp_config(cfg_file)
    assert len(servers) == 1
    assert servers[0].name == "enabled_srv"
    assert servers[0].command == ["python", "srv.py"]

    cfg_file.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_mcp_config(cfg_file)


def test_extra_tools_registered_and_functional(tmp_path: Path) -> None:
    reg = build_default_registry()
    for tool_name in ("glob_files", "todo_state", "ask_user"):
        assert reg.get(tool_name) is not None

    # Create files with distinct mtimes plus a sensitive .env
    old_file = tmp_path / "old.py"
    new_file = tmp_path / "new.py"
    env_file = tmp_path / ".env"
    old_file.write_text("x = 1\n", encoding="utf-8")
    new_file.write_text("y = 2\n", encoding="utf-8")
    env_file.write_text("SECRET=should_not_appear\n", encoding="utf-8")
    now = time.time()
    os.utime(old_file, (now - 100, now - 100))
    os.utime(new_file, (now, now))

    ctx = _make_tool_ctx(tmp_path, interactive=False)
    glob_res = GlobFilesTool().run(ctx, {"pattern": "*.py"})
    assert glob_res.ok is True
    assert glob_res.data is not None
    assert glob_res.data["files"] == ["new.py", "old.py"]

    # Sensitive file excluded even with wildcard
    all_res = GlobFilesTool().run(ctx, {"pattern": "*"})
    assert all_res.ok is True
    assert all_res.data is not None
    assert ".env" not in all_res.data["files"]

    # Todo write + read persistence
    todo = TodoTool()
    empty_res = todo.run(ctx, {"op": "read"})
    assert empty_res.ok is True
    assert empty_res.data == {"items": []}

    write_res = todo.run(
        ctx,
        {
            "op": "write",
            "items": [{"title": "Run tests", "status": "in_progress"}],
        },
    )
    assert write_res.ok is True
    read_res = todo.run(ctx, {"op": "read"})
    assert read_res.ok is True
    assert read_res.data is not None
    assert read_res.data["items"][0]["title"] == "Run tests"

    # AskUser non-interactive returns clear error
    ask_res = AskUserTool().run(ctx, {"question": "Proceed?"})
    assert ask_res.ok is False
    assert ask_res.error is not None
    assert "interactive" in ask_res.error.lower()


def test_complete_with_tools_openai_and_anthropic_mocked() -> None:
    tool_specs = [
        {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }
    ]
    captured: list[dict[str, Any]] = []

    def openai_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path": "app.py"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "model": "claude-3-5-sonnet-latest",
                "content": [
                    {"type": "text", "text": "Inspecting file."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "read_file",
                        "input": {"path": "main.py"},
                    },
                ],
                "usage": {"input_tokens": 15, "output_tokens": 12},
            },
        )

    openai_prov = OpenAIProvider(
        api_key="test-key-openai",
        client=httpx.Client(transport=httpx.MockTransport(openai_handler)),
    )
    anth_prov = AnthropicProvider(
        api_key="test-key-anth",
        client=httpx.Client(transport=httpx.MockTransport(anthropic_handler)),
    )

    budget = BudgetGuard(
        "test-session", BudgetLimits.from_config(ForgeConfig(max_tokens_per_run=1000))
    )
    gw = ModelGateway(
        {"openai": openai_prov, "anthropic": anth_prov},
        provider_order=("openai", "anthropic"),
        budget_guard=budget,
    )
    resp, calls = gw.complete_with_tools([Message(role="user", content="Read app.py")], tool_specs)
    assert resp.provider == "openai"
    assert resp.total_tokens == 30
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "app.py"}
    assert captured[0]["tools"][0]["type"] == "function"
    assert budget.snapshot().total_tokens == 30

    gw2 = ModelGateway(
        {"anthropic": anth_prov},
        provider_order=("anthropic",),
    )
    resp2, calls2 = gw2.complete_with_tools(
        [Message(role="user", content="Read main.py")], tool_specs
    )
    assert resp2.provider == "anthropic"
    assert resp2.text == "Inspecting file."
    assert len(calls2) == 1
    assert calls2[0].name == "read_file"
    assert calls2[0].arguments == {"path": "main.py"}
    assert captured[1]["tools"][0]["input_schema"]["type"] == "object"

    oai_msg = format_tool_result_message(
        "openai", tool_call_id="call_1", tool_name="read_file", result_payload={"ok": True}
    )
    assert oai_msg["role"] == "tool"
    anth_msg = format_tool_result_message(
        "anthropic", tool_call_id="toolu_1", tool_name="read_file", result_payload={"ok": True}
    )
    assert anth_msg["content"][0]["type"] == "tool_result"


def test_forge_toml_precedence_and_secret_ignore(tmp_path: Path) -> None:
    toml_path = tmp_path / "forge.toml"
    toml_path.write_text(
        "[forge]\n"
        "max_steps = 12\n"
        "max_repairs = 5\n"
        'forge_mode = "auto"\n'
        'openai_api_key = "should-be-ignored"\n',
        encoding="utf-8",
    )
    cfg = load_config(
        env={"MAX_STEPS": "25"},
        env_file=tmp_path / ".env.missing",
        repo_root=tmp_path,
    )
    assert cfg.max_steps == 25  # env overrides forge.toml
    assert cfg.max_repairs == 5  # loaded from forge.toml
    assert cfg.forge_mode == RunMode.EDIT  # untrusted forge.toml cannot escalate to auto mode
    assert cfg.openai_api_key is None  # secrets never loaded from forge.toml


def test_cli_mcp_list_export_exec_and_review(tmp_path: Path) -> None:
    # 1. forge mcp list --json
    mcp_dir = tmp_path / ".forge"
    mcp_dir.mkdir(parents=True)
    (mcp_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"demo": {"command": ["python", "-m", "demo_srv"]}}}),
        encoding="utf-8",
    )
    mcp_res = runner.invoke(app, ["mcp", "list", "--repo", str(tmp_path), "--json"])
    assert mcp_res.exit_code == 0, mcp_res.stdout
    mcp_payload = json.loads(mcp_res.stdout)
    assert mcp_payload["servers"][0]["name"] == "demo"

    # 2. forge export <session_id>
    db_path = mcp_dir / "state.db"
    with ForgeStore(db_path) as store:
        sess = store.create_session(
            repo_root=str(tmp_path),
            task="Sample task",
            mode="edit",
            model="m1",
            fast_model="m1",
            verify_command="pytest",
        )
        sid = sess.id
    trace = TraceWriter(mcp_dir / "traces", sid)
    trace.write("state_transition", {"to": "DONE"})

    out_bundle = tmp_path / "bundle.json"
    exp_res = runner.invoke(
        app, ["export", sid, "--repo", str(tmp_path), "--output", str(out_bundle)]
    )
    assert exp_res.exit_code == 0, exp_res.stdout
    bundle = json.loads(out_bundle.read_text(encoding="utf-8"))
    assert bundle["schema_version"] == "1.0"
    assert bundle["session"]["id"] == sid
    assert len(bundle["trace_events"]) == 1

    import re

    # 3. forge exec --help and forge review on clean git repo
    exec_help = runner.invoke(app, ["exec", "--help"])
    plain_exec_help = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", exec_help.stdout)
    assert exec_help.exit_code == 0
    assert "--json" in plain_exec_help

    safe_dir = str(tmp_path).replace("\\", "/")
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "init"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    rev_res = runner.invoke(app, ["review", "--repo", str(tmp_path), "--json"])
    assert rev_res.exit_code == 0, rev_res.stdout
    rev_data = json.loads(rev_res.stdout)
    assert rev_data["status"] == "clean"
