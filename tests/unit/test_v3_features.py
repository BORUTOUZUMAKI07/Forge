"""Tests for Anthropic adapter, SSE streaming, pricing table, parallel tools, and worktree apply-back."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from forge.agent.executor import ActionExecutor
from forge.agent.rollback import RollbackManager
from forge.config import ForgeConfig
from forge.errors import ProviderError
from forge.gateway.anthropic import AnthropicProvider
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.gateway.openai import OpenAIProvider
from forge.gateway.pricing import estimate_cost_usd
from forge.gateway.router import ModelGateway, build_gateway
from forge.safety.approvals import ApprovalManager
from forge.safety.workspace import WorkspaceJail
from forge.sandbox.worktree import WorktreeSandbox
from forge.store.audit import AuditLog
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.types import AgentAction, Message, RunMode


def test_anthropic_complete_stream_and_wiring() -> None:
    sse_body = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":11}}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","delta":{"text":"Hel"}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","delta":{"text":"lo!"}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","usage":{"output_tokens":4}}\n\n'
    )

    def stream_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "sk-ant-test-1234567890"
        return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})

    prov = AnthropicProvider(
        api_key="sk-ant-test-1234567890",
        client=httpx.Client(transport=httpx.MockTransport(stream_handler)),
    )
    deltas: list[str] = []
    guard = BudgetGuard(
        "sess_ant",
        BudgetLimits(
            max_steps=5,
            max_repairs=1,
            max_wall_time_seconds=60,
            max_tokens_per_run=500,
            max_prompt_tokens=200,
            max_completion_tokens=200,
            max_cost_usd=0.0,
        ),
    )
    gw = ModelGateway({"anthropic": prov}, provider_order=("anthropic",), budget_guard=guard)
    resp = gw.complete_stream([Message(role="user", content="greet")], on_delta=deltas.append)
    assert resp.text == "Hello!"
    assert deltas == ["Hel", "lo!"]
    assert resp.total_tokens == 15
    assert guard.snapshot().total_tokens == 15

    cfg = ForgeConfig(anthropic_api_key=SecretStr("sk-ant-test-1234567890"))
    assert "anthropic" in cfg.configured_providers()
    assert "anthropic" in build_gateway(cfg).configured_providers()

    def auth_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key")

    bad = AnthropicProvider(
        api_key="bad-key-1234567890",
        client=httpx.Client(transport=httpx.MockTransport(auth_fail)),
    )
    with pytest.raises(ProviderError) as exc_info:
        bad.complete([Message(role="user", content="hi")])
    assert exc_info.value.retryable is False


def test_openai_sse_streaming() -> None:
    sse = (
        f"data: {json.dumps({'id': 'c1', 'model': 'gpt-4o-mini', 'choices': [{'delta': {'content': 'Hi '}}]})}\n\n"
        f"data: {json.dumps({'id': 'c1', 'model': 'gpt-4o-mini', 'choices': [{'delta': {'content': 'there'}}], 'usage': {'prompt_tokens': 5, 'completion_tokens': 2, 'total_tokens': 7}})}\n\n"
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    prov = OpenAIProvider(
        api_key="sk-test-1234567890",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    chunks: list[str] = []
    resp = prov.complete_stream([Message(role="user", content="hi")], on_delta=chunks.append)
    assert resp.text == "Hi there"
    assert chunks == ["Hi ", "there"]
    assert resp.total_tokens == 7


def test_pricing_table_is_honest() -> None:
    known = estimate_cost_usd("gpt-4o-mini", prompt_tokens=1_000_000, completion_tokens=1_000_000)
    assert known == pytest.approx(0.75)
    assert (
        estimate_cost_usd("unknown-custom-model", prompt_tokens=100, completion_tokens=50) is None
    )


def test_executor_runs_read_only_tools_in_parallel(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("alpha = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("beta = 2\n", encoding="utf-8")
    jail = WorkspaceJail(tmp_path)
    rm = RollbackManager(jail, backup_root=tmp_path / ".forge" / "snapshots")
    audit = AuditLog(trace_dir=tmp_path / ".forge" / "traces", session_id="sess_par")
    seen: list[str] = []
    executor = ActionExecutor(
        registry=build_default_registry(include_web=False),
        rollback=rm,
        audit=audit,
        on_tool=lambda name, ok, ms, msg: seen.append(f"{name}:{ok}"),
        on_checkpoint=lambda: None,
    )
    ctx = ToolContext(
        jail=jail,
        config=ForgeConfig(),
        mode=RunMode.AUTO,
        approvals=ApprovalManager(interactive=False),
    )
    history: list[str] = []
    out = executor.execute(
        step_id="s1",
        action=AgentAction(
            action="tool_calls",
            tool_calls=[
                {"name": "read_file", "args": {"path": "a.py"}},
                {"name": "read_file", "args": {"path": "b.py"}},
                {"name": "get_symbols", "args": {"path": "a.py"}},
            ],
        ),
        tool_ctx=ctx,
        mode=RunMode.AUTO,
        touched_files=[],
        commands_run=[],
        history_entries=history,
    )
    assert out.kind == "INSPECTED"
    assert seen == ["read_file:True", "read_file:True", "get_symbols:True"]
    assert len(history) == 3
    rm.cleanup()


def test_worktree_apply_to_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    safe_arg = f"safe.directory={repo.resolve().as_posix()}"
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.email", "t@forge.local"], cwd=str(repo), check=True
    )
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.name", "Forge Test"], cwd=str(repo), check=True
    )
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-c", safe_arg, "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "-c", safe_arg, "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    wt = WorktreeSandbox(repo)
    try:
        iso = wt.create()
        (iso / "a.py").write_text("x = 42\n", encoding="utf-8")
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert wt.apply_to_main() is True
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 42\n"
    finally:
        wt.cleanup()


def test_loop_streams_tokens_end_to_end_to_dashboard(tmp_path: Path) -> None:
    import io
    import sys
    from collections.abc import Callable, Sequence

    from rich.console import Console

    from forge.agent.loop import AgentRunner
    from forge.gateway.base import ModelProvider
    from forge.types import ModelResponse
    from forge.ui.dashboard import LiveDashboard

    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")

    class _StreamingProv(ModelProvider):
        name = "stream_mock"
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
            raise AssertionError("Loop should call complete_stream(), not complete()")

        def complete_stream(
            self,
            messages: Sequence[Message],
            *,
            on_delta: Callable[[str], None] | None = None,
            model: str | None = None,
            temperature: float = 0.2,
            max_tokens: int = 4000,
            timeout_seconds: float = 60.0,
        ) -> ModelResponse:
            del model, temperature, max_tokens, timeout_seconds
            user = messages[-1].content
            if "MODE: PLAN" in user:
                parts = ['{"action": "plan", ', '"plan": ["verify"]}']
            else:
                parts = ['{"action": "verify", ', '"summary": "done"}']
            for p in parts:
                if on_delta is not None:
                    on_delta(p)
            return ModelResponse(
                text="".join(parts), provider=self.name, model="m", total_tokens=10
            )

    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    dash = LiveDashboard(
        console=con,
        repo_root=tmp_path,
        task="stream test",
        mode=RunMode.AUTO,
        max_tokens=1000,
    )
    cbs = dash.callbacks()
    deltas: list[str] = []
    orig_on_token = cbs.on_token

    def spy_on_token(d: str) -> None:
        deltas.append(d)
        orig_on_token(d)

    cbs.on_token = spy_on_token

    runner = AgentRunner(
        config=ForgeConfig(max_steps=15),
        repo_root=tmp_path,
        gateway=ModelGateway({"stream_mock": _StreamingProv()}, provider_order=("stream_mock",)),
        callbacks=cbs,
        explicit_approve_ask=True,
    )
    try:
        verdict = runner.run(
            "Verify streaming",
            mode=RunMode.AUTO,
            verify_command=f'"{sys.executable}" -c "assert True"',
        )
    finally:
        runner.close()

    assert verdict.status.value == "VERIFIED_PASS"
    assert len(deltas) == 4  # 2 plan chunks + 2 edit chunks streamed live!
    assert "".join(deltas[:2]) == '{"action": "plan", "plan": ["verify"]}'
    assert dash.stream_buffer == ""  # cleared cleanly once model call finished
