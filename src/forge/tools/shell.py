"""Shell command execution tool guarded by command policy and approval prompts."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from forge.errors import CommandBlockedError
from forge.safety.policy import evaluate_command_policy
from forge.safety.redact import redact_text
from forge.sandbox.win_job import WindowsJobObject
from forge.tools.base import Tool, ToolContext, tail_text
from forge.types import CommandExecution, ToolMeta, ToolResult

_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "OS",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "VIRTUAL_ENV",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "UV_CACHE_DIR",
)


def build_sanitized_env(
    *,
    allow_keys: Iterable[str] | None = None,
    include_pythonpath: bool = False,
    cwd: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Return a minimal subprocess environment without leaking secret-laden env vars."""
    allowed = set(_SAFE_ENV_KEYS)
    if include_pythonpath:
        allowed.add("PYTHONPATH")
    if allow_keys:
        allowed.update(allow_keys)
    env: dict[str, str] = {}
    for key in allowed:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    # Prefer the target repo's own virtual environment (`.venv` or `venv`) before
    # Forge's running interpreter dir so `pytest`/`ruff`/`mypy` execute against the
    # project under edit rather than global Python or Forge's isolated tool venv.
    repo_bin: str | None = None
    if cwd is not None:
        cwd_path = Path(cwd)
        for venv_name in (".venv", "venv"):
            venv_root = cwd_path / venv_name
            bin_dir = venv_root / ("Scripts" if os.name == "nt" else "bin")
            if bin_dir.is_dir():
                repo_bin = str(bin_dir)
                env["VIRTUAL_ENV"] = str(venv_root)
                break
    cur_path = env.get("PATH", "")
    parts = cur_path.split(os.pathsep) if cur_path else []
    py_dir = os.path.dirname(sys.executable)
    if py_dir and py_dir not in parts:
        parts.insert(0, py_dir)
    if repo_bin:
        parts = [p for p in parts if p != repo_bin]
        parts.insert(0, repo_bin)
    if parts:
        env["PATH"] = os.pathsep.join(parts)
    # Enforce UTF-8 output consistently on Windows and POSIX.
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # Avoid stale .pyc bytecode collisions when Forge patches a file to the same
    # byte length within the same filesystem mtime second during verify/repair loops.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


_SHELL_META_CHARS = ("&&", "||", ";", "|", ">", "<", "$", "`", "%", "^", "\n", "\r")
_WINDOWS_BUILTINS: frozenset[str] = frozenset(
    {
        "assoc",
        "call",
        "cd",
        "chdir",
        "cls",
        "copy",
        "del",
        "dir",
        "echo",
        "erase",
        "exit",
        "for",
        "ftype",
        "if",
        "md",
        "mkdir",
        "move",
        "path",
        "popd",
        "pushd",
        "rd",
        "ren",
        "rename",
        "rmdir",
        "set",
        "setlocal",
        "start",
        "type",
        "ver",
        "vol",
        "where",
    }
)
_POSIX_BUILTINS: frozenset[str] = frozenset(
    {
        ".",
        "alias",
        "bg",
        "cd",
        "command",
        "echo",
        "eval",
        "exec",
        "export",
        "fg",
        "hash",
        "jobs",
        "printf",
        "pwd",
        "read",
        "set",
        "source",
        "test",
        "trap",
        "type",
        "ulimit",
        "umask",
        "unalias",
        "unset",
    }
)


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _can_run_without_shell(command: str, env: dict[str, str]) -> list[str] | None:
    """Parse simple single commands into argv so Popen can run with `shell=False`."""
    stripped = command.strip()
    if not stripped:
        return None
    if any(meta in stripped for meta in _SHELL_META_CHARS):
        return None
    try:
        raw_argv = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not raw_argv:
        return None
    argv = [_strip_outer_quotes(tok) for tok in raw_argv] if os.name == "nt" else raw_argv
    head = argv[0].lower() if os.name == "nt" else argv[0]
    builtins = _WINDOWS_BUILTINS if os.name == "nt" else _POSIX_BUILTINS
    if head in builtins:
        return None
    resolved = shutil.which(argv[0], path=env.get("PATH"))
    if not resolved:
        return None
    if os.name == "nt" and resolved.lower().endswith((".bat", ".cmd")):
        return None
    argv[0] = resolved
    return argv


def _kill_process_tree(pid: int) -> None:
    """Terminate a timed-out subprocess and its child processes on Windows and POSIX."""
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
    else:
        import signal

        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if callable(killpg) and callable(getpgid):
            with contextlib.suppress(OSError):
                killpg(getpgid(pid), sigkill)


def _split_safe_and_chain(command: str, env: dict[str, str]) -> list[list[str]] | None:
    """Split simple `cmd1 && cmd2` chains where every segment runs with `shell=False`."""
    if "&&" not in command:
        return None
    parts = [p.strip() for p in command.split("&&")]
    if len(parts) < 2 or any(not p for p in parts):
        return None
    argvs: list[list[str]] = []
    for part in parts:
        argv = _can_run_without_shell(part, env)
        if argv is None:
            return None
        argvs.append(argv)
    return argvs


