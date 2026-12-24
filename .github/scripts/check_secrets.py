"""Lightweight secret scanner for pre-commit and CI (zero external dependencies).

Ported from the local Nexus hygiene pattern. Scans staged git files (`--staged`)
or all tracked/workspace files for `.env` commits and high-confidence key patterns.
Never prints secret values — reports only file path, line number, and rule name.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

_BLOCKED_FILENAMES = re.compile(r"(?:^|/)\.env(?:\.(?!example$|sample$|template$).+)?$")
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key-header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{24,}\b")),
    ("groq-key", re.compile(r"\bgsk_[A-Za-z0-9]{24,}\b")),
    ("openrouter-key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{32,}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)
_IGNORE_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".forge",
}


def _staged_files() -> list[Path]:
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [Path(line.strip()) for line in proc.stdout.splitlines() if line.strip()]


def _workspace_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _IGNORE_DIRS for part in path.parts):
            continue
        if path.name == ".env" or (
            path.name.startswith(".env.")
            and not path.name.endswith((".example", ".sample", ".template"))
        ):
            continue
        files.append(path)
    return files


def scan_paths(paths: list[Path], *, check_filenames: bool = True) -> list[str]:
    findings: list[str] = []
    for path in paths:
        norm = str(path).replace("\\", "/")
        if check_filenames and _BLOCKED_FILENAMES.search(norm):
            findings.append(f"{norm}: blocked sensitive env file")
            continue
        if not path.is_file():
            continue
        try:
            if path.stat().st_size > 1_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "secret-scan: allow" in line:
                continue
            for rule_name, pattern in _PATTERNS:
                if pattern.search(line):
                    findings.append(f"{norm}:{lineno}: matched rule '{rule_name}'")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository files for leaked secrets.")
    parser.add_argument("--staged", action="store_true", help="Scan git staged files only.")
    parser.add_argument(
        "--root", type=Path, default=Path("."), help="Root path for workspace scan."
    )
    args = parser.parse_args(argv)

    if args.staged:
        targets = _staged_files()
        findings = scan_paths(targets, check_filenames=True)
    else:
        targets = _workspace_files(args.root)
        findings = scan_paths(targets, check_filenames=False)

    if findings:
        print("Secret scan FAILED:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"Secret scan PASS ({len(targets)} file(s) scanned).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
