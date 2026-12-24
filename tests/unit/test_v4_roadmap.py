"""Tests for native tool schemas, Docker sandbox, MCP client, LSP framing, subagents, and Textual adapter."""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from forge.agent.subagent import SubagentSpec, run_subagent
from forge.config import ForgeConfig
from forge.errors import ConfigError
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.gateway.tools import (
    parse_anthropic_tool_calls,
    parse_openai_tool_calls,
    to_anthropic_tools,
    to_openai_tools,
)
from forge.lsp.client import encode_lsp_message, get_symbols_with_fallback, read_lsp_message
from forge.mcp.client import MCPStdioClient
from forge.sandbox.container import DockerSandbox
from forge.types import Message, ModelResponse, RunMode, VerdictStatus
from forge.ui.app import is_textual_available, launch_textual_app


def test_native_tool_schema_conversions_and_parsing() -> None:
    specs = [
        {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]
    oa = to_openai_tools(specs)
    assert oa[0]["type"] == "function"
    assert oa[0]["function"]["name"] == "read_file"

    ant = to_anthropic_tools(specs)
    assert ant[0]["name"] == "read_file"
    assert "input_schema" in ant[0]

    oa_resp = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "a.py"}),
                            },
                        }
                    ]
                }
            }
        ]
    }
    parsed_oa = parse_openai_tool_calls(oa_resp)
    assert len(parsed_oa) == 1
    assert parsed_oa[0].name == "read_file"
    assert parsed_oa[0].arguments == {"path": "a.py"}

    ant_resp = {
        "content": [
            {"type": "text", "text": "reading"},
            {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {"path": "b.py"}},
        ]
    }
    parsed_ant = parse_anthropic_tool_calls(ant_resp)
    assert len(parsed_ant) == 1
    assert parsed_ant[0].id == "tu_1"
    assert parsed_ant[0].arguments == {"path": "b.py"}


def test_docker_sandbox_builds_hardened_command(tmp_path: Path) -> None:
    sb = DockerSandbox(tmp_path, image="python:3.12-slim", network_enabled=False)
    argv = sb.build_command("pytest -q", workdir_rel="src")
    assert argv[0] == "docker"
    assert "--network" in argv and "none" in argv
    assert "--read-only" in argv
    assert "--cap-drop" in argv and "ALL" in argv
    assert "no-new-privileges" in argv
    assert "/workspace/src" in argv