def _split_safe_pipeline(command: str, env: dict[str, str]) -> list[list[str]] | None:
    """Split simple `cmd1 | cmd2` pipelines where every stage runs with `shell=False`."""
    if "|" not in command or "||" in command or "&&" in command:
        return None
    parts = [p.strip() for p in command.split("|")]
    if len(parts) < 2 or any(not p for p in parts):
        return None
    stages: list[list[str]] = []
    for part in parts:
        argv = _can_run_without_shell(part, env)
        if argv is None:
            return None
        stages.append(argv)
    return stages


def _exec_safe_pipeline(
    stages: list[list[str]],
    *,
    cwd: str,
    sub_env: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str, str, bool]:
    """Execute a multi-stage `shell=False` pipeline with timeout, tree kill, and redaction."""
    kwargs: dict[str, Any] = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    procs: list[subprocess.Popen[str]] = []
    timed_out = False
    with WindowsJobObject() as job:
        prev_stdout: Any = None
        try:
            for idx, argv in enumerate(stages):
                is_last = idx == len(stages) - 1
                proc = subprocess.Popen(  # nosec B602
                    argv,
                    shell=False,
                    cwd=cwd,
                    env=sub_env,
                    stdin=prev_stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    **kwargs,
                )
                job.assign_pid(proc.pid)
                procs.append(proc)
                if prev_stdout is not None:
                    with contextlib.suppress(OSError):
                        prev_stdout.close()
                prev_stdout = None if is_last else proc.stdout

            deadline = time.monotonic() + max(0.0, timeout_seconds)
            stderr_parts: list[list[str]] = [[] for _ in procs]
            stdout_parts: list[str] = []
            readers: list[threading.Thread] = []

            def _drain(stream: Any, bucket: list[str]) -> None:
                if stream is None:
                    return
                with contextlib.suppress(OSError, ValueError):
                    while True:
                        chunk = stream.read(8192)
                        if not chunk:
                            break
                        bucket.append(chunk)

            for idx, p in enumerate(procs):
                t_err = threading.Thread(
                    target=_drain, args=(p.stderr, stderr_parts[idx]), daemon=True
                )
                t_err.start()
                readers.append(t_err)
                if idx == len(procs) - 1:
                    t_out = threading.Thread(
                        target=_drain, args=(p.stdout, stdout_parts), daemon=True
                    )
                    t_out.start()
                    readers.append(t_out)

            for idx in range(len(procs) - 1, -1, -1):
                p = procs[idx]
                remaining = max(0.01, deadline - time.monotonic())
                try:
                    p.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    job.terminate()
                    for kp in procs:
                        _kill_process_tree(kp.pid)
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            kp.kill()
                    stderr_parts[idx].append(f"\nPipeline timed out after {timeout_seconds}s.")
                    break

            for t in readers:
                t.join(timeout=max(0.05, min(2.0, deadline - time.monotonic())))
            raw_out = "".join(stdout_parts)
            stderr_text = "".join("".join(parts) for parts in stderr_parts)
            exit_code = (
                -1
                if timed_out
                else (procs[-1].returncode if procs[-1].returncode is not None else -1)
            )
            return exit_code, redact_text(raw_out), redact_text(stderr_text), timed_out
        finally:
            for p in procs:
                if p.poll() is None:
                    with contextlib.suppress(OSError):
                        _kill_process_tree(p.pid)
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        p.wait(timeout=2.0)
                for pipe in (p.stdout, p.stderr, p.stdin):
                    if pipe is not None:
                        with contextlib.suppress(OSError):
                            pipe.close()


