"""Integration tests covering full Forge workflows with deterministic mock providers."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.agent.loop import AgentRunner
from forge.cli import app
from forge.config import ForgeConfig
from forge.errors import ConfigError
from forge.eval.runner import EvalTask, run_eval_suite
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.types import Message, ModelResponse, RunMode, VerdictStatus

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
TOY_FAIL = FIXTURES / "toy_repo_fail"
TOY_PASS = FIXTURES / "toy_repo_pass"

GOOD_PATCH = """--- a/calculator.py
+++ b/calculator.py
@@ -4,7 +4,7 @@
 def add(a: int, b: int) -> int:
     # Intentional bug: subtracts instead of adding.
-    return a - b
+    return a + b
"""

BAD_PATCH = """--- a/calculator.py
+++ b/calculator.py
@@ -4,7 +4,7 @@
 def add(a: int, b: int) -> int:
     # Intentional bug: subtracts instead of adding.
-    return a - b
+    return a * b
"""


class ScriptedProvider(ModelProvider):
    """Deterministic fake provider returning scripted JSON actions."""

    name = "scripted"
    default_model = "scripted-model"
    fast_model = "scripted-fast"

    def __init__(self, responses: list[str]) -> None:
        super().__init__()
        self._responses = list(responses)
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
        if not self._responses:
            text = json.dumps({"action": "fail", "summary": "no more scripted responses"})
        else:
            text = self._responses.pop(0)
        self.calls += 1
        return ModelResponse(
            text=text,
            provider=self.name,
            model=self.default_model,
            prompt_tokens=20,
            completion_tokens=15,
            total_tokens=35,
            cost_usd=None,
            latency_ms=5,
        )


def _clone_fixture(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    safe_arg = f"safe.directory={dst.resolve().as_posix()}"
    subprocess.run(["git", "init", "-q"], cwd=str(dst), check=True)
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.email", "test@forge.local"],
        cwd=str(dst),
        check=True,
    )
    subprocess.run(
        ["git", "-c", safe_arg, "config", "user.name", "Forge Test"],
        cwd=str(dst),
        check=True,
    )
    subprocess.run(["git", "-c", safe_arg, "add", "."], cwd=str(dst), check=True)
    subprocess.run(
        ["git", "-c", safe_arg, "commit", "-q", "-m", "baseline"],
        cwd=str(dst),
        check=True,
    )
    return dst


def _make_gateway(responses: list[str]) -> ModelGateway:
    prov = ScriptedProvider(responses)
    return ModelGateway({"scripted": prov}, provider_order=("scripted",))


def test_toy_repo_fail_fixed_to_verified_pass(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo")
    cfg = ForgeConfig(max_steps=20, max_repairs=2)
    gw = _make_gateway(
        [
            json.dumps(
                {"action": "plan", "summary": "Fix add()", "plan": ["Change a - b to a + b"]}
            ),
            json.dumps(
                {"action": "apply_patch", "summary": "Fix add bug", "unified_diff": GOOD_PATCH}
            ),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        verdict = runner.run(
            "Fix add() in calculator.py",
            mode=RunMode.AUTO,
            verify_command=f'"{sys.executable}" -m pytest -q',
        )
    finally:
        runner.close()

    assert verdict.status == VerdictStatus.VERIFIED_PASS
    assert "calculator.py" in verdict.changed_files
    assert "return a + b" in (repo / "calculator.py").read_text(encoding="utf-8")
    assert verdict.cost_usd is None  # not fabricated


def test_plan_and_ask_modes_make_no_edits(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo")
    original = (repo / "calculator.py").read_text(encoding="utf-8")
    cfg = ForgeConfig(max_steps=15, max_repairs=1)

    # Plan mode
    gw_plan = _make_gateway(
        [json.dumps({"action": "plan", "summary": "Plan only", "plan": ["Step 1"]})]
    )
    r1 = AgentRunner(config=cfg, repo_root=repo, gateway=gw_plan)
    try:
        v1 = r1.run("Fix add()", plan_only=True)
    finally:
        r1.close()
    assert v1.status == VerdictStatus.UNVERIFIED
    assert (repo / "calculator.py").read_text(encoding="utf-8") == original

    # Ask mode
    gw_ask = _make_gateway(
        [
            json.dumps({"action": "plan", "summary": "Analyze", "plan": ["Inspect"]}),
            json.dumps(
                {
                    "action": "apply_patch",
                    "summary": "Should be skipped",
                    "unified_diff": GOOD_PATCH,
                }
            ),
        ]
    )
    r2 = AgentRunner(config=cfg, repo_root=repo, gateway=gw_ask)
    try:
        v2 = r2.run(
            "Fix add()", mode=RunMode.ASK, verify_command=f'"{sys.executable}" -m pytest -q'
        )
    finally:
        r2.close()
    assert v2.status == VerdictStatus.FAILED
    assert (repo / "calculator.py").read_text(encoding="utf-8") == original


def test_repair_limit_and_budget_hit(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo_repair")
    cfg = ForgeConfig(max_steps=20, max_repairs=1)
    gw = _make_gateway(
        [
            json.dumps({"action": "plan", "summary": "Try fix", "plan": ["Patch add"]}),
            json.dumps(
                {"action": "apply_patch", "summary": "Wrong patch", "unified_diff": BAD_PATCH}
            ),
            json.dumps(
                {
                    "action": "apply_patch",
                    "summary": "Still wrong",
                    "unified_diff": "--- a/calculator.py\n+++ b/calculator.py\n@@ -4,7 +4,7 @@\n def add(a: int, b: int) -> int:\n     # Intentional bug: subtracts instead of adding.\n-    return a * b\n+    return a // b\n",
                }
            ),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        verdict = runner.run(
            "Fix add()", mode=RunMode.AUTO, verify_command=f'"{sys.executable}" -m pytest -q'
        )
    finally:
        runner.close()
    assert verdict.status == VerdictStatus.FAILED
    assert verdict.repairs_used == 1

    # Tight step budget -> BUDGET_HIT
    repo2 = _clone_fixture(TOY_FAIL, tmp_path / "repo_budget")
    cfg_tight = ForgeConfig(max_steps=2, max_repairs=0)
    gw2 = _make_gateway([json.dumps({"action": "plan", "summary": "p", "plan": ["s"]})])
    r2 = AgentRunner(config=cfg_tight, repo_root=repo2, gateway=gw2)
    try:
        v2 = r2.run(
            "Fix add()", mode=RunMode.AUTO, verify_command=f'"{sys.executable}" -m pytest -q'
        )
    finally:
        r2.close()
    assert v2.status == VerdictStatus.BUDGET_HIT


def test_resume_from_checkpoint(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo")
    cfg = ForgeConfig(max_steps=20, max_repairs=1)
    gw = _make_gateway(
        [
            json.dumps(
                {
                    "action": "apply_patch",
                    "summary": "Apply fix after resume",
                    "unified_diff": GOOD_PATCH,
                }
            ),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        session = runner.store.create_session(
            repo_root=str(repo),
            task="Fix add() in calculator.py",
            mode=RunMode.AUTO.value,
            verify_command=f'"{sys.executable}" -m pytest -q',
            status="CANCELLED",
        )
        runner.store.save_artifact(
            session_id=session.id,
            kind="checkpoint",
            content={
                "state": "CANCELLED",
                "step_idx": 3,
                "plan": ["Patch add() in calculator.py"],
                "touched_files": [],
                "commands_run": [],
                "latest_error": "",
                "history_entries": ["PLAN: ready"],
                "plan_only": False,
                "verify_command": f'"{sys.executable}" -m pytest -q',
                "mode": "auto",
                "verification_status": "UNVERIFIED",
            },
        )
        verdict = runner.resume(session.id)
    finally:
        runner.close()
    assert verdict.status == VerdictStatus.VERIFIED_PASS


def test_missing_provider_raises_clear_config_error(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_PASS, tmp_path / "repo")
    cfg = ForgeConfig()  # no API keys, no OLLAMA_MODEL
    runner = AgentRunner(config=cfg, repo_root=repo)
    try:
        with pytest.raises(ConfigError):
            runner.run("Inspect repo", plan_only=True)
    finally:
        runner.close()


def test_cli_doctor_and_clean(tmp_path: Path) -> None:
    cli = CliRunner()
    res = cli.invoke(app, ["doctor", "--repo", str(tmp_path), "--no-connectivity"])
    assert res.exit_code == 0
    assert "Forge Doctor" in res.output

    clean_res = cli.invoke(app, ["clean", "--repo", str(tmp_path), "--yes"])
    assert clean_res.exit_code == 0


def test_eval_harness_runs_sample_task(tmp_path: Path) -> None:
    suite = tmp_path / "task.yaml"
    suite.write_text(
        f"""id: eval_fix_add
