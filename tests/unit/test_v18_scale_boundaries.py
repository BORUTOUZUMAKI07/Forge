"""Unit tests for v18 shell=False pipelines and Windows Job Object containment."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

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
