"""Unit tests verifying SOLID component extraction and complete wiring."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.agent.executor import ActionExecutor
from forge.agent.loop import AgentRunner
from forge.agent.planner import generate_plan
from forge.agent.rollback import RollbackManager
from forge.cli import app
from forge.config import ForgeConfig
from forge.context.assembler import ContextBundle
from forge.context.repo_map import RepoMap
from forge.errors import ConfigError
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.safety.approvals import ApprovalManager
from forge.safety.workspace import WorkspaceJail
from forge.store.audit import AuditLog
from forge.store.lock import FileLock, LockError
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.types import AgentAction, Message, ModelResponse, RunMode


class _StaticProvider(ModelProvider):
    name = "static"
    default_model = "m"
    fast_model = "m"

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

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
        return ModelResponse(text=self.text, provider="static", model="m", total_tokens=10)


def test_rollback_manager_restores_and_deletes(tmp_path: Path) -> None:
    existing = tmp_path / "app.py"
    existing.write_text("v1\n", encoding="utf-8")
    rm = RollbackManager(WorkspaceJail(tmp_path))
    rm.snapshot_file("app.py")
    rm.snapshot_file("new_file.py")

    # Mutate both after snapshot
    existing.write_text("v2\n", encoding="utf-8")
    rm.snapshot_file("app.py")  # must NOT overwrite original v1 snapshot
    (tmp_path / "new_file.py").write_text("created\n", encoding="utf-8")

    restored = rm.rollback()
    assert set(restored) == {"app.py", "new_file.py"}
    assert existing.read_text(encoding="utf-8") == "v1\n"
    assert not (tmp_path / "new_file.py").exists()


def test_action_executor_snapshots_tool_calls_and_rejects_bad_actions(tmp_path: Path) -> None:
    target = tmp_path / "calc.py"
    target.write_text("x = 1\n", encoding="utf-8")
    jail = WorkspaceJail(tmp_path)
    rm = RollbackManager(jail)
    audit = AuditLog(trace_dir=tmp_path / ".forge" / "traces", session_id="sess_exec1")
    executor = ActionExecutor(
        registry=build_default_registry(include_web=False),
        rollback=rm,
        audit=audit,
        on_tool=lambda n, ok, ms, msg: None,
        on_checkpoint=lambda: None,
    )
    ctx = ToolContext(
        jail=jail,
        config=ForgeConfig(),
        mode=RunMode.AUTO,
        approvals=ApprovalManager(interactive=False),
    )

    # Empty tool_calls => explicit ERROR
    empty_out = executor.execute(
        step_id="s1",
        action=AgentAction(action="tool_calls", tool_calls=[]),
        tool_ctx=ctx,
        mode=RunMode.AUTO,
        touched_files=[],
        commands_run=[],
        history_entries=[],
    )
    assert not empty_out.proceed_to_verify
    assert "no tool calls" in empty_out.error.lower()

    # Unknown action => explicit ERROR (never fake success)
    unk_out = executor.execute(
        step_id="s1",
        action=AgentAction(action="bogus"),
        tool_ctx=ctx,
        mode=RunMode.AUTO,
        touched_files=[],
        commands_run=[],
        history_entries=[],
    )
    assert not unk_out.proceed_to_verify
    assert "unknown" in unk_out.error.lower()

    # Mutation via tool_calls must snapshot original file bytes before patching
    diff = "--- a/calc.py\n+++ b/calc.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 99\n"
    tc_out = executor.execute(
        step_id="s2",
        action=AgentAction(
            action="tool_calls",
            tool_calls=[{"name": "apply_patch", "args": {"unified_diff": diff}}],
        ),
        tool_ctx=ctx,
        mode=RunMode.AUTO,
        touched_files=[],
        commands_run=[],
        history_entries=[],
    )
    assert tc_out.kind == "INSPECTED"
    assert target.read_text(encoding="utf-8") == "x = 99\n"
    rm.rollback()
    assert target.read_text(encoding="utf-8") == "x = 1\n"


def test_registry_validates_required_arguments(tmp_path: Path) -> None:
    registry = build_default_registry(include_web=False)
    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=False),
    )
    res = registry.invoke("read_file", ctx, {})
    assert not res.ok
    assert "missing required argument" in (res.error or "").lower()


def test_lock_acquired_before_creating_orphan_session(tmp_path: Path) -> None:
    cfg = ForgeConfig()
    runner = AgentRunner(config=cfg, repo_root=tmp_path)
    try:
        with FileLock(tmp_path / ".forge" / "lock", timeout_seconds=0.0), pytest.raises(LockError):
            runner.run("Should not create DB row")
        assert runner.store.list_sessions(limit=10) == []
    finally:
        runner.close()


def test_resume_rejects_mismatched_repo(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    cfg = ForgeConfig()
    runner = AgentRunner(config=cfg, repo_root=repo_a)
    try:
        sess = runner.store.create_session(
            repo_root=str(repo_b.resolve()), task="other repo task", mode="edit"
        )
        with pytest.raises(ConfigError):
            runner.resume(sess.id)
    finally:
        runner.close()


def test_planner_downgrades_disallowed_action_to_plan(tmp_path: Path) -> None:
    gw = ModelGateway(
        {"static": _StaticProvider(json.dumps({"action": "apply_patch", "unified_diff": "bad"}))},
        provider_order=("static",),
    )
    ctx = ContextBundle(
        repo_map=RepoMap(root=str(tmp_path), total_files_scanned=0),
        rendered_text="",
    )
    action, _ = generate_plan(gw, task="plan task", context=ctx)
    assert action.action == "plan"


def test_doctor_json_output(tmp_path: Path) -> None:
    cli = CliRunner()
    res = cli.invoke(app, ["doctor", "--repo", str(tmp_path), "--no-connectivity", "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert "ok" in payload
    assert isinstance(payload["checks"], list)
    assert any(c["check"] == "Python >= 3.12" for c in payload["checks"])
