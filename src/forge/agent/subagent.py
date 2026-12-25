"""Bounded subagent runner with first-class roles, tool allowlists, and parallel orchestration."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from forge.agent.loop import AgentCallbacks, AgentRunner
from forge.config import ForgeConfig
from forge.gateway.router import ModelGateway
from forge.safety.redact import redact_text
from forge.tools.registry import ToolRegistry, build_default_registry
from forge.types import FinalVerdict, RunMode

SUBAGENT_ROLE_ALLOWLISTS: dict[str, frozenset[str]] = {
    "explore": frozenset(
        {
            "read_file",
            "list_files",
            "glob_files",
            "search_text",
            "git_status",
            "git_diff",
            "get_repo_map",
            "get_symbols",
        }
    ),
    "review": frozenset(
        {
            "read_file",
            "list_files",
            "glob_files",
            "search_text",
            "git_status",
            "git_diff",
            "get_repo_map",
            "get_symbols",
        }
    ),
    "test": frozenset(
        {
            "read_file",
            "list_files",
            "glob_files",
            "search_text",
            "run_command",
            "git_status",
            "git_diff",
        }
    ),
    "edit": frozenset(
        {
            "read_file",
            "list_files",
            "glob_files",
            "search_text",
            "apply_patch",
            "write_file",
            "run_command",
            "git_status",
            "git_diff",
            "get_repo_map",
            "get_symbols",
        }
    ),
}


@dataclass(frozen=True)
class SubagentSpec:
    """Configuration for a bounded child subagent."""

    role: str
    task: str
    mode: RunMode = RunMode.ASK  # read-only by default
    max_steps: int = 8
    max_repairs: int = 1
    max_tokens: int = 16_000
    plan_only: bool = False


def filter_registry_for_role(role: str, base_registry: ToolRegistry | None = None) -> ToolRegistry:
    """Build a scoped ToolRegistry containing only tools allowed for the given subagent role."""
    source = base_registry or build_default_registry(include_web=False)
    allowed = SUBAGENT_ROLE_ALLOWLISTS.get(
        role.strip().lower(), SUBAGENT_ROLE_ALLOWLISTS["explore"]
    )
    scoped = ToolRegistry()
    for name in source.names():
        if name in allowed:
            tool = source.get(name)
            if tool is not None:
                scoped.register(tool)
    return scoped


def run_subagent(
    *,
    parent_config: ForgeConfig,
    repo_root: Path,
    spec: SubagentSpec,
    gateway: ModelGateway | None = None,
    callbacks: AgentCallbacks | None = None,
    base_registry: ToolRegistry | None = None,
) -> FinalVerdict:
    """Execute a child subagent with strict role allowlist and bounded budgets."""
    cfg_data = parent_config.model_dump()
    cfg_data["max_steps"] = min(parent_config.max_steps, max(1, spec.max_steps))
    cfg_data["max_repairs"] = min(parent_config.max_repairs, max(0, spec.max_repairs))
    cfg_data["max_tokens_per_run"] = min(
        parent_config.max_tokens_per_run, max(100, spec.max_tokens)
    )
    effective_mode = spec.mode
    if spec.role.strip().lower() not in {"test", "edit"}:
        effective_mode = RunMode.ASK
    cfg_data["forge_mode"] = effective_mode
    # Isolate child state/lock dir so parallel or nested subagents never cancel or lock the parent.
    safe_role_slug = "".join(c if c.isalnum() else "_" for c in spec.role.lower())[:20] or "child"
    cfg_data["forge_dir"] = (
        f"{parent_config.forge_dir}/subagents/{safe_role_slug}-{uuid.uuid4().hex[:8]}"
    )
    child_config = ForgeConfig.model_validate(cfg_data)

    safe_role = redact_text(spec.role)
    safe_task = redact_text(spec.task)
    scoped_task = f"[SUBAGENT: {safe_role}]\n{safe_task}"
    scoped_registry = filter_registry_for_role(spec.role, base_registry=base_registry)

    runner = AgentRunner(
        config=child_config,
        repo_root=repo_root,
        gateway=gateway,
        registry=scoped_registry,
        callbacks=callbacks,
        in_subagent=True,
    )
    try:
        return runner.run(
            scoped_task,
            mode=effective_mode,
            plan_only=spec.plan_only,
        )
    finally:
        runner.close()


def run_subagents_parallel(
    *,
    parent_config: ForgeConfig,
    repo_root: Path,
    specs: Sequence[SubagentSpec],
    max_workers: int = 3,
    gateway: ModelGateway | None = None,
) -> list[FinalVerdict]:
    """Run multiple independent bounded subagents concurrently and return verdicts in order."""
    if not specs:
        return []
    # Pre-create shared parent dir to avoid Windows concurrent mkdir(parents=True) races.
    (repo_root / parent_config.forge_dir / "subagents").mkdir(parents=True, exist_ok=True)
    workers = max(1, min(max_workers, len(specs)))

    def _run_one(spec: SubagentSpec) -> FinalVerdict:
        child_gw: ModelGateway | None = None
        if gateway is not None:
            child_gw = ModelGateway(
                gateway.providers,
                provider_order=gateway.provider_order,
                default_model=gateway.default_model,
                fast_model=gateway.fast_model,
                temperature=gateway.temperature,
                timeout_seconds=gateway.timeout_seconds,
                max_retries=gateway.max_retries,
                budget_guard=None,
                cache=gateway.cache,
                sleep_fn=gateway._sleep,
                backoff_base_seconds=gateway._backoff_base,
                max_backoff_seconds=gateway._max_backoff,
                cooldown=gateway.cooldown,
            )
        return run_subagent(
            parent_config=parent_config,
            repo_root=repo_root,
            spec=spec,
            gateway=child_gw,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_run_one, specs))
