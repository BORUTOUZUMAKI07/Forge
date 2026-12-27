"""Golden task loader and isolated workspace eval runner."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import yaml
from pydantic import BaseModel

from forge.agent.loop import AgentRunner
from forge.config import ForgeConfig
from forge.errors import ForgeError, is_provider_unavailable
from forge.eval.report import EvalReport, EvalTaskResult, build_eval_report
from forge.gateway.cooldown import ProviderCooldown
from forge.gateway.router import ModelGateway
from forge.types import RunMode


class EvalTask(BaseModel):
    id: str
    repo_fixture: str
    task: str
    verify_command: str = ""
    expected_verdict: str = "VERIFIED_PASS"
    max_steps: int | None = None
    max_repairs: int | None = None
    notes: str = ""


def load_eval_tasks(suite_path: Path, *, limit: int | None = None) -> list[EvalTask]:
    """Load task YAML files from a directory or a single YAML file."""
    files: list[Path]
    if suite_path.is_file():
        files = [suite_path]
    elif suite_path.is_dir():
        files = sorted(list(suite_path.glob("*.yaml")) + list(suite_path.glob("*.yml")))
    else:
        raise FileNotFoundError(f"Eval suite path not found: {suite_path}")

    tasks: list[EvalTask] = []
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for entry in raw:
                tasks.append(EvalTask.model_validate(entry))
        elif isinstance(raw, dict):
            tasks.append(EvalTask.model_validate(raw))
        if limit is not None and len(tasks) >= limit:
            return tasks[:limit]
    return tasks


def _safe_task_slug(task_id: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in task_id.strip())
    return cleaned[:48] or "task"


def _init_temp_git_repo(src: Path, dst: Path) -> None:
    shutil.copytree(
        src, dst, ignore=shutil.ignore_patterns(".git", ".forge", "__pycache__", ".pytest_cache")
    )
    if shutil.which("git"):
        safe_arg = f"safe.directory={dst.resolve().as_posix()}"
        for git_args in (
            ["init", "-q"],
            ["-c", safe_arg, "config", "user.email", "eval@forge.local"],
            ["-c", safe_arg, "config", "user.name", "Forge Eval"],
            ["-c", safe_arg, "add", "."],
            ["-c", safe_arg, "commit", "-q", "-m", "fixture baseline"],
        ):
            subprocess.run(
                ["git", *git_args],
                cwd=str(dst),
                capture_output=True,
                timeout=30.0,
                check=False,
            )


def _retain_traces(workdir: Path, trace_dir: Path, task_id: str) -> None:
    """Copy JSONL session traces before the isolated temp workspace disappears."""
    slug = _safe_task_slug(task_id)
    try:
        traces = workdir / ".forge" / "traces"
        if traces.is_dir():
            for pattern in ("*.jsonl", "*.jsonl.1"):
                for src_trace in traces.glob(pattern):
                    shutil.copy2(src_trace, trace_dir / f"{slug}_{src_trace.name}")
    except Exception:
        pass


def _retry_wait_seconds(
    config: ForgeConfig, cooldown: ProviderCooldown, *, max_wait_seconds: float = 20.0
) -> float | None:
    """Return shortest cooldown to sleep before retry, or None if all providers exceed cap."""
    providers = config.configured_providers()
    if not providers:
        return 0.0
    model_hint = config.default_model.strip() or None
    best = min(
        min(cooldown.remaining(p), cooldown.remaining(p, model_hint))
        if model_hint
        else cooldown.remaining(p)
        for p in providers
    )
    if best > max_wait_seconds:
        return None
    return max(0.0, best)


def _run_eval_task(
    task: EvalTask,
    *,
    fixture_path: Path,
    trace_dir: Path,
    task_config: ForgeConfig,
    gateway_factory: Callable[[EvalTask, ForgeConfig], ModelGateway] | None,
    cooldown: ProviderCooldown,
    keep_traces: bool,
    provider_error_retries: int,
) -> EvalTaskResult:
    """Run one task, optionally retrying ONLY provider-unavailable failures."""
    from forge.safety.redact import redact_text

    wall_accum = 0.0
    tokens_accum = 0
    repairs_accum = 0
    cost_accum: float | None = None
    slug = _safe_task_slug(task.id)

    for attempt in range(provider_error_retries + 1):
        attempt_start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=f"forge_eval_{slug}_") as tmp:
            workdir = Path(tmp) / "repo"
            _init_temp_git_repo(fixture_path, workdir)
            gw = gateway_factory(task, task_config) if gateway_factory else None
            if gw is not None and gw.cooldown is None:
                gw.cooldown = cooldown
            runner = AgentRunner(
                config=task_config, repo_root=workdir, gateway=gw, cooldown=cooldown
            )
            try:
                verdict = runner.run(
                    task.task,
                    mode=RunMode.AUTO,
                    verify_command=task.verify_command or None,
                )
            except ForgeError as exc:
                wall_accum += time.monotonic() - attempt_start
                category = "provider_unavailable" if is_provider_unavailable(exc) else "task"
                if category == "provider_unavailable" and attempt < provider_error_retries:
                    wait_s = _retry_wait_seconds(task_config, cooldown)
                    if wait_s is not None:
                        if wait_s > 0:
                            time.sleep(wait_s)
                        continue
                return EvalTaskResult(
                    task_id=task.id,
                    repo_fixture=task.repo_fixture,
                    expected_verdict=task.expected_verdict,
                    actual_verdict=type(exc).__name__,
                    matched=(type(exc).__name__ == task.expected_verdict),
                    wall_time_seconds=round(wall_accum, 3),
                    repairs_used=repairs_accum,
                    total_tokens=tokens_accum,
                    cost_usd=cost_accum,
                    failure_reason=redact_text(str(exc)),
                    failure_category=category,
                    provider_retries=attempt,
                )
            finally:
                if keep_traces:
                    _retain_traces(workdir, trace_dir, task.id)
                runner.close()

            wall_accum += verdict.wall_time_seconds
            tokens_accum += verdict.total_tokens
            repairs_accum += verdict.repairs_used
            if verdict.cost_usd is not None:
                cost_accum = (cost_accum or 0.0) + verdict.cost_usd
            matched = verdict.status.value == task.expected_verdict
            category = "provider_unavailable" if verdict.provider_unavailable else "task"
            if (
                category == "provider_unavailable"
                and not matched
                and attempt < provider_error_retries
            ):
                wait_s = _retry_wait_seconds(task_config, cooldown)
                if wait_s is not None:
                    if wait_s > 0:
                        time.sleep(wait_s)
                    continue
            return EvalTaskResult(
                task_id=task.id,
                repo_fixture=task.repo_fixture,
                expected_verdict=task.expected_verdict,
                actual_verdict=verdict.status.value,
                matched=matched,
                wall_time_seconds=round(wall_accum, 3),
                repairs_used=repairs_accum,
                total_tokens=tokens_accum,
                cost_usd=cost_accum,
                failure_reason="" if matched else redact_text(verdict.reason),
                failure_category=category,
                provider_retries=attempt,
            )

    raise AssertionError("unreachable: eval task retry loop must return a result")


def run_eval_suite(
    suite_path: Path,
    *,
    base_config: ForgeConfig,
    base_dir: Path | None = None,
    limit: int | None = None,
    gateway_factory: Callable[[EvalTask, ForgeConfig], ModelGateway] | None = None,
    keep_traces: bool = True,
    provider_error_retries: int | None = None,
    mode: str = "live",
) -> EvalReport:
    """Run all tasks in suite_path inside isolated temporary git repos.

    `provider_error_retries` (defaults to `base_config.eval_provider_error_retries`)
    retries ONLY provider-unavailable outcomes in a fresh isolated workspace; real
    task failures are never retried or masked.
    """
    tasks = load_eval_tasks(suite_path, limit=limit)
    resolve_root = (base_dir or Path.cwd()).resolve()
    trace_dir = resolve_root / ".forge" / "eval-traces"
    if keep_traces:
        trace_dir.mkdir(parents=True, exist_ok=True)
    retries = (
        base_config.eval_provider_error_retries
        if provider_error_retries is None
        else provider_error_retries
    )
    cooldown = ProviderCooldown()
    results: list[EvalTaskResult] = []

    for task in tasks:
        fixture_path = Path(task.repo_fixture)
        if not fixture_path.is_absolute():
            fixture_path = (resolve_root / fixture_path).resolve()
        if not fixture_path.is_dir():
            results.append(
                EvalTaskResult(
                    task_id=task.id,
                    repo_fixture=task.repo_fixture,
                    expected_verdict=task.expected_verdict,
                    actual_verdict="FAILED",
                    matched=False,
                    wall_time_seconds=0.0,
                    repairs_used=0,
                    total_tokens=0,
                    cost_usd=None,
                    failure_reason=f"Fixture directory not found: {fixture_path}",
                )
            )
            continue

        cfg_data = base_config.model_dump()
        if task.max_steps is not None:
            cfg_data["max_steps"] = task.max_steps
        if task.max_repairs is not None:
            cfg_data["max_repairs"] = task.max_repairs
        task_config = ForgeConfig.model_validate(cfg_data)
        results.append(
            _run_eval_task(
                task,
                fixture_path=fixture_path,
                trace_dir=trace_dir,
                task_config=task_config,
                gateway_factory=gateway_factory,
                cooldown=cooldown,
                keep_traces=keep_traces,
                provider_error_retries=retries,
            )
        )

    return build_eval_report(results, mode=mode)
