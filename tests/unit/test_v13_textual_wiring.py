"""P1 Textual UI controller: action parsing, inline approval queue, and slash commands."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from forge.config import ForgeConfig
from forge.errors import ConfigError
from forge.types import RunMode
from forge.ui.app import (
    ApprovalRequest,
    TUISessionController,
    build_textual_app,
)


def _req() -> ApprovalRequest:
    return ApprovalRequest(
        action="mcp",
        resource="tiny:echo",
        rule_source="builtin:mcp-default",
        reason="needs consent",
    )


def test_parse_action_command() -> None:
    assert TUISessionController.parse_action_command("/run fix the bug") == (
        "run",
        "fix the bug",
        False,
    )
    assert TUISessionController.parse_action_command("/plan design a fix") == (
        "plan",
        "design a fix",
        True,
    )
    assert TUISessionController.parse_action_command("  /RESUME abc12345  ") == (
        "resume",
        "abc12345",
        False,
    )
    assert TUISessionController.parse_action_command("/mode auto") is None
    assert TUISessionController.parse_action_command("fix the bug") is None


def test_request_approval_blocks_until_resolved_and_updates_permissions(
    tmp_path: Path,
) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    seen: list[ApprovalRequest] = []
    queued = threading.Event()

    def _on_approval(req: ApprovalRequest) -> None:
        seen.append(req)
        queued.set()

    ctrl.on_approval = _on_approval
    results: list[str] = []
    worker = threading.Thread(
        target=lambda: results.append(ctrl.request_approval(_req(), timeout=5.0)), daemon=True
    )
    worker.start()

    assert queued.wait(timeout=5.0)
    assert ctrl.pending_approvals
    assert len(seen) == 1

    msg = ctrl.resolve_approval("allow_project")
    assert "Allowed in project" in msg
    worker.join(timeout=2.0)
    assert results == ["allow_project"]
    assert not ctrl.pending_approvals
    assert ctrl.permissions.evaluate("mcp", "tiny:echo").effect == "allow"


def test_request_approval_denies_on_timeout(tmp_path: Path) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    assert ctrl.request_approval(_req(), timeout=0.01) == "deny"
    assert not ctrl.pending_approvals


def test_approval_decisions_once_session_and_deny(tmp_path: Path) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    for decision, expected in (
        ("once", "Allowed once"),
        ("session", "Allowed for session"),
        ("deny", "Denied"),
    ):
        ctrl.enqueue_approval(_req())
        assert expected in ctrl.handle_slash_command(f"/approve {decision}")
    assert not ctrl.pending_approvals
    assert ctrl.resolve_approval("allow_once") == "No pending approval."


def test_slash_commands_and_mode(tmp_path: Path) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    assert "/mode" in (ctrl.handle_slash_command("/help") or "")
    assert "auto" in (ctrl.handle_slash_command("/mode auto") or "")
    assert ctrl.mode == RunMode.AUTO
    assert ctrl.handle_slash_command("fix bug") is None
    assert "Mode: auto" in (ctrl.handle_slash_command("/status") or "")
    assert "(no sessions yet)" in (ctrl.handle_slash_command("/sessions") or "")
    assert "(no diff loaded)" in (ctrl.handle_slash_command("/diff") or "")
    assert "Usage: /logs" in (ctrl.handle_slash_command("/logs") or "")
    assert "Unknown command" in (ctrl.handle_slash_command("/bogus") or "")
    ctrl.push_tool("read_file", True, 12, "ok")
    assert "PASS read_file" in ctrl.tool_events[0]
    ctrl.push_token("streaming delta")
    assert ctrl.transcript == ["streaming delta"]
    assert "Transcript cleared" in (ctrl.handle_slash_command("/clear") or "")
    assert ctrl.transcript == []


def test_textual_build_requires_optional_dependency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import forge.ui.app as app_module

    monkeypatch.setattr(app_module, "is_textual_available", lambda: False)
    assert not app_module.is_textual_available()
    with pytest.raises(ConfigError, match="textual"):
        build_textual_app(config=ForgeConfig(), repo_root=tmp_path)


def test_cancel_budget_and_diff_review_commands(tmp_path: Path) -> None:
    from types import SimpleNamespace

    ctrl = TUISessionController(config=ForgeConfig(max_tokens_per_run=5000), repo_root=tmp_path)
    assert "No active run" in (ctrl.handle_slash_command("/cancel") or "")

    # Active cancel sets event and unblocks pending approval with deny.
    ev = threading.Event()
    ctrl.cancel_event = ev
    results: list[str] = []
    queued = threading.Event()
    ctrl.on_approval = lambda _req: queued.set()
    worker = threading.Thread(
        target=lambda: results.append(ctrl.request_approval(_req(), timeout=5.0)), daemon=True
    )
    worker.start()
    assert queued.wait(timeout=2.0)
    assert "Cancellation requested" in (ctrl.handle_slash_command("/cancel") or "")
    assert ev.is_set()
    worker.join(timeout=2.0)
    assert results == ["deny"]

    # Budget tracking updates status readout.
    ctrl.record_model_usage(SimpleNamespace(total_tokens=321, provider="groq", model="m1"))
    assert ctrl.budget_summary() == "tok 321/5000 | groq/m1"
    assert "tok 321/5000 | groq/m1" in (ctrl.handle_slash_command("/status") or "")

    # Empty repo accept/reject messages.
    assert "No uncommitted changes" in (ctrl.handle_slash_command("/accept") or "")
    assert "No uncommitted changes" in (ctrl.handle_slash_command("/reject") or "")
