"""Native OS-level sandbox wrapper (bubblewrap on Linux, sandbox-exec on macOS, honest fallback on Windows)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

from forge.errors import ForgeError
from forge.safety.redact import redact_text
from forge.tools.base import tail_text
from forge.types import CommandExecution


def detect_os_sandbox_backend() -> str:
    """Return available native OS sandbox backend name: 'bwrap' | 'sandbox-exec' | 'none'."""
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        return "bwrap"
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "sandbox-exec"
    return "none"


def build_os_sandbox_command(
    command: str,
    *,
    repo_root: Path,
    allow_network: bool = False,
    backend: str | None = None,
) -> list[str] | None:
    """Wrap a shell command inside native OS sandbox args when supported, else return None.

    On Windows (no unprivileged bubblewrap/sandbox-exec), callers should use DockerSandbox
    or policy + sanitized env and clearly label OS isolation as unavailable.
    """
    chosen = backend if backend is not None else detect_os_sandbox_backend()
    root = str(repo_root.resolve())
    if chosen == "bwrap":
        args = [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--tmpfs",
            "/tmp",  # nosec B108
            "--bind",
            root,
            root,
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--die-with-parent",
            "--new-session",
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-ipc",
        ]
        if not allow_network:
            args.append("--unshare-net")
        args.extend(["--chdir", root, "--", "sh", "-c", command])
        return args

    if chosen == "sandbox-exec":
        net_rule = "(allow network*)" if allow_network else "(deny network*)"
        profile = (
            "(version 1) (deny default) (allow process*) (allow file-read*) "
            f'(allow file-write* (subpath (param "ROOT")) (subpath "/tmp")) {net_rule}'
        )
        return ["sandbox-exec", "-D", f"ROOT={root}", "-p", profile, "sh", "-c", command]

    return None


class OSSandbox:
    """Executes shell commands inside native OS sandboxing (bwrap / sandbox-exec).

    Matches `DockerSandbox`'s `run(...)` contract so `RunCommandTool` can use either
    backend uniformly. Raises `ForgeError` cleanly when no native OS sandbox exists
    on the current platform (e.g., Windows without bubblewrap).
    """

    def __init__(
        self,
        repo_root: Path,
        *,
        network_enabled: bool = False,
        backend: str | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.network_enabled = network_enabled
        self.backend = backend if backend is not None else detect_os_sandbox_backend()

    def is_available(self) -> bool:
        """Return True if a supported native OS sandbox backend is active/available."""
        return self.backend in {"bwrap", "sandbox-exec"}

    def build_command(self, shell_cmd: str, *, workdir_rel: str = ".") -> list[str]:
        target_dir = (
            self.repo_root if workdir_rel in {"", "."} else (self.repo_root / workdir_rel).resolve()
        )
        try:
            target_dir.relative_to(self.repo_root)
        except ValueError as exc:
            raise ForgeError(
                f"OS sandbox workdir escapes repo root: {workdir_rel!r}",
                hint="Provide a relative path inside the repository.",
            ) from exc
        argv = build_os_sandbox_command(
            shell_cmd,
            repo_root=self.repo_root,
            allow_network=self.network_enabled,
            backend=self.backend,
        )
        if argv is None:
            raise ForgeError(
                f"Native OS sandbox is unavailable on platform '{sys.platform}'.",
                hint="Use `--sandbox docker`, `--sandbox worktree`, or `--sandbox host`.",
            )
        if self.backend == "bwrap" and target_dir != self.repo_root:
            idx = argv.index("--chdir")
            argv[idx + 1] = str(target_dir)
        return argv

    def run(
        self,
        shell_cmd: str,
        *,
        workdir_rel: str = ".",
        timeout_seconds: float = 120.0,
        max_output_chars: int = 20_000,
    ) -> CommandExecution:
        from forge.tools.shell import build_sanitized_env

        argv = self.build_command(shell_cmd, workdir_rel=workdir_rel)
        target_dir = (
            self.repo_root if workdir_rel in {"", "."} else (self.repo_root / workdir_rel).resolve()
        )
        start = time.perf_counter()
        timed_out = False
        try:
            proc = subprocess.run(
                argv,
                cwd=str(target_dir) if self.backend == "sandbox-exec" else None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=build_sanitized_env(),
                check=False,
            )
            exit_code = proc.returncode
            stdout = redact_text(proc.stdout or "")
            stderr = redact_text(proc.stderr or "")
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = -1
            stdout = ""
            stderr = f"OS-sandboxed command timed out after {timeout_seconds}s."

        duration_ms = int((time.perf_counter() - start) * 1000)
        stdout_tail, out_t = tail_text(stdout, max_output_chars)
        stderr_tail, err_t = tail_text(stderr, max_output_chars)
        combined_tail, comb_t = tail_text(
            (stdout + ("\n" + stderr if stderr else "")).strip(), max_output_chars
        )
        return CommandExecution(
            command=redact_text(shell_cmd),
            cwd=f"os-sandbox:{self.backend}:{workdir_rel or '.'}",
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            combined_tail=combined_tail,
            duration_ms=duration_ms,
            truncated=out_t or err_t or comb_t,
            timed_out=timed_out,
        )
