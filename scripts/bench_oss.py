"""Run Forge against a user-supplied manifest of real-world external Python OSS repos.

Manifest format (JSON or YAML list of objects):
  - id: my_repo_bugfix
    repo: /path/to/local/repo   # or https://github.com/org/repo.git
    commit: main                # optional branch/tag/SHA
    task: "Fix failing test in tests/test_foo.py"
    verify_command: "python -m pytest -q"
    expected_verdict: VERIFIED_PASS
    max_steps: 25
    max_repairs: 2

All runs execute inside isolated temporary clones (never mutating source repos).
Only strictly measured values are recorded; unbilled cost is `null` ("not measured").
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from forge.agent.loop import AgentRunner
from forge.config import ForgeConfig, load_config
from forge.errors import ForgeError, is_provider_unavailable
from forge.types import RunMode


class OSSBenchTask(BaseModel):
    id: str
    repo: str
    commit: str = ""
    task: str
    verify_command: str = ""
    expected_verdict: str = "VERIFIED_PASS"
    max_steps: int = Field(default=25, ge=1, le=200)
    max_repairs: int = Field(default=2, ge=0, le=10)


def load_manifest(path: Path) -> list[OSSBenchTask]:
    """Load and validate an OSS benchmark manifest (JSON or YAML)."""
    raw_text = path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text) if path.suffix.lower() == ".json" else yaml.safe_load(raw_text)
    if not isinstance(parsed, list):
        raise ValueError(f"Manifest must be a list of task objects: {path}")
    return [OSSBenchTask.model_validate(item) for item in parsed]


def _prepare_clone(task: OSSBenchTask, dst: Path) -> None:
    src = Path(task.repo)
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            ignore=shutil.ignore_patterns(".forge", ".venv", "__pycache__", ".pytest_cache"),
        )
        if task.commit and (dst / ".git").exists():
            safe = f"safe.directory={dst.resolve().as_posix()}"
            subprocess.run(
                ["git", "-c", safe, "checkout", "--quiet", task.commit],
                cwd=str(dst),
                check=True,
            )
        return
    subprocess.run(["git", "clone", "--depth", "1", task.repo, str(dst)], check=True)
    if task.commit:
        safe = f"safe.directory={dst.resolve().as_posix()}"
        subprocess.run(
            ["git", "-c", safe, "fetch", "--depth", "1", "origin", task.commit],
            cwd=str(dst),
            check=True,
        )
        subprocess.run(
            ["git", "-c", safe, "checkout", "--quiet", task.commit], cwd=str(dst), check=True
        )


def run_oss_benchmark(
    manifest_path: Path,
    *,
    base_config: ForgeConfig,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    tasks = load_manifest(manifest_path)
    if limit is not None:
        tasks = tasks[: max(0, limit)]
    if dry_run:
        return {
            "mode": "dry_run",
            "total": len(tasks),
            "valid": True,
            "task_ids": [t.id for t in tasks],
        }

    results: list[dict[str, Any]] = []
    for task in tasks:
        cfg = base_config.model_copy(
            update={"max_steps": task.max_steps, "max_repairs": task.max_repairs}
        )
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=f"forge_oss_{task.id}_") as tmp:
            workdir = Path(tmp) / "repo"
            try:
                _prepare_clone(task, workdir)
                runner = AgentRunner(config=cfg, repo_root=workdir)
                try:
                    verdict = runner.run(
                        task.task,
                        mode=RunMode.AUTO,
                        verify_command=task.verify_command or None,
                    )
                finally:
                    runner.close()
                results.append(
                    {
                        "id": task.id,
                        "expected": task.expected_verdict,
                        "actual": verdict.status.value,
                        "matched": verdict.status.value == task.expected_verdict,
                        "wall_time_seconds": round(time.monotonic() - t0, 3),
                        "repairs_used": verdict.repairs_used,
                        "total_tokens": verdict.total_tokens,
                        "cost_usd": verdict.cost_usd,
                        "provider_unavailable": verdict.provider_unavailable,
                    }
                )
            except (ForgeError, subprocess.SubprocessError, OSError) as exc:
                results.append(
                    {
                        "id": task.id,
                        "expected": task.expected_verdict,
                        "actual": type(exc).__name__,
                        "matched": False,
                        "wall_time_seconds": round(time.monotonic() - t0, 3),
                        "error": str(exc)[:300],
                        "provider_unavailable": (
                            isinstance(exc, ForgeError) and is_provider_unavailable(exc)
                        ),
                    }
                )

    passed = sum(1 for r in results if r.get("matched"))
    return {
        "mode": "live_oss",
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "pass_rate": round(passed / len(results), 4) if results else 0.0,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Forge on an external OSS benchmark manifest.")
    parser.add_argument("manifest", type=Path, help="Path to JSON or YAML manifest file.")
    parser.add_argument("--limit", type=int, default=None, help="Max tasks to execute.")
    parser.add_argument("--dry-run", action="store_true", help="Validate manifest without running.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args()

    cfg = load_config()
    report = run_oss_benchmark(
        args.manifest, base_config=cfg, limit=args.limit, dry_run=args.dry_run
    )
    rendered = json.dumps(report, indent=2)
    if args.output is not None:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
