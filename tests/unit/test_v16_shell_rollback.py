"""Unit tests for Phase 5: shell=False for simple commands and opt-in untracked rollback."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from forge.agent.rollback import RollbackManager
from forge.safety.workspace import WorkspaceJail
from forge.tools.shell import _can_run_without_shell, build_sanitized_env, run_subprocess_command


def test_can_run_without_shell_classifies_simple_vs_compound() -> None:
    env = build_sanitized_env()
    # Simple command invoking current python executable should use shell=False argv.
    simple = _can_run_without_shell(f'"{sys.executable}" --version', env)
    assert simple is not None
    assert len(simple) == 2
    assert simple[1] == "--version"

    # Compound commands and redirections must stay on shell=True.
    assert _can_run_without_shell("echo a && echo b", env) is None
    assert _can_run_without_shell("echo a | cat", env) is None
    assert _can_run_without_shell("echo a > out.txt", env) is None
    assert _can_run_without_shell("cd subdir", env) is None


def test_run_subprocess_command_uses_shell_false_for_simple_command(
    tmp_path: Path, monkeypatch: Any
) -> None:
    recorded_shell_flags: list[bool] = []
    import subprocess

    real_popen = subprocess.Popen

    def _spy_popen(*args: Any, **kwargs: Any) -> Any:
        recorded_shell_flags.append(bool(kwargs.get("shell", False)))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    res = run_subprocess_command(
        f'"{sys.executable}" -V',
        cwd=str(tmp_path),
        timeout_seconds=10.0,
        max_output_chars=2000,
    )
    assert res.exit_code == 0
    assert recorded_shell_flags == [False]


def test_rollback_untracked_shell_files_is_opt_in(tmp_path: Path) -> None:
    jail = WorkspaceJail(tmp_path)
    created = tmp_path / "generated_by_shell.txt"
    created.write_text("temp output\n", encoding="utf-8")

    # Default: do NOT delete untracked shell files.
    rb_safe = RollbackManager(jail, clean_untracked=False)
    rb_safe.record_shell_untracked(["generated_by_shell.txt"])
    restored_safe = rb_safe.rollback()
    assert restored_safe == []
    assert created.is_file()

    # Opt-in: delete confirmed newly created untracked shell files.
    rb_clean = RollbackManager(jail, clean_untracked=True)
    rb_clean.record_shell_untracked(["generated_by_shell.txt"])
    restored_clean = rb_clean.rollback()
    assert restored_clean == ["generated_by_shell.txt"]
    assert not created.exists()


def test_split_safe_and_chain_runs_segments_without_shell(tmp_path: Path, monkeypatch: Any) -> None:
    import subprocess

    from forge.tools.shell import _split_safe_and_chain

    env = build_sanitized_env()
    assert _split_safe_and_chain(f'"{sys.executable}" -V && "{sys.executable}" -V', env) is not None
    assert _split_safe_and_chain(f'"{sys.executable}" -V && echo hi | cat', env) is None

    shell_flags: list[bool] = []
    real_popen = subprocess.Popen

    def _spy_popen(*args: Any, **kwargs: Any) -> Any:
        shell_flags.append(bool(kwargs.get("shell", False)))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    res = run_subprocess_command(
        f'"{sys.executable}" -V && "{sys.executable}" -V',
        cwd=str(tmp_path),
        timeout_seconds=10.0,
        max_output_chars=2000,
    )
    assert res.exit_code == 0
    assert shell_flags == [False, False]
