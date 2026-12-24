"""Unit tests for Phase 7: 20-task suite structure and deterministic offline eval mode."""

from __future__ import annotations

from pathlib import Path

from forge.config import ForgeConfig
from forge.eval.offline import build_offline_gateway
from forge.eval.report import render_eval_markdown
from forge.eval.runner import load_eval_tasks, run_eval_suite


def test_task_suite_has_twenty_python_tasks() -> None:
    root = Path(__file__).resolve().parents[2]
    tasks = load_eval_tasks(root / "tasks")
    assert len(tasks) == 20
    ids = [t.id for t in tasks]
    assert len(set(ids)) == 20
    assert any(t.repo_fixture.endswith("real_service_pkg") for t in tasks)


def test_offline_eval_tags_mode_and_runs_real_loop(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    cfg = ForgeConfig(forge_dir=".forge", max_steps=15, max_repairs=2)
    report = run_eval_suite(
        root / "tasks",
        base_config=cfg,
        base_dir=root,
        limit=3,
        gateway_factory=build_offline_gateway,
        keep_traces=False,
        provider_error_retries=0,
        mode="offline_scripted",
    )
    assert report.mode == "offline_scripted"
    assert report.total == 3
    assert report.passed == 3
    md = render_eval_markdown(report)
    assert "offline_scripted — NOT a live LLM benchmark" in md
