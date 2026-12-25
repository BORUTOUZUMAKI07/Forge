"""Container-isolated command sandbox backed by Docker (opt-in, zero network by default)."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import time
from pathlib import Path

from forge.errors import ForgeError
from forge.safety.redact import redact_text
from forge.tools.base import tail_text
from forge.types import CommandExecution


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
        """Return True if the `docker` CLI binary is installed and reachable."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        try:
            proc = subprocess.run(
                [docker_bin, "info"],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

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
        timed_out = False
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
            exit_code = proc.returncode
            stdout = redact_text(proc.stdout or "")
            stderr = redact_text(proc.stderr or "")
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = -1
            stdout = ""
            stderr = f"Container command timed out after {timeout_seconds}s."
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["docker", "kill", container_name],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )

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