def test_mcp_stdio_client_handshake_and_tool_call() -> None:
    server_script = (
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' not in msg: continue\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}}\n"
        "    elif m == 'tools/list':\n"
        "        res = {'tools': [{'name': 'echo', 'description': 'Echo back'}]}\n"
        "    elif m == 'tools/call':\n"
        "        res = {'echoed': msg['params']['arguments'], 'secret': 'sk-test-1234567890abcdef'}\n"
        "    else:\n"
        "        res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    with MCPStdioClient([sys.executable, "-c", server_script]) as client:
        tools = client.list_tools()
        assert len(tools) == 1
        assert tools[0]["name"] == "echo"
        called = client.call_tool("echo", {"msg": "hi"})
        assert called["echoed"] == {"msg": "hi"}
        assert "sk-test-1234567890abcdef" not in str(called)  # automatically redacted


def test_lsp_framing_and_ast_fallback(tmp_path: Path) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    raw = encode_lsp_message(msg)
    decoded = read_lsp_message(io.BytesIO(raw))
    assert decoded == msg

    (tmp_path / "mod.py").write_text("def alpha(x: int) -> int:\n    return x\n", encoding="utf-8")
    sym = get_symbols_with_fallback(tmp_path, "mod.py")
    assert sym["engine"] == "ast"
    assert sym["symbols"][0]["name"] == "alpha"


class _PlanOnlyProv(ModelProvider):
    name = "plan_mock"
    default_model = "m"
    fast_model = "m"

    def is_configured(self) -> bool:
        return True

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        del messages, model, temperature, max_tokens, timeout_seconds
        return ModelResponse(
            text=json.dumps({"action": "plan", "summary": "sub-plan", "plan": ["step 1"]}),
            provider=self.name,
            model="m",
            total_tokens=20,
        )


def test_subagent_runs_with_bounded_budget(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    parent_cfg = ForgeConfig(max_steps=40, max_repairs=3, max_tokens_per_run=100_000)
    gw = ModelGateway({"plan_mock": _PlanOnlyProv()}, provider_order=("plan_mock",))
    verdict = run_subagent(
        parent_config=parent_cfg,
        repo_root=tmp_path,
        spec=SubagentSpec(
            role="Codebase Researcher",
            task="Outline app.py",
            mode=RunMode.ASK,
            plan_only=True,
            max_steps=6,
            max_tokens=5000,
        ),
        gateway=gw,
    )
    assert verdict.status == VerdictStatus.UNVERIFIED
    assert verdict.steps_used <= 6


def test_textual_adapter_fails_cleanly_when_not_installed(tmp_path: Path) -> None:
    if is_textual_available():
        pytest.skip("textual is installed in this environment")
    with pytest.raises(ConfigError) as exc_info:
        launch_textual_app(config=ForgeConfig(), repo_root=tmp_path)
    assert "textual" in str(exc_info.value).lower()


def test_live_wiring_of_mcp_docker_subagent_and_router_tools(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from forge.cli import app
    from forge.mcp.adapter import mount_mcp_tools
    from forge.safety.approvals import ApprovalManager
    from forge.safety.workspace import WorkspaceJail
    from forge.tools.base import ToolContext
    from forge.tools.registry import build_default_registry
    from forge.tools.shell import RunCommandTool
    from forge.tools.subagent_tool import DelegateSubagentTool
    from forge.types import CommandExecution

    # 1. MCP tools mount directly into ToolRegistry
    server_script = (
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' not in msg: continue\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize': res = {'protocolVersion': '2024-11-05', 'capabilities': {}}\n"
        "    elif m == 'tools/list': res = {'tools': [{'name': 'ping', 'description': 'Pong'}]}\n"
        "    elif m == 'tools/call': res = {'pong': True, 'args': msg['params']['arguments']}\n"
        "    else: res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    registry = build_default_registry(include_web=False)
    assert "delegate_subagent" in registry.names()
    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.AUTO,
        approvals=ApprovalManager(interactive=False),
    )
    with MCPStdioClient([sys.executable, "-c", server_script]) as client:
        mounted = mount_mcp_tools(registry, client)
        assert mounted == ["mcp_ping"]
        res = registry.invoke("mcp_ping", ctx, {"v": 1})
        assert res.ok
        assert isinstance(res.data, dict) and res.data["pong"] is True

    # 2. Subagent recursion guard blocks nested calls
    nested_ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.AUTO,
        approvals=ApprovalManager(interactive=False),
        in_subagent=True,
    )
    nested_res = DelegateSubagentTool().run(nested_ctx, {"role": "r", "task": "t"})
    assert not nested_res.ok
    assert "recursion" in (nested_res.error or "").lower()

    # 3. RunCommandTool delegates to docker_sandbox when provided
    class _FakeDocker:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def run(
            self,
            shell_cmd: str,
            *,
            workdir_rel: str = ".",
            timeout_seconds: float = 120.0,
            max_output_chars: int = 20_000,
        ) -> CommandExecution:
            del workdir_rel, timeout_seconds, max_output_chars
            self.seen.append(shell_cmd)
            return CommandExecution(
                command=shell_cmd,
                cwd="docker:test:/workspace",
                exit_code=0,
                stdout_tail="sandboxed-ok",
                stderr_tail="",
                combined_tail="sandboxed-ok",
                duration_ms=3,
            )

    fake_docker = _FakeDocker()
    docker_ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.AUTO,
        approvals=ApprovalManager(interactive=False),
        docker_sandbox=fake_docker,
    )
    shell_res = RunCommandTool().run(docker_ctx, {"cmd": "pytest -q"})
    assert shell_res.ok
    assert fake_docker.seen == ["pytest -q"]

    # 4. Router exposes native tool schema helpers
    oa_tools = ModelGateway.native_tools_for("openai", registry.specs(include_web=False))
    ant_tools = ModelGateway.native_tools_for("anthropic", registry.specs(include_web=False))
    assert any(t["function"]["name"] == "read_file" for t in oa_tools)
    assert any(t["name"] == "read_file" for t in ant_tools)

    # 5. CLI flags exposed cleanly
    import re

    ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    cli = CliRunner()
    run_help = cli.invoke(app, ["run", "--help"])
    plain_run_help = ansi_re.sub("", run_help.output)
    assert "--sandbox" in plain_run_help
    assert "--mcp-cmd" in plain_run_help
    tui_help = cli.invoke(app, ["tui", "--help"])
    plain_tui_help = ansi_re.sub("", tui_help.output)
    assert "--fullscreen" in plain_tui_help
