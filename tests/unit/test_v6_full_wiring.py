"""Integration and unit tests verifying v6 runtime wiring across all Forge layers."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from forge.agent.executor import ActionExecutor
from forge.agent.loop import AgentRunner
from forge.agent.rollback import RollbackManager
from forge.agent.subagent import (
    SubagentSpec,
    filter_registry_for_role,
    run_subagents_parallel,
)
from forge.cli import app
from forge.config import ForgeConfig
from forge.context.assembler import ContextAssembler
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.gateway.tools import ToolCall
from forge.lsp.manager import LSPManager
from forge.mcp.config import MCPServerConfig
from forge.mcp.manager import MCPManager, remove_mcp_server, save_mcp_server
from forge.safety.approvals import ApprovalManager
from forge.safety.permissions import PermissionEngine, PermissionRule
from forge.safety.workspace import WorkspaceJail
from forge.store.audit import AuditLog
from forge.store.db import ForgeStore
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.types import AgentAction, Message, ModelResponse, RunMode, VerdictStatus
from forge.ui.app import ApprovalRequest, TUISessionController

runner = CliRunner()


class _NativeToolMockProvider(ModelProvider):
    """Mock provider that implements native `complete_with_tools` for end-to-end loop tests."""

    name = "openai"
    default_model = "gpt-4o-mini"
    fast_model = "gpt-4o-mini"

    def __init__(self, tool_turns: list[list[ToolCall]]) -> None:
        super().__init__()
        self._tool_turns = list(tool_turns)
        self.tool_call_invocations = 0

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
            text=json.dumps(
                {
                    "action": "plan",
                    "summary": "Fix add function",
                    "plan": ["Read math_mod.py", "Patch bug", "Verify"],
                }
            ),
            provider=self.name,
            model=self.default_model,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            latency_ms=1,
        )

    def complete_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        del messages, tool_specs, model, temperature, max_tokens, timeout_seconds
        self.tool_call_invocations += 1
        calls = self._tool_turns.pop(0) if self._tool_turns else []
        text = (
            "Executing native tool calls"
            if calls
            else json.dumps({"action": "verify", "summary": "ready to verify"})
        )
        resp = ModelResponse(
            text=text,
            provider=self.name,
            model=self.default_model,
            prompt_tokens=15,
            completion_tokens=10,
            total_tokens=25,
            latency_ms=1,
        )
        return resp, calls


def _init_git_repo(repo: Path) -> None:
    safe_dir = str(repo).replace("\\", "/")
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "config", "user.name", "Forge Test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "add", "."],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe_dir}", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def test_native_tool_calling_wired_into_live_agent_loop(tmp_path: Path) -> None:
    (tmp_path / "math_mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_math.py").write_text(
        "from math_mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _init_git_repo(tmp_path)

    diff = (
        "--- a/math_mod.py\n"
        "+++ b/math_mod.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    mock = _NativeToolMockProvider(
        tool_turns=[
            [ToolCall(id="c1", name="read_file", arguments={"path": "math_mod.py"})],
            [ToolCall(id="c2", name="apply_patch", arguments={"unified_diff": diff})],
        ]
    )
    gw = ModelGateway({"openai": mock}, provider_order=("openai",))
    assert gw.has_tool_capable_provider() is True

    cfg = ForgeConfig(forge_mode=RunMode.EDIT, use_native_tools=True, max_repairs=0)
    agent = AgentRunner(config=cfg, repo_root=tmp_path, gateway=gw)
    try:
        verdict = agent.run(
            "Fix add bug",
            mode=RunMode.EDIT,
            verify_command=f'"{sys.executable}" -m pytest -q',
        )
    finally:
        agent.close()

    assert mock.tool_call_invocations == 3
    assert verdict.status == VerdictStatus.VERIFIED_PASS
    assert "return a + b" in (tmp_path / "math_mod.py").read_text(encoding="utf-8")


def test_permission_engine_enforced_in_action_executor(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top-secret\n", encoding="utf-8")
    jail = WorkspaceJail(tmp_path)
    cfg = ForgeConfig(forge_mode=RunMode.EDIT)
    perms = PermissionEngine(
        extra_rules=[
            PermissionRule(
                action="read",
                pattern="secret.txt",
                effect="deny",
                source="test:deny-secret",
                reason="Blocked by test rule",
            )
        ]
    )
    ctx = ToolContext(
        jail=jail,
        config=cfg,
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=False),
        permissions=perms,
    )
    forge_dir = tmp_path / ".forge"
    with ForgeStore(forge_dir / "state.db") as store:
        sess = store.create_session(
            repo_root=str(tmp_path),
            task="perm test",
            mode="edit",
            model="m",
            fast_model="m",
            verify_command="",
        )
        audit = AuditLog(trace_dir=forge_dir / "traces", session_id=sess.id, store=store)
        events: list[tuple[str, bool, str]] = []
        executor = ActionExecutor(
            registry=build_default_registry(),
            rollback=RollbackManager(jail),
            audit=audit,
            on_tool=lambda name, ok, _ms, detail: events.append((name, ok, detail)),
            on_checkpoint=lambda: None,
        )
        history: list[str] = []
        executor.execute(
            step_id="step-1",
            action=AgentAction(
                action="tool_calls",
                tool_calls=[{"name": "read_file", "args": {"path": "secret.txt"}}],
            ),
            tool_ctx=ctx,
            mode=RunMode.EDIT,
            touched_files=[],
            commands_run=[],
            history_entries=history,
        )
        assert any("DENIED" in h and "test:deny-secret" in h for h in history)
        assert events and events[0][1] is False

        # write_file denied on .env*
        out = executor.execute(
            step_id="step-2",
            action=AgentAction(
                action="write_file",
                file_path=".env",
                file_content="X=1\n",
                overwrite=True,
            ),
            tool_ctx=ctx,
            mode=RunMode.EDIT,
            touched_files=[],
            commands_run=[],
            history_entries=history,
        )
        assert out.kind == "ERROR"
        assert "Permission denied" in out.error
        assert not (tmp_path / ".env").exists()


def test_lsp_manager_ast_degraded_diagnostics_and_tool(tmp_path: Path) -> None:
    bad_py = tmp_path / "broken.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
    good_py = tmp_path / "ok.py"
    good_py.write_text("def ok():\n    return 1\n", encoding="utf-8")

    mgr = LSPManager(tmp_path)
    try:
        bad_report = mgr.get_diagnostics("broken.py")
        good_report = mgr.get_diagnostics("ok.py")
    finally:
        mgr.close()

    assert bad_report.engine in {"lsp", "ast_degraded"}
    assert len(bad_report.diagnostics) >= 1
    assert good_report.engine in {"lsp", "ast_degraded"}

    reg = build_default_registry()
    assert reg.get("get_diagnostics") is not None
    res = reg.invoke(
        "get_diagnostics",
        ToolContext(
            jail=WorkspaceJail(tmp_path),
            config=ForgeConfig(),
            mode=RunMode.ASK,
        ),
        {"path": "broken.py"},
    )
    assert res.ok is True
    assert isinstance(res.data, dict)
    assert len(res.data["diagnostics"]) >= 1


def test_mcp_manager_lifecycle_and_cli(tmp_path: Path) -> None:
    server_script = tmp_path / "tiny_mcp.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'capabilities': {}}}), flush=True)\n"
        "    elif method == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'echo', 'description': 'Echo'}]}}), flush=True)\n"
        "    elif method == 'tools/call':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'ok': True}}), flush=True)\n",
        encoding="utf-8",
    )
    mcp_path = tmp_path / ".forge" / "mcp.json"
    save_mcp_server(
        mcp_path,
        MCPServerConfig(name="tiny", command=[sys.executable, str(server_script)]),
    )
    reg = build_default_registry(include_web=False)
    manager = MCPManager(mcp_path, repo_root=tmp_path)
    try:
        mounted = manager.start_and_mount(reg)
        assert mounted["tiny"]
        assert any("echo" in name for name in mounted["tiny"])
        health = manager.health_check()
        assert health[0]["status"] == "OK"
        assert health[0]["tools_count"] == 1
    finally:
        manager.close()

    # CLI add / health / remove
    add_res = runner.invoke(
        app,
        ["mcp", "add", "cli_srv", sys.executable, str(server_script), "--repo", str(tmp_path)],
    )
    assert add_res.exit_code == 0, add_res.stdout
    health_res = runner.invoke(app, ["mcp", "health", "--repo", str(tmp_path), "--json"])
    assert health_res.exit_code == 0, health_res.stdout
    assert len(json.loads(health_res.stdout)["servers"]) == 2
    rem_res = runner.invoke(app, ["mcp", "remove", "cli_srv", "--repo", str(tmp_path)])
    assert rem_res.exit_code == 0, rem_res.stdout
    assert remove_mcp_server(mcp_path, "missing") is False


def test_subagent_roles_allowlist_and_parallel_execution(tmp_path: Path) -> None:
    explore_reg = filter_registry_for_role("explore")
    assert explore_reg.get("read_file") is not None
    assert explore_reg.get("apply_patch") is None
    assert explore_reg.get("run_command") is None

    test_reg = filter_registry_for_role("test")
    assert test_reg.get("run_command") is not None
    assert test_reg.get("write_file") is None

    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    mock = _NativeToolMockProvider(tool_turns=[])
    gw = ModelGateway({"openai": mock}, provider_order=("openai",))
    cfg = ForgeConfig(forge_mode=RunMode.ASK, use_native_tools=False)
    verdicts = run_subagents_parallel(
        parent_config=cfg,
        repo_root=tmp_path,
        specs=[
            SubagentSpec(role="explore", task="Map repo", plan_only=True),
            SubagentSpec(role="review", task="Review repo", plan_only=True),
        ],
        gateway=gw,
    )
    assert len(verdicts) == 2
    assert all(v.session_id for v in verdicts)
    assert verdicts[0].session_id != verdicts[1].session_id


def test_context_loads_project_memory_and_cli_memory_version(tmp_path: Path) -> None:
    mem_res = runner.invoke(
        app, ["memory", "--repo", str(tmp_path), "--add", "Always run pytest -q"]
    )
    assert mem_res.exit_code == 0, mem_res.stdout
    bundle = ContextAssembler().assemble(tmp_path, "Fix bug")
    assert any(item.source == ".forge/memory.md" for item in bundle.items)
    assert "Always run pytest -q" in bundle.rendered_text

    ver_res = runner.invoke(app, ["version"])
    assert ver_res.exit_code == 0
    assert "forge " in ver_res.stdout


def test_tui_session_controller_slash_and_approvals(tmp_path: Path) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    assert ctrl.handle_slash_command("fix bug") is None
    assert "/mode" in (ctrl.handle_slash_command("/help") or "")
    assert "auto" in (ctrl.handle_slash_command("/mode auto") or "")
    assert ctrl.mode == RunMode.AUTO

    ctrl.push_token("streaming delta")
    ctrl.push_tool("read_file", True, 12, "ok")
    assert len(ctrl.transcript) == 1
    assert "PASS read_file" in ctrl.tool_events[0]

    ctrl.enqueue_approval(
        ApprovalRequest(
            action="mcp",
            resource="tiny:echo",
            rule_source="builtin:mcp-default",
            reason="needs approval",
        )
    )
    msg = ctrl.resolve_approval("allow_project")
    assert "Allowed in project" in msg
    assert ctrl.permissions.evaluate("mcp", "tiny:echo").effect == "allow"
