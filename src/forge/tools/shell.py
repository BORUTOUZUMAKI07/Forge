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
        cur_dir = Path(cwd).resolve()
        # Walk up from cwd (up to 8 levels) so subdirectory commands still find repo-root `.venv`.
        for _ in range(8):
            found = False
            for venv_name in (".venv", "venv"):
                venv_root = cur_dir / venv_name
                bin_dir = venv_root / ("Scripts" if os.name == "nt" else "bin")
                if bin_dir.is_dir():
                    repo_bin = str(bin_dir)
                    env["VIRTUAL_ENV"] = str(venv_root)
                    found = True
                    break
            if found or cur_dir.parent == cur_dir:
                break
            cur_dir = cur_dir.parent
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
    if os.name == "nt" and ('\\"' in stripped or "\\'" in stripped):
        return None
    try:
        raw_argv = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not raw_argv:
        return None
    if os.name == "nt":
        # Reject tokens with embedded quotes (e.g. --flag="a b") that shlex(posix=False) splits incorrectly.
        for tok in raw_argv:
            inner = _strip_outer_quotes(tok)
            if '"' in inner or (
                (tok.startswith('"') and not tok.endswith('"'))
                or (tok.endswith('"') and not tok.startswith('"'))
            ):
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


def _split_top_level_operators(
    command: str,
) -> list[tuple[str, str]] | None:
    """Split `command` on unquoted top-level `&&`, `||`, `;` into `(op_before, segment)` pairs.

    Returns None when quotes are unbalanced.
    """
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    quote: str | None = None
    prev_op = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and os.name != "nt" and i + 1 < n:
                i += 1
                buf.append(command[i])
            i += 1
            continue
        if ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if command[i : i + 2] in {"&&", "||"}:
            seg = "".join(buf).strip()
            if not seg:
                return None
            segments.append((prev_op, seg))
            prev_op = command[i : i + 2]
            buf.clear()
            i += 2
            continue
        if ch == ";":
            seg = "".join(buf).strip()
            if not seg:
                return None
            segments.append((prev_op, seg))
            prev_op = ";"
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    if quote is not None:
        return None
    tail = "".join(buf).strip()
    if not tail:
        return None
    segments.append((prev_op, tail))
    return segments


def _split_safe_command_chain(
    command: str, env: dict[str, str]
) -> list[tuple[str, list[list[str]]]] | None:
    """Split quote-aware `&&`, `||`, `;` chains (including `|` pipeline stages) for `shell=False`."""
    if not any(op in command for op in ("&&", "||", ";")):
        return None
    raw_segments = _split_top_level_operators(command)
    if raw_segments is None or len(raw_segments) < 2:
        return None
    parsed: list[tuple[str, list[list[str]]]] = []
    for op_before, seg in raw_segments:
        pipe_stages = _split_safe_pipeline(seg, env)
        if pipe_stages is not None:
            parsed.append((op_before, pipe_stages))
            continue
        argv = _can_run_without_shell(seg, env)
        if argv is None:
            return None
        parsed.append((op_before, [argv]))
    return parsed


def _split_safe_and_chain(command: str, env: dict[str, str]) -> list[list[str]] | None:
    """Split simple `cmd1 && cmd2` chains where every segment runs with `shell=False`."""
    parsed = _split_safe_command_chain(command, env)
    if parsed is None:
        return None
    if any(op not in {"", "&&"} or len(stages) != 1 for op, stages in parsed):
        return None
    return [stages[0] for _, stages in parsed]


def _split_safe_pipeline(command: str, env: dict[str, str]) -> list[list[str]] | None:
    """Split quote-aware `cmd1 | cmd2` pipelines where every stage runs with `shell=False`."""
    if "|" not in command or "||" in command or "&&" in command:
        return None
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and os.name != "nt" and i + 1 < len(command):
                i += 1
                buf.append(command[i])
        elif ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
        elif ch == "|":
            seg = "".join(buf).strip()
            if not seg:
                return None
            parts.append(seg)
            buf.clear()
        else:
            buf.append(ch)
        i += 1
    if quote is not None:
        return None
    tail = "".join(buf).strip()
    if not tail:
        return None
    parts.append(tail)
    if len(parts) < 2:
        return None
    stages: list[list[str]] = []
    for part in parts:
        argv = _can_run_without_shell(part, env)
        if argv is None:
            return None
        stages.append(argv)
    return stages


