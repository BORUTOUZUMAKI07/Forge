"""Cross-platform pure-Python quality and security gate runner for Forge.

Runs the exact same checks as CI:
  1. ruff format --check .
  2. ruff check .
  3. mypy src
  4. pytest -q
  5. .github/scripts/check_secrets.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _resolve_tool(name: str) -> list[str]:
    """Prefer the project's local .venv executable when present, else PATH."""
    candidates: list[Path] = []
    if os.name == "nt":
        candidates.append(ROOT / ".venv" / "Scripts" / f"{name}.exe")
        candidates.append(ROOT / ".venv" / "Scripts" / name)
    else:
        candidates.append(ROOT / ".venv" / "bin" / name)
    for cand in candidates:
        if cand.is_file():
            return [str(cand)]
    found = shutil.which(name)
    if found:
        return [found]
    return [sys.executable, "-m", name]


def _resolve_python() -> str:
    candidates = [
        ROOT / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else ROOT / ".venv" / "bin" / "python"
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return sys.executable


def main() -> int:
    python_exe = _resolve_python()
    steps: list[tuple[str, list[str]]] = [
        ("ruff format --check .", [*_resolve_tool("ruff"), "format", "--check", "."]),
        ("ruff check .", [*_resolve_tool("ruff"), "check", "."]),
        ("mypy src", [*_resolve_tool("mypy"), "src"]),
        ("pytest -q", [*_resolve_tool("pytest"), "-q"]),
        (
            "check_secrets.py",
            [python_exe, str(ROOT / ".github" / "scripts" / "check_secrets.py")],
        ),
    ]

    for label, cmd in steps:
        print(f"==> {label}", flush=True)
        result = subprocess.run(cmd, cwd=str(ROOT), check=False)
        if result.returncode != 0:
            print(f"FAILED: {label} (exit {result.returncode})", file=sys.stderr)
            return result.returncode

    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
