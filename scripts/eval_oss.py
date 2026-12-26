"""Manifest-driven local runner for benchmarking Forge on public open-source repos (free/local).

Usage:
    python scripts/eval_oss.py --manifest tasks/oss_manifest.json --out .forge/oss_report.json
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

from forge.agent.loop import AgentRunner
from forge.config import load_config
from forge.types import RunMode


def run_manifest(manifest_path: Path, *, max_tasks: int | None = None) -> dict[str, Any]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = list(raw.get("tasks") or [])
    if max_tasks is not None:
        entries = entries[:max_tasks]
    results: list[dict[str, Any]] = []
    for item in entries:
        task_id = str(item.get("id") or "oss_task")
        repo_url = str(item.get("repo_url") or "")
        commit = str(item.get("commit") or "")
        prompt = str(item.get("task") or "")
        verify_cmd = str(item.get("verify_command") or "")
        t0 = time.perf_counter()
        if not repo_url or not prompt:
            results.append({"id": task_id, "status": "SKIPPED", "reason": "missing repo_url/task"})
            continue
        with tempfile.TemporaryDirectory(prefix="forge_oss_") as tmp:
            clone_dir = Path(tmp) / "repo"
            clone = subprocess.run(
                ["git", "clone", "--depth", "1", repo_url, str(clone_dir)],
                capture_output=True,
                text=True,
                timeout=120.0,
                check=False,
            )
            if clone.returncode != 0:
                results.append(
                    {"id": task_id, "status": "CLONE_FAILED", "reason": clone.stderr[:300]}
                )
                continue
            if commit:
                subprocess.run(
                    ["git", "fetch", "--depth", "1", "origin", commit],
                    cwd=str(clone_dir),
                    capture_output=True,
                    timeout=60.0,
                    check=False,
                )
                subprocess.run(
                    ["git", "checkout", commit],
                    cwd=str(clone_dir),
                    capture_output=True,
                    timeout=30.0,
                    check=False,
                )
            cfg = load_config(repo_root=clone_dir)
            runner = AgentRunner(config=cfg, repo_root=clone_dir)
            try:
                verdict = runner.run(prompt, mode=RunMode.EDIT, verify_command=verify_cmd or None)
                results.append(
                    {
                        "id": task_id,
                        "status": verdict.status.value,
                        "reason": verdict.reason,
                        "wall_time_seconds": round(time.perf_counter() - t0, 3),
                        "total_tokens": verdict.total_tokens,
                        "cost_usd": verdict.cost_usd,
                    }
                )
            finally:
                runner.close()
                shutil.rmtree(clone_dir, ignore_errors=True)
    passed = sum(1 for r in results if r.get("status") == "VERIFIED_PASS")
    return {
        "total": len(results),
        "verified_pass": passed,
        "pass_rate": round(passed / len(results), 4) if results else 0.0,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Forge locally against public OSS repo tasks.")
    parser.add_argument("--manifest", type=Path, required=True, help="Path to JSON task manifest.")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON report output path.")
    parser.add_argument("--limit", type=int, default=None, help="Optional max tasks to execute.")
    args = parser.parse_args()
    report = run_manifest(args.manifest, max_tasks=args.limit)
    encoded = json.dumps(report, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
