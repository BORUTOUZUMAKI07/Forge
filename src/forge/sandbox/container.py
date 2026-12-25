"""Container-isolated command sandbox backed by Docker (opt-in, zero network by default)."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from forge.errors import ForgeError
from forge.safety.redact import redact_text
from forge.tools.base import tail_text
from forge.types import CommandExecution

_DOCKER_AVAIL_CACHE: tuple[float, bool] | None = None
_DOCKER_CACHE_LOCK = threading.Lock()


def _run_bounded_command(
    argv: list[str],
    *,
    timeout_seconds: float,
    max_output_chars: int,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    on_timeout: Any = None,
) -> tuple[int, str, str, bool]:
    """Run subprocess while retaining only bounded stdout/stderr tail windows in RAM."""
    max_buf = max(4096, max_output_chars * 4)
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out_buf: list[str] = []
    err_buf: list[str] = []
    lock = threading.Lock()

    def _drain(stream: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        total = 0
        with contextlib.suppress(OSError, ValueError):
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                with lock:
                    bucket.append(chunk)
                    total += len(chunk)
                    while total > max_buf and len(bucket) > 1:
                        total -= len(bucket.pop(0))

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_seconds)
        exit_code = proc.returncode if proc.returncode is not None else -1
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = -1
        if callable(on_timeout):
            with contextlib.suppress(Exception):
                on_timeout()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.kill()
            proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.wait(timeout=2.0)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    if not t_out.is_alive() and proc.stdout is not None:
        with contextlib.suppress(OSError):
            proc.stdout.close()
    if not t_err.is_alive() and proc.stderr is not None:
        with contextlib.suppress(OSError):
            proc.stderr.close()
    with lock:
        stdout = redact_text("".join(out_buf))
        stderr = redact_text("".join(err_buf))
    return exit_code, stdout, stderr, timed_out


class DockerSandbox:
    """Executes shell commands inside an ephemeral, network-isolated Docker container."""

    def __init__(
        self,
        repo_root: Path,
        *,
        image: str = "python:3.12-slim",
        network_enabled: bool = False,
        memory_limit: str = "512m",
        cpus: str = "1.0",
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.image = image
        self.network_enabled = network_enabled
        self.memory_limit = memory_limit
        self.cpus = cpus

    @staticmethod
    def is_available() -> bool:
        """Return True if the `docker` CLI binary is installed and reachable (30s cache)."""
        global _DOCKER_AVAIL_CACHE
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        now = time.monotonic()
        with _DOCKER_CACHE_LOCK:
            if _DOCKER_AVAIL_CACHE is not None and (now - _DOCKER_AVAIL_CACHE[0]) < 30.0:
                return _DOCKER_AVAIL_CACHE[1]
        ok = False
        try:
            proc = subprocess.run(
                [docker_bin, "info"],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        with _DOCKER_CACHE_LOCK:
            _DOCKER_AVAIL_CACHE = (now, ok)
        return ok

    def build_command(
        self, shell_cmd: str, *, workdir_rel: str = ".", container_name: str | None = None
    ) -> list[str]:
        """Build the hardened `docker run` argument vector for shell_cmd."""
        mount = f"{self.repo_root}:/workspace:rw"
        if workdir_rel in {"", "."}:
            container_cwd = "/workspace"
        else:
            target = (self.repo_root / workdir_rel).resolve()
            try:
                rel_safe = target.relative_to(self.repo_root).as_posix()
            except ValueError as exc:
                raise ForgeError(
                    f"Docker sandbox workdir escapes repo root: {workdir_rel!r}",
                    hint="Provide a relative path inside the repository.",
                ) from exc
            container_cwd = "/workspace" if rel_safe in {"", "."} else f"/workspace/{rel_safe}"
        cmd = [
            "docker",
            "run",
            "--rm",
        ]
        if container_name:
            cmd.extend(["--name", container_name])
        cmd.extend(
            [
                "--memory",
                self.memory_limit,
                "--cpus",
                self.cpus,
                "--pids-limit",
                "256",
                "--security-opt",
                "no-new-privileges",
                "--cap-drop",
                "ALL",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=128m",  # nosec B108
                "-v",
                mount,
                "-w",
                container_cwd,
            ]
        )
        if not self.network_enabled:
            cmd.extend(["--network", "none"])
        cmd.extend([self.image, "sh", "-lc", shell_cmd])
        return cmd

    def run(
        self,
        shell_cmd: str,
        *,
        workdir_rel: str = ".",
        timeout_seconds: float = 120.0,
        max_output_chars: int = 20_000,
    ) -> CommandExecution:
        """Run shell_cmd inside an isolated Docker container."""
        import uuid

        if not self.is_available():
            raise ForgeError(
                "Docker sandbox requested but Docker daemon is not available.",
                hint="Start Docker Desktop / daemon, or use --worktree or host execution.",
            )
        container_name = f"forge-{uuid.uuid4().hex[:12]}"
        argv = self.build_command(shell_cmd, workdir_rel=workdir_rel, container_name=container_name)
        start = time.perf_counter()

        def _kill_container() -> None:
            kill_res = subprocess.run(
                ["docker", "kill", container_name],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            if kill_res.returncode != 0:
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )

        exit_code, stdout, stderr, timed_out = _run_bounded_command(
            argv,
            timeout_seconds=timeout_seconds,
            max_output_chars=max_output_chars,
            on_timeout=_kill_container,
        )
        if timed_out:
            stderr = (stderr + f"\nContainer command timed out after {timeout_seconds}s.").strip()

        duration_ms = int((time.perf_counter() - start) * 1000)
        stdout_tail, out_t = tail_text(stdout, max_output_chars)
        stderr_tail, err_t = tail_text(stderr, max_output_chars)
        combined_tail, comb_t = tail_text(
            (stdout + ("\n" + stderr if stderr else "")).strip(), max_output_chars
        )
        container_cwd = (
            "/workspace"
            if workdir_rel in {"", "."}
            else f"/workspace/{workdir_rel.replace('\\', '/').strip('/')}"
        )
        return CommandExecution(
            command=redact_text(shell_cmd),
            cwd=f"docker:{self.image}:{container_cwd}",
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            combined_tail=combined_tail,
            duration_ms=duration_ms,
            truncated=out_t or err_t or comb_t,
            timed_out=timed_out,
        )