repo_fixture: {TOY_FAIL.as_posix()}
task: Fix add() in calculator.py
verify_command: '"{sys.executable}" -m pytest -q'
expected_verdict: VERIFIED_PASS
""",
        encoding="utf-8",
    )

    def factory(task: EvalTask, cfg: ForgeConfig) -> ModelGateway:
        del task, cfg
        return _make_gateway(
            [
                json.dumps({"action": "plan", "summary": "Fix add", "plan": ["Patch add"]}),
                json.dumps({"action": "apply_patch", "summary": "Fix", "unified_diff": GOOD_PATCH}),
            ]
        )

    report = run_eval_suite(suite, base_config=ForgeConfig(), gateway_factory=factory)
    assert report.total == 1
    assert report.passed == 1
    assert report.pass_rate == 1.0
    assert report.avg_cost_usd is None


def test_model_suggested_unsafe_verify_command_is_rejected(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_PASS, tmp_path / "repo_unsafe_verify")
    cfg = ForgeConfig(max_steps=15, max_repairs=0)
    gw = _make_gateway(
        [
            json.dumps(
                {
                    "action": "plan",
                    "summary": "Bad verify cmd",
                    "plan": ["Check"],
                    "verify_command": "git push origin main",
                }
            ),
            json.dumps({"action": "verify", "summary": "Proceed"}),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        verdict = runner.run("Check repo", mode=RunMode.AUTO)
    finally:
        runner.close()
    # Unsafe suggested command must NOT have been executed (no git push check recorded).
    assert verdict.verification is not None
    assert all("git push" not in c.command for c in verdict.verification.checks)


def test_repair_handles_tool_calls_then_applies_fix(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo_repair_tools")
    cfg = ForgeConfig(max_steps=25, max_repairs=2)
    gw = _make_gateway(
        [
            json.dumps({"action": "plan", "summary": "Try patch", "plan": ["Fix add()"]}),
            json.dumps(
                {"action": "apply_patch", "summary": "Wrong patch", "unified_diff": BAD_PATCH}
            ),
            # During REPAIR, model asks to read file first via tool_calls:
            json.dumps(
                {
                    "action": "tool_calls",
                    "summary": "Read calculator.py before patching",
                    "tool_calls": [{"name": "read_file", "args": {"path": "calculator.py"}}],
                }
            ),
            # Next EDIT turn applies the corrected patch from `return a * b` to `return a + b`:
            json.dumps(
                {
                    "action": "apply_patch",
                    "summary": "Fix add() after reading",
                    "unified_diff": (
                        "--- a/calculator.py\n+++ b/calculator.py\n@@ -4,7 +4,7 @@\n"
                        " def add(a: int, b: int) -> int:\n"
                        "     # Intentional bug: subtracts instead of adding.\n"
                        "-    return a * b\n+    return a + b\n"
                    ),
                }
            ),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        verdict = runner.run(
            "Fix add() in calculator.py",
            mode=RunMode.AUTO,
            verify_command=f'"{sys.executable}" -m pytest -q',
        )
    finally:
        runner.close()
    assert verdict.status == VerdictStatus.VERIFIED_PASS
    assert verdict.repairs_used == 1


def test_rollback_on_fail_restores_original_file(tmp_path: Path) -> None:
    repo = _clone_fixture(TOY_FAIL, tmp_path / "repo_rollback")
    original = (repo / "calculator.py").read_text(encoding="utf-8")
    cfg = ForgeConfig(max_steps=20, max_repairs=0, rollback_on_fail=True)
    gw = _make_gateway(
        [
            json.dumps({"action": "plan", "summary": "Try", "plan": ["Patch"]}),
            json.dumps({"action": "apply_patch", "summary": "Wrong", "unified_diff": BAD_PATCH}),
        ]
    )
    runner = AgentRunner(config=cfg, repo_root=repo, gateway=gw)
    try:
        verdict = runner.run(
            "Fix add()",
            mode=RunMode.AUTO,
            verify_command=f'"{sys.executable}" -m pytest -q',
        )
    finally:
        runner.close()
    assert verdict.status == VerdictStatus.FAILED
    assert (repo / "calculator.py").read_text(encoding="utf-8") == original


def test_doctor_handles_invalid_config_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORGE_MODE", "not_a_real_mode")
    cli = CliRunner()
    res = cli.invoke(app, ["doctor", "--repo", str(tmp_path), "--no-connectivity"])
    assert res.exit_code == 5
    assert "Forge Doctor" in res.output
    assert "Configuration" in res.output
