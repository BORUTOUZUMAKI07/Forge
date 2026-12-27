"""Regression tests for v7 P0/P1 fixes: multi-turn native tool loop, unified permissions, LSP lifecycle, sandbox parity."""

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
from forge.cli import app
from forge.config import ForgeConfig
from forge.gateway.base import ModelProvider
from forge.gateway.native_tools import (
    make_assistant_tool_calls_message,
    make_tool_result_message,
    serialize_anthropic_messages,
    serialize_openai_messages,
)
from forge.gateway.router import ModelGateway
from forge.gateway.tools import ToolCall
from forge.lsp.manager import LSPManager
from forge.safety.approvals import ApprovalManager
from forge.safety.permissions import PermissionEngine, PermissionRule
from forge.safety.workspace import WorkspaceJail
from forge.store.audit import AuditLog
from forge.store.db import ForgeStore
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.tools.workspace_tools import TodoTool
from forge.types import Message, ModelResponse, RunMode, VerdictStatus

runner = CliRunner()


def _init_git(repo: Path) -> None:
    safe_dir = str(repo).replace("\\", "/")
    for args in (
        ["init"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "Forge Test"],
        ["add", "."],
        ["commit", "-m", "init"],
    ):
        subprocess.run(
            ["git", "-c", f"safe.directory={safe_dir}", *args],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )


def test_serialize_openai_and_anthropic_tool_roundtrip_preserves_ids() -> None:
    calls = [ToolCall(id="call_abc", name="read_file", arguments={"path": "a.py"})]
    msgs = [
        Message(role="system", content="Be helpful"),
        Message(role="user", content="Read a.py"),
        make_assistant_tool_calls_message("Reading...", calls),
        make_tool_result_message(
            tool_call_id="call_abc", tool_name="read_file", result_payload={"content": "x = 1"}
        ),
    ]

    oai = serialize_openai_messages(msgs)
    assert oai[2]["role"] == "assistant"
    assert oai[2]["tool_calls"][0]["id"] == "call_abc"
    assert oai[3]["role"] == "tool"
    assert oai[3]["tool_call_id"] == "call_abc"
    assert oai[3]["name"] == "read_file"

    sys_str, anth = serialize_anthropic_messages(msgs)
    assert sys_str == "Be helpful"
    assert anth[1]["role"] == "assistant"
    assert anth[1]["content"][1]["type"] == "tool_use"
    assert anth[1]["content"][1]["id"] == "call_abc"
    assert anth[2]["role"] == "user"
    assert anth[2]["content"][0]["type"] == "tool_result"
    assert anth[2]["content"][0]["tool_use_id"] == "call_abc"


class _MultiTurnNativeMock(ModelProvider):
    name = "openai"
    default_model = "gpt-4o-mini"
    fast_model = "gpt-4o-mini"

    def __init__(self, diff: str) -> None:
        super().__init__()
        self._diff = diff
        self.received_messages: list[list[Message]] = []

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
            text=json.dumps({"action": "plan", "summary": "Fix", "plan": ["read", "patch"]}),
            provider=self.name,
            model=self.default_model,
            total_tokens=10,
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
        del tool_specs, model, temperature, max_tokens, timeout_seconds
        self.received_messages.append(list(messages))
        if len(self.received_messages) == 1:
            return (
                ModelResponse(
                    text="Let me read calc.py",
                    provider=self.name,
                    model=self.default_model,
                    total_tokens=15,
                    latency_ms=1,
                ),
                [ToolCall(id="tc_read_42", name="read_file", arguments={"path": "calc.py"})],
            )
        if len(self.received_messages) == 2:
            return (
                ModelResponse(
                    text="Applying fix",
                    provider=self.name,
                    model=self.default_model,
                    total_tokens=15,
                    latency_ms=1,
                ),
                [
                    ToolCall(
                        id="tc_patch_99", name="apply_patch", arguments={"unified_diff": self._diff}
                    )
                ],
            )
        return (
            ModelResponse(
                text=json.dumps({"action": "verify", "summary": "verify fix"}),
                provider=self.name,
                model=self.default_model,
                total_tokens=10,
                latency_ms=1,
            ),
            [],
        )


def test_agent_loop_sends_native_assistant_and_tool_result_messages_with_ids(
    tmp_path: Path,
) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _init_git(tmp_path)
    diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    mock = _MultiTurnNativeMock(diff)
    gw = ModelGateway({"openai": mock}, provider_order=("openai",))
    agent = AgentRunner(
        config=ForgeConfig(forge_mode=RunMode.EDIT, use_native_tools=True, max_repairs=0),
        repo_root=tmp_path,
        gateway=gw,
    )
    try:
        verdict = agent.run(
            "Fix add", mode=RunMode.EDIT, verify_command=f'"{sys.executable}" -m pytest -q'
        )
    finally:
        agent.close()

    assert verdict.status == VerdictStatus.VERIFIED_PASS
    assert len(mock.received_messages) == 3
    turn2 = mock.received_messages[1]
    assistant_msgs = [m for m in turn2 if m.role == "assistant" and m.tool_calls]
    tool_msgs = [m for m in turn2 if m.role == "tool"]
    assert assistant_msgs and assistant_msgs[0].tool_calls is not None
    assert assistant_msgs[0].tool_calls[0]["id"] == "tc_read_42"
    assert tool_msgs and tool_msgs[0].tool_call_id == "tc_read_42"
    assert "return a - b" in tool_msgs[0].content


