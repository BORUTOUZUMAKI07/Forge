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


def _has_competing_non_python_manifest(repo_root: Path) -> bool:
    for fname in (
        "CMakeLists.txt",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "Package.swift",
        "mix.exs",
        "composer.json",
        "Gemfile",
    ):
        if (repo_root / fname).is_file():
            return True
    return any(repo_root.glob("*.sln")) or any(repo_root.glob("*.csproj"))


def _has_python_tests(repo_root: Path) -> bool:
    for dname in ("tests", "testing", "test"):
        test_dir = repo_root / dname
        if test_dir.is_dir() and any(
            p.is_file() for p in (*test_dir.rglob("test_*.py"), *test_dir.rglob("*_test.py"))
        ):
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
    has_manifest = (
        pyproject.is_file()
        or (repo_root / "pytest.ini").is_file()
        or (repo_root / "setup.py").is_file()
        or (repo_root / "setup.cfg").is_file()
        or (repo_root / "tox.ini").is_file()
        or (repo_root / "requirements.txt").is_file()
    )
    has_py_tests = _has_python_tests(repo_root)
    has_py_files = any(repo_root.glob("*.py")) or (repo_root / "src").is_dir() or has_py_tests
    # Avoid classifying C/C++/Rust/Go/etc. repos as Python just because a helper
    # Python script lives inside tests/.
    if not has_manifest and (_has_competing_non_python_manifest(repo_root) or not has_py_tests):
        return checks
    if not has_py_files and not pyproject.is_file():
        return checks

    from forge.tools.shell import build_sanitized_env

    repo_path_env = build_sanitized_env(cwd=repo_root).get("PATH")
    use_uv = bool((repo_root / "uv.lock").is_file() and shutil.which("uv"))
    prefix = "uv run " if use_uv else ""

    if ("[tool.ruff" in pyproject_text or (repo_root / "ruff.toml").is_file()) and (
        use_uv or shutil.which("ruff", path=repo_path_env)
    ):
        checks.append(
            DetectedCheck(command=f"{prefix}ruff check .", kind="lint", source="pyproject.toml")
        )

    if ("[tool.mypy" in pyproject_text or (repo_root / "mypy.ini").is_file()) and (
        use_uv or shutil.which("mypy", path=repo_path_env)
    ):
        target = "src" if (repo_root / "src").is_dir() else "."
        checks.append(
            DetectedCheck(
                command=f"{prefix}mypy {target}", kind="typecheck", source="pyproject.toml"
            )
        )

    if has_py_tests or "[tool.pytest" in pyproject_text or (repo_root / "pytest.ini").is_file():
        if use_uv:
            cmd = "uv run pytest -q"
        elif shutil.which("pytest", path=repo_path_env):
            cmd = "pytest -q"
        else:
            repo_py = shutil.which("python", path=repo_path_env) or sys.executable
            cmd = f'"{repo_py}" -m pytest -q'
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


def _detect_java_jvm(repo_root: Path) -> list[DetectedCheck]:
    import os

    if (repo_root / "build.gradle").is_file() or (repo_root / "build.gradle.kts").is_file():
        if os.name == "nt" and (repo_root / "gradlew.bat").is_file():
            cmd = "gradlew.bat test"
        elif (repo_root / "gradlew").is_file():
            cmd = "./gradlew test"
        else:
            cmd = "gradle test"
        return [DetectedCheck(command=cmd, kind="test", source="gradle")]
    if (repo_root / "pom.xml").is_file():
        if os.name == "nt" and (repo_root / "mvnw.cmd").is_file():
            cmd = "mvnw.cmd test"
        elif (repo_root / "mvnw").is_file():
            cmd = "./mvnw test"
        else:
            cmd = "mvn test"
        return [DetectedCheck(command=cmd, kind="test", source="pom.xml")]
    return []


def _detect_cpp_cmake(repo_root: Path) -> list[DetectedCheck]:
    if (repo_root / "CMakeLists.txt").is_file():
        return [
            DetectedCheck(command="ctest --output-on-failure", kind="test", source="CMakeLists.txt")
        ]
    return []


def _detect_ruby(repo_root: Path) -> list[DetectedCheck]:
    if not ((repo_root / "Gemfile").is_file() or (repo_root / "Rakefile").is_file()):
        return []
    has_bundler = (repo_root / "Gemfile").is_file()
    if (repo_root / "spec").is_dir():
        cmd = "bundle exec rspec" if has_bundler else "rspec"
        return [DetectedCheck(command=cmd, kind="test", source="ruby-spec")]
    cmd = "bundle exec rake test" if has_bundler else "rake test"
    return [DetectedCheck(command=cmd, kind="test", source="ruby-rake")]


def _detect_php(repo_root: Path) -> list[DetectedCheck]:
    composer = repo_root / "composer.json"
    if not composer.is_file():
        return []
    if (repo_root / "phpunit.xml").is_file() or (repo_root / "phpunit.xml.dist").is_file():
        import os

        cmd = (
            r"vendor\bin\phpunit.bat"
            if os.name == "nt" and (repo_root / "vendor" / "bin" / "phpunit.bat").is_file()
            else "vendor/bin/phpunit"
        )
        return [DetectedCheck(command=cmd, kind="test", source="composer.json")]
    try:
        data = json.loads(composer.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    scripts = data.get("scripts")
    if isinstance(scripts, dict) and isinstance(scripts.get("test"), str):
        return [DetectedCheck(command="composer test", kind="test", source="composer.json")]
    return []


def _detect_dotnet(repo_root: Path) -> list[DetectedCheck]:
    if any(repo_root.glob("*.sln")) or any(repo_root.glob("*.csproj")):
        return [DetectedCheck(command="dotnet test", kind="test", source="dotnet")]
    return []


def _detect_swift(repo_root: Path) -> list[DetectedCheck]:
    if (repo_root / "Package.swift").is_file():
        return [DetectedCheck(command="swift test", kind="test", source="Package.swift")]
    return []


def _detect_elixir(repo_root: Path) -> list[DetectedCheck]:
    if (repo_root / "mix.exs").is_file():
        return [DetectedCheck(command="mix test", kind="test", source="mix.exs")]
    return []


def detect_verification_commands(repo_root: Path) -> list[DetectedCheck]:
    """Detect ordered verification commands (static checks first, then tests)."""
    checks: list[DetectedCheck] = []
    checks.extend(_detect_python(repo_root))
    checks.extend(_detect_node(repo_root))
    checks.extend(_detect_go(repo_root))
    checks.extend(_detect_rust(repo_root))
    checks.extend(_detect_java_jvm(repo_root))
    checks.extend(_detect_cpp_cmake(repo_root))
    checks.extend(_detect_ruby(repo_root))
    checks.extend(_detect_php(repo_root))
    checks.extend(_detect_dotnet(repo_root))
    checks.extend(_detect_swift(repo_root))
    checks.extend(_detect_elixir(repo_root))
    return checks