def _exec_single_popen(
    target: list[str] | str,
    *,
    use_shell: bool,
    cwd: str,
    sub_env: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str, str, bool]:
    kwargs: dict[str, Any] = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    with WindowsJobObject() as job:
        proc = subprocess.Popen(  # nosec B602
            target,
            shell=use_shell,
            cwd=cwd,
            env=sub_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
        job.assign_pid(proc.pid)
        timed_out = False
        try:
            raw_out, raw_err = proc.communicate(timeout=timeout_seconds)
            exit_code = proc.returncode if proc.returncode is not None else -1
            stdout = redact_text(raw_out or "")
            stderr = redact_text(raw_err or "")
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = -1
            job.terminate()
            _kill_process_tree(proc.pid)
            try:
                raw_out, raw_err = proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                raw_out, raw_err = "", ""
            stdout = redact_text(raw_out or "")
            stderr = redact_text((raw_err or "") + f"\nCommand timed out after {timeout_seconds}s.")
        return exit_code, stdout, stderr, timed_out


def run_subprocess_command(
    command: str,
    *,
    cwd: str,
    timeout_seconds: float,
    max_output_chars: int,
    env: dict[str, str] | None = None,
    allow_env_keys: Iterable[str] | None = None,
    include_pythonpath: bool = False,
) -> CommandExecution:
    """Run a shell command with a sanitized env and terminate the full tree on timeout."""
    start = time.perf_counter()
    timed_out = False
    sub_env = (
        env
        if env is not None
        else build_sanitized_env(
            allow_keys=allow_env_keys,
            include_pythonpath=include_pythonpath,
            cwd=cwd,
        )
    )
    safe_chain = _split_safe_and_chain(command, sub_env)
    safe_pipe = None if safe_chain is not None else _split_safe_pipeline(command, sub_env)
    if safe_pipe is not None:
        exit_code, stdout, stderr, timed_out = _exec_safe_pipeline(
            safe_pipe,
            cwd=cwd,
            sub_env=sub_env,
            timeout_seconds=timeout_seconds,
        )
    elif safe_chain is not None:
        out_parts: list[str] = []
        err_parts: list[str] = []
        exit_code = 0
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        for seg_argv in safe_chain:
            remaining = max(0.01, deadline - time.monotonic())
            exit_code, s_out, s_err, timed_out = _exec_single_popen(
                seg_argv,
                use_shell=False,
                cwd=cwd,
                sub_env=sub_env,
                timeout_seconds=remaining,
            )
            if s_out:
                out_parts.append(s_out)
            if s_err:
                err_parts.append(s_err)
            if timed_out or exit_code != 0:
                break
        stdout = "".join(out_parts)
        stderr = "".join(err_parts)
    else:
        direct_argv = _can_run_without_shell(command, sub_env)
        exit_code, stdout, stderr, timed_out = _exec_single_popen(
            direct_argv if direct_argv is not None else command,
            use_shell=(direct_argv is None),
            cwd=cwd,
            sub_env=sub_env,
            timeout_seconds=timeout_seconds,
        )

    duration_ms = int((time.perf_counter() - start) * 1000)
    combined_raw = stdout + ("\n" + stderr if stderr else "")
    stdout_tail, out_trunc = tail_text(stdout, max_output_chars)
    stderr_tail, err_trunc = tail_text(stderr, max_output_chars)
    combined_tail, comb_trunc = tail_text(combined_raw.strip(), max_output_chars)

    return CommandExecution(
        command=redact_text(command),
        cwd=cwd,
        exit_code=exit_code,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        combined_tail=combined_tail,
        duration_ms=duration_ms,
        truncated=out_trunc or err_trunc or comb_trunc,
        timed_out=timed_out,
    )


class RunCommandTool(Tool):
    name = "run_command"
    description = "Run a shell command inside the repository subject to SAFE/ASK/BLOCKED policy."
    mutating = False  # Policy evaluates per command.

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "cmd": {"type": "string"},
                "cwd": {"type": "string", "default": "."},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 600,
                    "default": 120,
                },
            },
            "required": ["cmd"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        command = str(args.get("cmd", "")).strip()
        if not command:
            return ToolResult(ok=False, error="cmd is required")
        raw_cwd = str(args.get("cwd") or ".")
        timeout = max(1.0, min(float(args.get("timeout_seconds") or 120), 600.0))

        resolved_cwd = ctx.jail.resolve(raw_cwd, must_exist=True)
        if not resolved_cwd.is_dir():
            return ToolResult(ok=False, error=f"cwd is not a directory: {raw_cwd}")

        decision = evaluate_command_policy(
            command,
            mode=ctx.mode,
            allow_network_commands=ctx.config.allow_network_commands,
            auto_approve_safe_commands=ctx.config.auto_approve_safe_commands,
            explicit_approve_ask=ctx.explicit_approve_ask,
            permissions=ctx.permissions,
        )
        if not decision.allowed:
            raise CommandBlockedError(
                f"Command blocked by policy ({decision.command_class.value}): {decision.reason}"
            )
        if decision.requires_approval and not ctx.approvals.approve_command(
            command, decision.reason
        ):
            return ToolResult(
                ok=False,
                error=f"Command denied by user or non-interactive policy ({decision.reason}).",
            )

        if ctx.docker_sandbox is not None:
            rel_cwd = ctx.jail.relative(resolved_cwd)
            execution = ctx.docker_sandbox.run(
                command,
                workdir_rel=rel_cwd or ".",
                timeout_seconds=timeout,
                max_output_chars=ctx.max_output_chars,
            )
        else:
            execution = run_subprocess_command(
                command,
                cwd=str(resolved_cwd),
                timeout_seconds=timeout,
                max_output_chars=ctx.max_output_chars,
            )
        return ToolResult(
            ok=execution.exit_code == 0 and not execution.timed_out,
            data=execution.model_dump(),
            error=(
                f"Command timed out after {timeout:.0f}s"
                if execution.timed_out
                else (
                    f"Command exited with code {execution.exit_code}"
                    if execution.exit_code != 0
                    else None
                )
            ),
            meta=ToolMeta(truncated=execution.truncated),
        )
