"""Auto-detect likely verification commands from repository config files."""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DetectedCheck:
    command: str
    kind: str  # "lint" | "typecheck" | "test" | "build"
    source: str


def _has_python_tests(repo_root: Path) -> bool:
    for dname in ("tests", "testing", "test"):
        test_dir = repo_root / dname
        if test_dir.is_dir() and any(test_dir.rglob("*.py")):
            return True
    if any(p.is_file() for p in repo_root.glob("test_*.py")):
        return True
    return any(p.is_file() for p in repo_root.glob("*_test.py"))


def _detect_python(repo_root: Path) -> list[DetectedCheck]:
    checks: list[DetectedCheck] = []
    pyproject = repo_root / "pyproject.toml"
    pyproject_text = (
        pyproject.read_text(encoding="utf-8", errors="replace") if pyproject.is_file() else ""
    )
    has_py_files = (
        any(repo_root.glob("*.py")) or (repo_root / "src").is_dir() or _has_python_tests(repo_root)
    )
    if not (
        pyproject.is_file()
        or (repo_root / "pytest.ini").is_file()
        or (repo_root / "setup.py").is_file()
        or (repo_root / "requirements.txt").is_file()
        or _has_python_tests(repo_root)
    ):
        return checks
    if not has_py_files and not pyproject.is_file():
        return checks

    use_uv = bool((repo_root / "uv.lock").is_file() and shutil.which("uv"))
    prefix = "uv run " if use_uv else ""

    if ("[tool.ruff" in pyproject_text or (repo_root / "ruff.toml").is_file()) and (
        use_uv or shutil.which("ruff")
    ):
        checks.append(
            DetectedCheck(command=f"{prefix}ruff check .", kind="lint", source="pyproject.toml")
        )

    if ("[tool.mypy" in pyproject_text or (repo_root / "mypy.ini").is_file()) and (
        use_uv or shutil.which("mypy")
    ):
        target = "src" if (repo_root / "src").is_dir() else "."
        checks.append(
            DetectedCheck(
                command=f"{prefix}mypy {target}", kind="typecheck", source="pyproject.toml"
            )
        )

    if (
        _has_python_tests(repo_root)
        or "[tool.pytest" in pyproject_text
        or (repo_root / "pytest.ini").is_file()
    ):
        if use_uv:
            cmd = "uv run pytest -q"
        elif shutil.which("pytest"):
            cmd = "pytest -q"
        else:
            cmd = f'"{sys.executable}" -m pytest -q'
        checks.append(DetectedCheck(command=cmd, kind="test", source="python-project"))

    return checks


def _detect_node(repo_root: Path) -> list[DetectedCheck]:
    pkg_path = repo_root / "package.json"
    if not pkg_path.is_file():
        return []
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    scripts = pkg.get("scripts")
    if not isinstance(scripts, dict):
        return []

    if (repo_root / "pnpm-lock.yaml").is_file():
        runner = "pnpm"
    elif (repo_root / "yarn.lock").is_file():
        runner = "yarn"
    else:
        runner = "npm"

    checks: list[DetectedCheck] = []
    for script_name, kind in (("lint", "lint"), ("typecheck", "typecheck"), ("test", "test")):
        val = scripts.get(script_name)
        if isinstance(val, str) and val.strip() and "no test specified" not in val.lower():
            cmd = (
                f"{runner} test"
                if (script_name == "test" and runner != "npm")
                else ("npm test" if script_name == "test" else f"{runner} run {script_name}")
            )
            checks.append(DetectedCheck(command=cmd, kind=kind, source="package.json"))
    return checks


def _detect_go(repo_root: Path) -> list[DetectedCheck]:
    if not (repo_root / "go.mod").is_file():
        return []
    return [DetectedCheck(command="go test ./...", kind="test", source="go.mod")]


def _detect_rust(repo_root: Path) -> list[DetectedCheck]:
    if not (repo_root / "Cargo.toml").is_file():
        return []
    return [DetectedCheck(command="cargo test", kind="test", source="Cargo.toml")]


def detect_verification_commands(repo_root: Path) -> list[DetectedCheck]:
    """Detect ordered verification commands (static checks first, then tests)."""
    checks: list[DetectedCheck] = []
    checks.extend(_detect_python(repo_root))
    checks.extend(_detect_node(repo_root))
    checks.extend(_detect_go(repo_root))
    checks.extend(_detect_rust(repo_root))
    return checks
