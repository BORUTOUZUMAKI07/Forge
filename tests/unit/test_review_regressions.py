"""Regression tests for confirmed review findings (CRLF, verify policy, cache budget, finalize)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from forge.config import ForgeConfig, load_config
from forge.errors import ConfigError, PolicyError
from forge.gateway.base import ModelProvider
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.gateway.cache import ResponseCache
from forge.gateway.router import ModelGateway
from forge.safety.approvals import ApprovalManager
from forge.safety.policy import classify_command
from forge.safety.workspace import WorkspaceJail
from forge.tools.base import ToolContext
from forge.tools.fs import WriteFileTool
from forge.tools.patch import apply_unified_diff_atomic
from forge.tools.search import _search_python
from forge.types import CommandClass, Message, ModelResponse, RunMode
from forge.verify.runner import Verifier


def test_patch_and_write_preserve_crlf(tmp_path: Path) -> None:
    crlf_file = tmp_path / "win.py"
    crlf_file.write_bytes(b"def f():\r\n    return 1\r\n")

    diff = "--- a/win.py\n+++ b/win.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n"
    apply_unified_diff_atomic(diff, WorkspaceJail(tmp_path))
    raw_after_patch = crlf_file.read_bytes()
    assert raw_after_patch == b"def f():\r\n    return 2\r\n"

    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=False),
    )
    res = WriteFileTool().run(
        ctx, {"path": "win.py", "content": "def f():\n    return 3\n", "overwrite": True}
    )
    assert res.ok
    assert crlf_file.read_bytes() == b"def f():\r\n    return 3\r\n"


def test_verifier_blocks_dangerous_explicit_command(tmp_path: Path) -> None:
    verifier = Verifier(timeout_seconds=10)
    with pytest.raises(PolicyError):
        verifier.run(tmp_path, explicit_command="git push origin main")
    with pytest.raises(PolicyError):
        verifier.run(tmp_path, explicit_command="rm -rf /")


class _CountingProvider(ModelProvider):
    name = "counting"
    default_model = "m"
    fast_model = "m"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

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
        self.calls += 1
        return ModelResponse(
            text="cached-reply",
            provider="counting",
            model="m",
            prompt_tokens=20,
            completion_tokens=10,
            total_tokens=30,
        )


def test_cache_hit_records_budget_usage(tmp_path: Path) -> None:
    prov = _CountingProvider()
    cache = ResponseCache(tmp_path / "cache", enabled=True)
    guard = BudgetGuard(
        "sess_cache",
        BudgetLimits(
            max_steps=10,
            max_repairs=1,
            max_wall_time_seconds=60,
            max_tokens_per_run=500,
            max_prompt_tokens=200,
            max_completion_tokens=200,
            max_cost_usd=0.0,
        ),
    )
    gw = ModelGateway(
        {"counting": prov},
        provider_order=("counting",),
        cache=cache,
        budget_guard=guard,
    )
    msgs = [Message(role="user", content="hello")]
    r1 = gw.complete(msgs)
    r2 = gw.complete(msgs)
    assert r1.text == r2.text == "cached-reply"
    assert prov.calls == 1
    assert cache.hits == 1
    assert guard.snapshot().total_tokens == 60  # both miss and hit accounted


def test_config_rejects_unknown_provider_order(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(
            env={"PROVIDER_ORDER": "groq,not_a_real_provider"},
            env_file=tmp_path / "missing.env",
        )


def test_policy_flags_nested_posix_shells_as_ask() -> None:
    for cmd in ('sh -c "ls"', 'bash -lc "pytest"', 'zsh -c "echo hi"'):
        cls, _ = classify_command(cmd)
        assert cls == CommandClass.ASK


def test_python_search_respects_timeout(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("a" * 500 + "\n", encoding="utf-8")
    _, truncated = _search_python(
        pattern="a",
        search_root=tmp_path,
        repo_root=tmp_path,
        glob=None,
        max_results=10,
        case_sensitive=True,
        timeout_seconds=0.0,
    )
    assert truncated is True


def test_patch_preserves_utf8_bom_and_crlf(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.py"
    bom_file.write_bytes(b"\xef\xbb\xbfdef g():\r\n    return 10\r\n")
    diff = (
        "--- a/bom.py\n+++ b/bom.py\n@@ -1,2 +1,2 @@\n def g():\n-    return 10\n+    return 20\n"
    )
    apply_unified_diff_atomic(diff, WorkspaceJail(tmp_path))
    assert bom_file.read_bytes() == b"\xef\xbb\xbfdef g():\r\n    return 20\r\n"

    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.EDIT,
        approvals=ApprovalManager(interactive=False),
    )
    res = WriteFileTool().run(
        ctx, {"path": "bom.py", "content": "def g():\n    return 30\n", "overwrite": True}
    )
    assert res.ok
    assert bom_file.read_bytes() == b"\xef\xbb\xbfdef g():\r\n    return 30\r\n"


def test_python_isolated_flag_variants_are_ask() -> None:
    for cmd in (
        'python -I -c "print(1)"',
        'python3 -s -c "print(1)"',
        'node --eval "1"',
        'node -e "1"',
    ):
        cls, _ = classify_command(cmd)
        assert cls == CommandClass.ASK


def test_finalize_persists_verdict_even_when_checkpoint_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import sys

    from forge.agent.loop import AgentRunner
    from forge.types import VerdictStatus

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    class _PassProv(ModelProvider):
        name = "pass"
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
                text=json.dumps({"action": "plan", "summary": "p", "plan": ["ok"]}),
                provider="pass",
                model="m",
                total_tokens=5,
            )

    gw = ModelGateway({"pass": _PassProv()}, provider_order=("pass",))
    runner = AgentRunner(config=ForgeConfig(max_steps=10), repo_root=tmp_path, gateway=gw)
    try:
        orig_save = runner.store.save_artifact

        def boom_save(*args: object, **kwargs: object) -> object:
            if kwargs.get("kind") == "checkpoint":
                raise RuntimeError("simulated checkpoint write failure")
            return orig_save(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(runner.store, "save_artifact", boom_save)
        verdict = runner.run(
            "Plan task",
            plan_only=True,
            verify_command=f'"{sys.executable}" -c "assert True"',
        )
        stored = runner.store.get_verdict(verdict.session_id)
    finally:
        runner.close()
    assert stored is not None
    assert stored.status == VerdictStatus.UNVERIFIED.value


def test_orphan_reconciliation_and_resume_all_states(tmp_path: Path) -> None:
    import json
    import sys

    from forge.agent.loop import AgentRunner
    from forge.types import AgentState, VerdictStatus

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    class _VerifyProv(ModelProvider):
        name = "vp"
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
            del model, temperature, max_tokens, timeout_seconds
            user = messages[-1].content
            if "MODE: PLAN" in user:
                text = json.dumps({"action": "plan", "summary": "ok", "plan": ["verify"]})
            elif "MODE: REPAIR" in user:
                text = json.dumps(
                    {
                        "action": "tool_calls",
                        "summary": "inspect app.py",
                        "tool_calls": [{"name": "read_file", "args": {"path": "app.py"}}],
                    }
                )
            else:
                text = json.dumps({"action": "verify", "summary": "run checks"})
            return ModelResponse(text=text, provider="vp", model="m", total_tokens=5)

    verify_cmd = f'"{sys.executable}" -c "assert True"'
    gw = ModelGateway({"vp": _VerifyProv()}, provider_order=("vp",))
    runner = AgentRunner(
        config=ForgeConfig(max_steps=20),
        repo_root=tmp_path,
        gateway=gw,
        explicit_approve_ask=True,
    )
    try:
        # Orphan session is reconciled to CANCELLED when a new run acquires the repo lock.
        orphan = runner.store.create_session(
            repo_root=str(tmp_path.resolve()), task="orphaned", mode="auto", status="EDIT"
        )
        runner.run("New run", mode=RunMode.AUTO, verify_command=verify_cmd)
        assert runner.store.get_session(orphan.id).status == "CANCELLED"  # type: ignore[union-attr]

        # Resume from every interrupted state reaches VERIFIED_PASS cleanly.
        for state in (
            AgentState.INTAKE,
            AgentState.CONTEXT,
            AgentState.PLAN,
            AgentState.EDIT,
            AgentState.VERIFY,
            AgentState.REPAIR,
            AgentState.CANCELLED,
        ):
            sess = runner.store.create_session(
                repo_root=str(tmp_path.resolve()),
                task=f"resume-{state.value}",
                mode="auto",
                verify_command=verify_cmd,
                status=state.value,
            )
            runner.store.save_artifact(
                session_id=sess.id,
                kind="checkpoint",
                content={
                    "state": state.value,
                    "step_idx": 1,
                    "plan": ["verify"],
                    "touched_files": [],
                    "commands_run": [],
                    "latest_error": "",
                    "history_entries": [],
                    "plan_only": False,
                    "verify_command": verify_cmd,
                    "mode": "auto",
                    "verification_status": "UNVERIFIED",
                },
            )
            v = runner.resume(sess.id)
            assert v.status == VerdictStatus.VERIFIED_PASS, f"failed resume from {state.value}"
    finally:
        runner.close()


def test_doctor_reports_env_hygiene_and_budget_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from typer.testing import CliRunner

    from forge.cli import app

    (tmp_path / ".env").write_text("GROQ_API_KEY=\n", encoding="utf-8")
    monkeypatch.setenv("MAX_TOKENS_PER_RUN", "1000")
    monkeypatch.setenv("MAX_PROMPT_TOKENS", "800")
    monkeypatch.setenv("MAX_COMPLETION_TOKENS", "500")
    res = CliRunner().invoke(
        app, ["doctor", "--repo", str(tmp_path), "--no-connectivity", "--json"]
    )
    assert res.exit_code == 0
    checks = {c["check"]: c for c in json.loads(res.output)["checks"]}
    assert checks[".env hygiene"]["status"] == "WARN"
    assert checks["Token budget bounds"]["status"] == "WARN"


def test_web_fetch_pins_resolved_ip_and_sni(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    import httpx

    from forge.tools.web_fetch import fetch_public_url

    calls = 0

    def fake_getaddrinfo(host: str, port: int) -> list[tuple[object, ...]]:
        nonlocal calls
        calls += 1
        assert host == "example.org"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    seen_url = ""
    seen_host = ""
    seen_sni = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_url, seen_host, seen_sni
        seen_url = str(request.url)
        seen_host = request.headers.get("host", "")
        seen_sni = str(request.extensions.get("sni_hostname", ""))
        return httpx.Response(200, text="pinned-ok", headers={"content-type": "text/plain"})

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        final_url, status_code, _, body = fetch_public_url(
            "https://example.org/docs", client=client
        )
    assert status_code == 200
    assert final_url == "https://example.org/docs"
    assert body == b"pinned-ok"
    assert calls == 1  # resolved exactly once before connect
    assert seen_url == "https://93.184.216.34/docs"
    assert seen_host == "example.org"
    assert seen_sni == "example.org"


def test_executor_tracks_shell_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forge.agent import executor as executor_mod
    from forge.agent.executor import ActionExecutor
    from forge.agent.rollback import RollbackManager
    from forge.store.audit import AuditLog
    from forge.tools.registry import build_default_registry
    from forge.types import AgentAction

    states = iter([(set(), set()), ({"generated.txt"}, set())])
    monkeypatch.setattr(executor_mod, "_snapshot_git_status_files", lambda _root: next(states))

    jail = WorkspaceJail(tmp_path)
    rm = RollbackManager(jail, backup_root=tmp_path / ".forge" / "snapshots")
    audit = AuditLog(trace_dir=tmp_path / ".forge" / "traces", session_id="sess_shell_mut")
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
    history: list[str] = []
    executor.execute(
        step_id="s1",
        action=AgentAction(
            action="tool_calls",
            tool_calls=[{"name": "run_command", "args": {"cmd": "echo hi"}}],
        ),
        tool_ctx=ctx,
        mode=RunMode.AUTO,
        touched_files=[],
        commands_run=[],
        history_entries=history,
    )
    assert rm.shell_mutated_files == ["generated.txt"]
    assert any("SHELL MUTATION" in entry for entry in history)
    rm.cleanup()


def test_verifier_enforces_ask_policy_and_redos_guard(tmp_path: Path) -> None:
    import sys

    from forge.tools.search import _compile_safe_regex

    verifier = Verifier(timeout_seconds=10)
    ask_cmd = f'"{sys.executable}" -c "assert True"'
    with pytest.raises(PolicyError):
        verifier.run(
            tmp_path,
            explicit_command=ask_cmd,
            mode=RunMode.AUTO,
            explicit_approve_ask=False,
        )
    ok_res = verifier.run(
        tmp_path,
        explicit_command=ask_cmd,
        mode=RunMode.AUTO,
        explicit_approve_ask=True,
    )
    assert ok_res.status.value == "VERIFIED_PASS"

    # ReDoS-prone nested quantifier is escaped to a literal match and completes immediately.
    rx = _compile_safe_regex("(a+)+$", 0)
    assert rx.search("a" * 40 + "!") is None
    assert rx.search("(a+)+$") is not None


def test_resume_reconciles_other_orphans(tmp_path: Path) -> None:
    import json
    import sys

    from forge.agent.loop import AgentRunner

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    class _DoneProv(ModelProvider):
        name = "dp"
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
                text=json.dumps({"action": "verify", "summary": "ok"}),
                provider="dp",
                model="m",
                total_tokens=5,
            )

    verify_cmd = f'"{sys.executable}" -c "assert True"'
    runner = AgentRunner(
        config=ForgeConfig(max_steps=15),
        repo_root=tmp_path,
        gateway=ModelGateway({"dp": _DoneProv()}, provider_order=("dp",)),
        explicit_approve_ask=True,
    )
    try:
        other = runner.store.create_session(
            repo_root=str(tmp_path.resolve()), task="stale", mode="auto", status="EDIT"
        )
        target = runner.store.create_session(
            repo_root=str(tmp_path.resolve()),
            task="resume-me",
            mode="auto",
            verify_command=verify_cmd,
            status="VERIFY",
        )
        runner.store.save_artifact(
            session_id=target.id,
            kind="checkpoint",
            content={
                "state": "VERIFY",
                "step_idx": 2,
                "plan": ["verify"],
                "touched_files": [],
                "commands_run": [],
                "latest_error": "",
                "history_entries": [],
                "plan_only": False,
                "verify_command": verify_cmd,
                "mode": "auto",
                "verification_status": "UNVERIFIED",
            },
        )
        verdict = runner.resume(target.id)
        assert verdict.status.value == "VERIFIED_PASS"
        assert runner.store.get_session(other.id).status == "CANCELLED"  # type: ignore[union-attr]
    finally:
        runner.close()
