"""Unit tests for v18 boundary upgrades: shell=False pipelines, Win Job Objects, OIDC release, OSS bench."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from forge.sandbox.win_job import WindowsJobObject, is_windows_job_supported
from forge.tools.shell import _split_safe_pipeline, build_sanitized_env, run_subprocess_command


def test_split_safe_pipeline_executes_stages_without_shell(
    tmp_path: Path, monkeypatch: Any
) -> None:
    env = build_sanitized_env()
    cmd = (
        f'"{sys.executable}" -c "print(\'hello\')" | '
        f'"{sys.executable}" -c "print(__import__(\'sys\').stdin.read().strip().upper())"'
    )
    stages = _split_safe_pipeline(cmd, env)
    assert stages is not None and len(stages) == 2
    assert _split_safe_pipeline("echo a || echo b", env) is None
    assert _split_safe_pipeline("echo a && echo b | cat", env) is None

    shell_flags: list[bool] = []
    real_popen = subprocess.Popen

    def _spy_popen(*args: Any, **kwargs: Any) -> Any:
        shell_flags.append(bool(kwargs.get("shell", False)))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    res = run_subprocess_command(
        cmd, cwd=str(tmp_path), timeout_seconds=10.0, max_output_chars=2000
    )
    assert res.exit_code == 0
    assert shell_flags == [False, False]
    assert res.stdout_tail.strip() == "HELLO"


def test_windows_job_object_lifecycle() -> None:
    with WindowsJobObject(max_process_memory_bytes=256 * 1024 * 1024) as job:
        assert job.active == is_windows_job_supported()
        if os.name == "nt":
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            try:
                job.assign_pid(proc.pid)
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
    assert not job.active


def test_release_workflow_uses_oidc_trusted_publishing() -> None:
    wf_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"
    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    pub = data["jobs"]["publish-pypi"]
    assert pub["permissions"]["id-token"] == "write"
    assert "refs/tags/v" in pub["if"]
    assert any(
        str(s.get("uses", "")).startswith("pypa/gh-action-pypi-publish@") for s in pub["steps"]
    )


def test_oss_bench_manifest_dry_run(tmp_path: Path) -> None:
    manifest = tmp_path / "oss.yaml"
    manifest.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "demo_oss",
                    "repo": str(tmp_path),
                    "task": "Fix sample issue",
                    "verify_command": "python -m pytest -q",
                }
            ]
        ),
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[2] / "scripts" / "bench_oss.py"
    proc = subprocess.run(
        [sys.executable, str(script), str(manifest), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "dry_run"
    assert payload["valid"] is True
    assert payload["task_ids"] == ["demo_oss"]