def test_every_registered_tool_has_explicit_permission_mapping(tmp_path: Path) -> None:
    jail = WorkspaceJail(tmp_path)
    forge_dir = tmp_path / ".forge"
    with ForgeStore(forge_dir / "state.db") as store:
        sess = store.create_session(
            repo_root=str(tmp_path),
            task="perm coverage",
            mode="edit",
            model="m",
            fast_model="m",
            verify_command="",
        )
        audit = AuditLog(trace_dir=forge_dir / "traces", session_id=sess.id, store=store)
        executor = ActionExecutor(
            registry=build_default_registry(),
            rollback=RollbackManager(jail),
            audit=audit,
            on_tool=lambda *_: None,
            on_checkpoint=lambda: None,
        )
        for name in build_default_registry().names():
            pairs = executor._permission_pairs(name, {"path": "x.py", "op": "write", "cmd": "ls"})
            assert pairs, f"Tool '{name}' has no explicit permission mapping!"
            assert pairs[0][0] != "tool", f"Tool '{name}' fell back to generic 'tool' action!"


def test_scoped_approval_allow_project_persists_via_executor(tmp_path: Path) -> None:
    jail = WorkspaceJail(tmp_path)
    rules_path = tmp_path / ".forge" / "permissions.json"
    perms = PermissionEngine(
        project_rules_path=rules_path,
        extra_rules=[
            PermissionRule(
                action="subagent",
                pattern="review",
                effect="ask",
                source="test:ask-review",
                reason="needs approval",
            )
        ],
    )
    approvals = ApprovalManager(
        interactive=True,
        action_prompt_fn=lambda *_: "allow_project",
    )
    ctx = ToolContext(
        jail=jail,
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        approvals=approvals,
        permissions=perms,
    )
    forge_dir = tmp_path / ".forge"
    with ForgeStore(forge_dir / "state.db") as store:
        sess = store.create_session(
            repo_root=str(tmp_path),
            task="approval",
            mode="edit",
            model="m",
            fast_model="m",
            verify_command="",
        )
        audit = AuditLog(trace_dir=forge_dir / "traces", session_id=sess.id, store=store)
        executor = ActionExecutor(
            registry=build_default_registry(),
            rollback=RollbackManager(jail),
            audit=audit,
            on_tool=lambda *_: None,
            on_checkpoint=lambda: None,
        )
        allowed, _ = executor._check_permission("delegate_subagent", {"role": "review"}, ctx)
        assert allowed is True
    assert rules_path.is_file()
    reloaded = PermissionEngine(project_rules_path=rules_path)
    assert reloaded.evaluate("subagent", "review").effect == "allow"


def test_todo_tool_is_mutating_and_blocked_in_ask_mode(tmp_path: Path) -> None:
    tool = TodoTool()
    assert tool.mutating is True
    ctx = ToolContext(jail=WorkspaceJail(tmp_path), config=ForgeConfig(), mode=RunMode.ASK)
    res = tool.run(ctx, {"op": "write", "items": [{"title": "x", "status": "pending"}]})
    assert res.ok is False
    assert res.error is not None and "ask mode" in res.error.lower()


def test_lsp_manager_syncs_did_open_once_then_did_change_and_closes(tmp_path: Path) -> None:
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n", encoding="utf-8")
    events: list[str] = []

    class _FakeLSP:
        command = ["fake-lsp"]
        diagnostics: dict[str, list[dict[str, Any]]] = {}

        def did_open(self, path: Path, lang: str, text: str) -> None:
            del path, lang, text
            events.append("didOpen")

        def did_change(self, path: Path, ver: int, text: str) -> None:
            del path, text
            events.append(f"didChange:{ver}")

        def did_close(self, path: Path) -> None:
            del path
            events.append("didClose")

        def document_symbols(self, path: Path) -> list[dict[str, Any]]:
            del path
            return []

        def close(self) -> None:
            events.append("close")

    mgr = LSPManager(tmp_path)
    fake = _FakeLSP()
    mgr._clients[".py"] = fake  # type: ignore[assignment]
    mgr.get_diagnostics("demo.py")
    mgr.get_diagnostics("demo.py")
    mgr.close()
    assert events == ["didOpen", "didChange:2", "didClose", "close"]


def test_cli_sandbox_flags_on_exec_resume_and_tui() -> None:
    import re

    for cmd in ("exec", "resume", "tui"):
        res = runner.invoke(app, [cmd, "--help"])
        plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res.stdout)
        assert res.exit_code == 0, plain
        assert "--sandbox" in plain
