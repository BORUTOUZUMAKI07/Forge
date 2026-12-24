"""Unit tests for v19: multi-turn follow-up sessions, auto-pruning, and caching default."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

from typer.testing import CliRunner

from forge.agent.loop import AgentRunner
from forge.cli import app
from forge.config import ForgeConfig
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.types import Message, ModelResponse, RunMode, VerdictStatus
from forge.ui.app import TUISessionController


class _SeqProvider(ModelProvider):
    name = "seq_mock"
    default_model = "mock-1"
    fast_model = "mock-1"

    def __init__(self, payloads: list[str]) -> None:
        super().__init__()
        self._payloads = list(payloads)
        self.seen_prompts: list[str] = []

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
        self.seen_prompts.append("\n".join(m.content for m in messages))
        text = self._payloads.pop(0) if self._payloads else json.dumps({"action": "verify"})
        return ModelResponse(
            text=text,
            provider=self.name,
            model=self.default_model,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=None,
            latency_ms=1,
            tokens_estimated=True,
        )


def test_continue_session_seeds_prior_context_and_auto_prunes(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    cfg = ForgeConfig(max_stored_sessions=2, use_native_tools=False)
    assert cfg.enable_prompt_caching is True

    prov = _SeqProvider(
        [
            json.dumps({"plan": ["Inspect"], "summary": "turn 1"}),
            json.dumps({"action": "verify", "reason": "check baseline"}),
            json.dumps({"plan": ["Follow up"], "summary": "turn 2"}),
            json.dumps({"action": "verify", "reason": "check follow-up"}),
            json.dumps({"plan": ["Turn 3"], "summary": "turn 3"}),
            json.dumps({"action": "verify", "reason": "check turn 3"}),
        ]
    )
    gw = ModelGateway({"seq_mock": prov}, provider_order=("seq_mock",), max_retries=0)
    verify_cmd = f'"{sys.executable}" -m pytest -q'

    runner = AgentRunner(config=cfg, repo_root=tmp_path, gateway=gw)
    try:
        v1 = runner.run("Initial baseline task", mode=RunMode.AUTO, verify_command=verify_cmd)
        assert v1.status == VerdictStatus.VERIFIED_PASS

        v2 = runner.continue_session(
            v1.session_id, "Now add edge-case check", mode=RunMode.AUTO, verify_command=verify_cmd
        )
        assert v2.status == VerdictStatus.VERIFIED_PASS
        assert v2.session_id != v1.session_id
        assert any("FOLLOW-UP FROM SESSION" in p and v1.session_id in p for p in prov.seen_prompts)

        # Third run with max_stored_sessions=2 auto-prunes oldest terminal session + trace.
        v3 = runner.run("Third task triggers prune", mode=RunMode.AUTO, verify_command=verify_cmd)
        assert v3.status == VerdictStatus.VERIFIED_PASS
        remaining = runner.store.list_sessions(limit=10)
        assert len(remaining) == 2
        assert runner.store.get_session(v1.session_id) is None
        assert not (tmp_path / ".forge" / "traces" / f"{v1.session_id}.jsonl").exists()
    finally:
        runner.close()


def test_tui_and_cli_expose_followup_command() -> None:
    import re

    assert TUISessionController.parse_action_command("/followup add tests") == (
        "followup",
        "add tests",
        False,
    )
    cli = CliRunner()
    res = cli.invoke(app, ["followup", "--help"])
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res.stdout)
    assert res.exit_code == 0, plain
    assert "follow-up" in plain.lower()
    run_res = cli.invoke(app, ["run", "--help"])
    plain_run = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", run_res.stdout)
    assert "--continue-session" in plain_run