def _parse_safe_redirection(
    command: str, *, cwd: str, env: dict[str, str]
) -> tuple[list[str], Path | None, str, bool] | None:
    """Parse simple single-command trailing `2>&1` and `>`/`>>` redirection for `shell=False`.

    Returns `(argv, out_path, mode, merge_stderr)` or `None` if unsupported/unsafe.
    Only permits output targets strictly inside `cwd` and not blocked by path policy.
    """
    import re

    from forge.safety.path_policy import is_protected_write_path, is_sensitive_read_path

    stripped = command.strip()
    if not stripped or any(
        op in stripped for op in ("&&", "||", ";", "|", "<", "`", "$", "%", "^", "\n", "\r")
    ):
        return None
    if "2>&1" not in stripped and ">" not in stripped:
        return None
    merge_stderr = False
    work = stripped
    m_merge = re.search(r"\s+2>&1\s*$", work)
    if m_merge:
        merge_stderr = True
        work = work[: m_merge.start()].strip()
    out_path: Path | None = None
    out_mode = "w"
    if ">" in work:
        # Reject complex multi-redirects or fd-specific redirects (e.g. `2>`) here.
        if (
            re.search(r"\d>", work)
            or work.count(">>") > 1
            or (">>" not in work and work.count(">") > 1)
        ):
            return None
        sep = ">>" if ">>" in work else ">"
        cmd_part, target_part = work.rsplit(sep, 1)
        target_raw = target_part.strip()
        if not cmd_part.strip() or not target_raw:
            return None
        try:
            target_tokens = shlex.split(target_raw, posix=(os.name != "nt"))
        except ValueError:
            return None
        if len(target_tokens) != 1:
            return None
        rel_target = _strip_outer_quotes(target_tokens[0])
        base = Path(cwd).resolve()
        candidate = (base / rel_target).resolve()
        try:
            rel_posix = candidate.relative_to(base).as_posix()
        except ValueError:
            return None
        if is_sensitive_read_path(rel_posix):
            return None
        blocked, _ = is_protected_write_path(rel_posix)
        if blocked:
            return None
        out_path = candidate
        out_mode = "a" if sep == ">>" else "w"
        work = cmd_part.strip()
    if not merge_stderr and out_path is None:
        return None
    argv = _can_run_without_shell(work, env)
    if argv is None:
        return None
    return argv, out_path, out_mode, merge_stderr


