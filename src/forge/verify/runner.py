"""Verification runner producing honest VERIFIED_PASS / FAILED / UNVERIFIED verdicts."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

from forge.errors import PolicyError
from forge.safety.approvals import ApprovalManager
from forge.safety.policy import classify_command, evaluate_command_policy
from forge.tools.shell import build_sanitized_env, run_subprocess_command
from forge.types import CommandClass, RunMode, VerdictStatus, VerificationCheck, VerificationResult
from forge.verify.detectors import DetectedCheck, detect_verification_commands

_POSIX_BUILTINS = frozenset({"cd", "echo", "exit", "true", "false", "set", "type"})
_WINDOWS_BUILTINS = frozenset({"cd", "echo", "exit", "set", "dir", "type"})
_SHELL_BUILTINS = _WINDOWS_BUILTINS if os.name == "nt" else _POSIX_BUILTINS

_VERIFY_COMMAND_RE = re.compile(
    r"(?:^|(?:&&|\|\||[;|]))\s*"
    r"(?:(?:[A-Za-z_]\w*=\S+\s+)*)"
    r"(?:(?:\S*[/\\])?(?:python(?:3(?:\.\d+)?)?|py|php)(?:\.exe)?\s+(?:-m\s+)?|uv\s+run(?:\s+--[^\s]+)*\s+|poetry\s+run\s+|bundle\s+exec\s+)?"
    r"(?:pytest|mypy|ruff|pyright|flake8|black\s+--check|tox|nox|jest|vitest|eslint|ctest|"
    r"rspec|rake\s+test|composer\s+test|swift\s+test|mix\s+test|"
    r"tsc\s+--noEmit|cargo\s+(?:test|check|clippy|build)|go\s+(?:test|vet)|"
    r"npm\s+(?:test|run\s+(?:test|lint|typecheck|check|build))|"
    r"pnpm\s+(?:test|run)|yarn\s+(?:test|lint)|"
    r"make\s+(?:test|check|lint|build)|dotnet\s+test|"
    r"(?:\.[/\\])?(?:mvnw(?:\.cmd)?|mvn)\s+test|(?:\.[/\\])?(?:gradlew(?:\.bat)?|gradle)\s+(?:test|check)|"
    r"(?:\S*[/\\])?phpunit(?:\.bat)?|compileall|py_compile|unittest)"
    r"(?:$|[\s;&|])",
    re.IGNORECASE,
)


def looks_like_verification_command(command: str) -> bool:
    """Return True if a model-suggested command is a genuine test/lint/compile check.

    Read-only commands like `cat app.py` must never be accepted as verification.
    """
    return bool(_VERIFY_COMMAND_RE.search(command.strip()))


def _split_shell_chain(command: str) -> list[str]:
    """Split a command on top-level `&&`, `||`, or `;` while respecting quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command[i : i + 2] in {"&&", "||"}:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if ch in {";", "|"}:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _single_executable_exists(
    segment: str,
    *,
    cwd: Path | None = None,
    search_path: str | None = None,
) -> bool:
    stripped = segment.strip()
    if not stripped:
        return True
    try:
        tokens = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return False
    # Skip leading env assignments (e.g. `PYTHONPATH=src pytest -q`).
    idx = 0
    while idx < len(tokens) and re.match(r"^[A-Za-z_]\w*=", tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False
    first = tokens[idx].strip().strip('"').strip("'")
    if not first:
        return False
    if first.lower() in _SHELL_BUILTINS:
        return True
    candidate = Path(first)
    if candidate.is_file():
        return True
    if cwd is not None and not candidate.is_absolute() and (cwd / candidate).is_file():
        return True
    return shutil.which(first, path=search_path) is not None


def _executable_exists(command: str, *, cwd: Path | None = None) -> bool:
    segments = _split_shell_chain(command.strip())
    if not segments:
        return False
    search_path = build_sanitized_env(cwd=cwd).get("PATH") if cwd is not None else None
    return all(_single_executable_exists(seg, cwd=cwd, search_path=search_path) for seg in segments)


class Verifier:
    """Runs explicit or auto-detected verification commands and maps results honestly."""

    def __init__(self, *, timeout_seconds: int = 300, max_output_chars: int = 20000) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars

    def resolve_checks(self, repo_root: Path, explicit_command: str = "") -> list[DetectedCheck]:
        if explicit_command.strip():
            return [
                DetectedCheck(
                    command=explicit_command.strip(),
                    kind="explicit",
                    source="cli/config",
                )
            ]
        return detect_verification_commands(repo_root)

    def run(
        self,
        repo_root: Path,
        *,
        explicit_command: str = "",
        extra_checks: list[DetectedCheck] | None = None,
        mode: RunMode | None = None,
        approvals: ApprovalManager | None = None,
        permissions: object | None = None,
        explicit_approve_ask: bool = False,
        allow_network_commands: bool = False,
    ) -> VerificationResult:
        checks_to_run = self.resolve_checks(repo_root, explicit_command)
        if extra_checks:
            checks_to_run.extend(extra_checks)

        if not checks_to_run:
            return VerificationResult(
                status=VerdictStatus.UNVERIFIED,
                reason="No runnable verification command detected or provided.",
                checks=[],
                total_duration_ms=0,
            )

        results: list[VerificationCheck] = []
        total_ms = 0
        any_failed = False
        any_missing = False

        for check in checks_to_run:
            cmd_class, cmd_reason = classify_command(
                check.command, allow_network_commands=allow_network_commands
            )
            if cmd_class == CommandClass.BLOCKED:
                raise PolicyError(
                    f"Verification command blocked by policy: {check.command} ({cmd_reason})"
                )
            if permissions is not None or (mode is not None and cmd_class == CommandClass.ASK):
                decision = evaluate_command_policy(
                    check.command,
                    mode=mode if mode is not None else RunMode.AUTO,
                    allow_network_commands=allow_network_commands,
                    auto_approve_safe_commands=True,
                    explicit_approve_ask=explicit_approve_ask,
                    permissions=permissions,
                )
                if not decision.allowed:
                    raise PolicyError(
                        f"Verification command blocked by policy ({cmd_class.value}): "
                        f"{check.command} ({decision.reason})"
                    )
                if decision.requires_approval and (
                    approvals is None
                    or not approvals.approve_command(check.command, f"verify: {decision.reason}")
                ):
                    raise PolicyError(
                        f"Verification command denied ({cmd_class.value}): "
                        f"{check.command} ({decision.reason})"
                    )
            if not _executable_exists(check.command, cwd=repo_root):
                any_missing = True
                results.append(
                    VerificationCheck(
                        command=check.command,
                        kind=check.kind,
                        exit_code=-1,
                        passed=False,
                        duration_ms=0,
                        output_tail=f"Executable not found for command: {check.command}",
                        missing_executable=True,
                        timed_out=False,
                    )
                )
                continue

            exec_res = run_subprocess_command(
                check.command,
                cwd=str(repo_root),
                timeout_seconds=self.timeout_seconds,
                max_output_chars=self.max_output_chars,
            )
            total_ms += exec_res.duration_ms
            passed = exec_res.exit_code == 0 and not exec_res.timed_out
            if not passed:
                any_failed = True
            results.append(
                VerificationCheck(
                    command=check.command,
                    kind=check.kind,
                    exit_code=exec_res.exit_code,
                    passed=passed,
                    duration_ms=exec_res.duration_ms,
                    output_tail=exec_res.combined_tail,
                    missing_executable=False,
                    timed_out=exec_res.timed_out,
                )
            )
            # Stop on first failure for explicit or test checks? Run all quick checks, stop if test fails.
            if not passed and check.kind in {"explicit", "test"}:
                break

        if any_failed:
            failed_cmds = ", ".join(
                c.command for c in results if not c.passed and not c.missing_executable
            )
            return VerificationResult(
                status=VerdictStatus.FAILED,
                reason=f"Verification failed: {failed_cmds}",
                checks=results,
                total_duration_ms=total_ms,
            )

        if any_missing and not any(c.passed for c in results):
            return VerificationResult(
                status=VerdictStatus.UNVERIFIED,
                reason="Required verification executable(s) missing; checks did not execute.",
                checks=results,
                total_duration_ms=total_ms,
            )

        if any_missing:
            missing_cmds = ", ".join(c.command for c in results if c.missing_executable)
            return VerificationResult(
                status=VerdictStatus.UNVERIFIED,
                reason=f"Incomplete verification; missing executable for: {missing_cmds}",
                checks=results,
                total_duration_ms=total_ms,
            )

        passed_cmds = ", ".join(c.command for c in results)
        return VerificationResult(
            status=VerdictStatus.VERIFIED_PASS,
            reason=f"All verification checks passed: {passed_cmds}",
            checks=results,
            total_duration_ms=total_ms,
        )
