"""Read-only bounded subagent delegation tool wired into ToolRegistry."""

from __future__ import annotations

from typing import Any

from forge.tools.base import Tool, ToolContext
from forge.types import RunMode, ToolResult


class DelegateSubagentTool(Tool):
    name = "delegate_subagent"
    description = "Delegate a focused, read-only research task to a bounded child subagent."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "description": "Short role label, e.g. 'Code Researcher'.",
                },
                "task": {"type": "string", "description": "Focused read-only research task."},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 12, "default": 8},
            },
            "required": ["role", "task"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if ctx.in_subagent:
            return ToolResult(
                ok=False,
                error="Nested subagent delegation is blocked to prevent unbounded recursion.",
            )
        role = str(args.get("role", "")).strip()
        task = str(args.get("task", "")).strip()
        if not role or not task:
            return ToolResult(ok=False, error="Both role and task are required.")
        max_steps = max(1, min(int(args.get("max_steps") or 8), 12))
        from forge.agent.subagent import SubagentSpec, run_subagent

        verdict = run_subagent(
            parent_config=ctx.config,
            repo_root=ctx.jail.repo_root,
            spec=SubagentSpec(
                role=role,
                task=task,
                mode=RunMode.ASK,
                plan_only=True,
                max_steps=max_steps,
                max_repairs=0,
                max_tokens=min(16_000, ctx.config.max_tokens_per_run),
            ),
        )
        return ToolResult(
            ok=True,
            data={
                "session_id": verdict.session_id,
                "status": verdict.status.value,
                "reason": verdict.reason,
                "steps_used": verdict.steps_used,
                "total_tokens": verdict.total_tokens,
            },
        )
