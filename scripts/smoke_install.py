"""Cross-platform pure-Python CLI smoke test for Forge.

Runs basic checks against the installed/editable `forge` entrypoint in `.venv` (or PATH).
Pass `--wheel` to build a wheel and smoke-test installing it into an isolated temp venv.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _resolve_forge() -> list[str]:
    cand = (
        ROOT / ".venv" / "Scripts" / "forge.exe"
        if os.name == "nt"
        else ROOT / ".venv" / "bin" / "forge"
    )
    if cand.is_file():
        return [str(cand)]
    found = shutil.which("forge")
    if found:
        return [found]
    return [sys.executable, "-m", "forge.cli"]


def _run_smoke_commands(
    forge_cmd: list[str], *, cwd: Path, check_offline_eval: bool = False
) -> int:
    checks: list[tuple[str, list[str], bool]] = [
        ("forge version", [*forge_cmd, "version"], True),
        (
            "forge doctor --no-connectivity",
            [*forge_cmd, "doctor", "--repo", str(ROOT), "--no-connectivity"],
            True,
        ),
        ("forge --help", [*forge_cmd, "--help"], False),
        ("forge mcp --help", [*forge_cmd, "mcp", "--help"], False),
    ]
    if check_offline_eval:
        checks.append(
            (
                "forge eval --offline (budget limit)",
                [
                    *forge_cmd,
                    "eval",
                    "--suite",
                    str(ROOT / "tasks" / "05_budget_limit.yaml"),
                    "--offline",
                ],
                True,
            )
        )
        checks.append(
            (
                "forge eval --offline (honest unverified)",
                [
                    *forge_cmd,
                    "eval",
                    "--suite",
                    str(ROOT / "tasks" / "10_unverified_missing_bin.yaml"),
                    "--offline",
                ],
                True,
            )
        )
    for label, cmd, show_output in checks:
        print(f"==> {label}", flush=True)
        res = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=not show_output,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            if not show_output and res.stderr:
                print(res.stderr, file=sys.stderr)
            print(f"FAILED: {label} (exit {res.returncode})", file=sys.stderr)
            return res.returncode
    return 0


def _smoke_wheel() -> int:
    python_exe = (
        str(ROOT / ".venv" / "Scripts" / "python.exe")
        if os.name == "nt" and (ROOT / ".venv" / "Scripts" / "python.exe").is_file()
        else sys.executable
    )
    uv_exe = shutil.which("uv")
    with tempfile.TemporaryDirectory(prefix="forge_wheel_smoke_") as tmp:
        tmp_path = Path(tmp)
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir(parents=True, exist_ok=True)
        venv_dir = tmp_path / "venv"

        print("==> Building wheel", flush=True)
        if uv_exe:
            build_cmd = [
                uv_exe,
                "build",
                "--wheel",
                "--offline",
                "--out-dir",
                str(dist_dir),
                str(ROOT),
            ]
        else:
            build_cmd = [
                python_exe,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "-w",
                str(dist_dir),
                str(ROOT),
            ]
        build_res = subprocess.run(build_cmd, cwd=str(ROOT), check=False)
        if build_res.returncode != 0:
            return build_res.returncode
        wheels = sorted(dist_dir.glob("*.whl"))
        if not wheels:
            print("FAILED: no wheel produced", file=sys.stderr)
            return 1

        print("==> Creating isolated venv", flush=True)
        if uv_exe:
            venv_res = subprocess.run([uv_exe, "venv", "--offline", str(venv_dir)], check=False)
        else:
            venv_res = subprocess.run([python_exe, "-m", "venv", str(venv_dir)], check=False)
        if venv_res.returncode != 0:
            return venv_res.returncode

        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        venv_py = str(bin_dir / ("python.exe" if os.name == "nt" else "python"))
        venv_forge = str(bin_dir / ("forge.exe" if os.name == "nt" else "forge"))

        print(f"==> Installing {wheels[0].name} into isolated venv", flush=True)
        if uv_exe:
            inst_cmd = [
                uv_exe,
                "pip",
                "install",
                "--offline",
                "--python",
                venv_py,
                str(wheels[0]),
            ]
        else:
            inst_cmd = [
                venv_py,
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                str(dist_dir),
                str(wheels[0]),
            ]
        inst_res = subprocess.run(inst_cmd, check=False)
        if inst_res.returncode != 0:
            return inst_res.returncode
        return _run_smoke_commands([venv_forge], cwd=ROOT, check_offline_eval=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Forge CLI smoke test")
    parser.add_argument(
        "--wheel",
        action="store_true",
        help="Build wheel and smoke-test install in an isolated temporary venv.",
    )
    args = parser.parse_args()
    rc = _smoke_wheel() if args.wheel else _run_smoke_commands(_resolve_forge(), cwd=ROOT)
    if rc == 0:
        print("CLI SMOKE TEST PASSED")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