def _exec_safe_redirected(
    argv: list[str],
    *,
    out_path: Path | None,
    out_mode: str,
    merge_stderr: bool,
    cwd: str,
    sub_env: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str, str, bool]:
    """Run a single `shell=False` command with safe stdout redirection / `2>&1` merging."""
    kwargs: dict[str, Any] = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    timed_out = False
    out_fh: Any = None
    try:
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_fh = out_path.open(out_mode, encoding="utf-8", errors="replace")
        stdout_target: Any = out_fh if out_fh is not None else subprocess.PIPE
        stderr_target: Any = subprocess.STDOUT if merge_stderr else subprocess.PIPE
        with WindowsJobObject() as job:
            proc = subprocess.Popen(  # nosec B602
                argv,
                shell=False,
                cwd=cwd,
                env=sub_env,
                stdout=stdout_target,
                stderr=stderr_target,
                text=True,
                encoding="utf-8",
                errors="replace",
                **kwargs,
            )
            job.assign_pid(proc.pid)
            try:
                stdout_val, stderr_val = proc.communicate(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                job.terminate()
                _kill_process_tree(proc.pid)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.kill()
                try:
                    stdout_val, stderr_val = proc.communicate(timeout=3.0)
                except subprocess.TimeoutExpired:
                    stdout_val, stderr_val = "", ""
            return (
                proc.returncode if proc.returncode is not None else -1,
                stdout_val or "",
                stderr_val or "",
                timed_out,
            )
    finally:
        if out_fh is not None:
            with contextlib.suppress(OSError):
                out_fh.close()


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
        all_joined = True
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
            max_buf = 200_000
            stderr_bufs: list[list[str]] = [[] for _ in procs]
            stdout_buf: list[str] = []
            stdout_len = 0
            buf_lock = threading.Lock()
            readers: list[threading.Thread] = []

            def _drain(stream: Any, bucket: list[str], len_box: list[int] | None) -> None:
                nonlocal stdout_len
                if stream is None:
                    return
                with contextlib.suppress(OSError, ValueError):
                    while True:
                        chunk = stream.read(8192)
                        if not chunk:
                            break
                        with buf_lock:
                            bucket.append(chunk)
                            if len_box is not None:
                                len_box[0] += len(chunk)
                                while len_box[0] > max_buf and len(bucket) > 1:
                                    len_box[0] -= len(bucket.pop(0))
                            else:
                                stdout_len += len(chunk)
                                while stdout_len > max_buf and len(bucket) > 1:
                                    stdout_len -= len(bucket.pop(0))

            for idx, p in enumerate(procs):
                all_joined = False
                t_err = threading.Thread(
                    target=_drain, args=(p.stderr, stderr_bufs[idx], [0]), daemon=True
                )
                t_err.start()
                readers.append(t_err)
                if idx == len(procs) - 1:
                    t_out = threading.Thread(
                        target=_drain, args=(p.stdout, stdout_buf, None), daemon=True
                    )
                    t_out.start()
                    readers.append(t_out)

            timeout_note = ""
            for idx in range(len(procs) - 1, -1, -1):
                p = procs[idx]
                remaining = max(0.01, deadline - time.monotonic())
                try:
                    p.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    job.terminate()
                    for kp in procs:
                        if kp.poll() is None:
                            _kill_process_tree(kp.pid)
                            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                                kp.kill()
                                kp.wait(timeout=2.0)
                    timeout_note = f"\nPipeline timed out after {timeout_seconds}s."
                    break

            all_joined = True
            for t in readers:
                t.join(timeout=1.0)
                if t.is_alive():
                    all_joined = False
            with buf_lock:
                raw_out = "".join(stdout_buf)
                stderr_text = "".join("".join(parts) for parts in stderr_bufs) + timeout_note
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
                # Only close pipes when reader threads have exited; otherwise closing a
                # BufferedReader blocked in read() can deadlock on Python's internal lock.
                if all_joined:
                    for pipe in (p.stdout, p.stderr, p.stdin):
                        if pipe is not None:
                            with contextlib.suppress(OSError):
                                pipe.close()
                elif p.stdin is not None:
                    with contextlib.suppress(OSError):
                        p.stdin.close()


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
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)
                raw_out, raw_err = "", ""
            stdout = redact_text(raw_out or "")
            stderr = redact_text((raw_err or "") + f"\nCommand timed out after {timeout_seconds}s.")
        finally:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    _kill_process_tree(proc.pid)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()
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
    safe_chain = _split_safe_command_chain(command, sub_env)
    safe_pipe = None if safe_chain is not None else _split_safe_pipeline(command, sub_env)
    safe_redir = (
        None
        if (safe_chain is not None or safe_pipe is not None)
        else _parse_safe_redirection(command, cwd=cwd, env=sub_env)
    )
    if safe_redir is not None:
        r_argv, r_out, r_mode, r_merge = safe_redir
        exit_code, stdout, stderr, timed_out = _exec_safe_redirected(
            r_argv,
            out_path=r_out,
            out_mode=r_mode,
            merge_stderr=r_merge,
            cwd=cwd,
            sub_env=sub_env,
            timeout_seconds=timeout_seconds,
        )
    elif safe_pipe is not None:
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
        for op_before, stages in safe_chain:
            if op_before == "&&" and exit_code != 0:
                continue
            if op_before == "||" and exit_code == 0:
                continue
            remaining = max(0.01, deadline - time.monotonic())
            if len(stages) > 1:
                exit_code, s_out, s_err, timed_out = _exec_safe_pipeline(
                    stages,
                    cwd=cwd,
                    sub_env=sub_env,
                    timeout_seconds=remaining,
                )
            else:
                exit_code, s_out, s_err, timed_out = _exec_single_popen(
                    stages[0],
                    use_shell=False,
                    cwd=cwd,
                    sub_env=sub_env,
                    timeout_seconds=remaining,
                )
            if s_out:
                out_parts.append(s_out)
            if s_err:
                err_parts.append(s_err)
            if timed_out:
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
