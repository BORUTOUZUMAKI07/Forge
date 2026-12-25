"""Base tool contract, shared context, and output truncation helper."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from forge.config import ForgeConfig
from forge.safety.approvals import ApprovalManager
from forge.safety.permissions import PermissionEngine
from forge.safety.redact import redact_obj, redact_text
from forge.safety.workspace import WorkspaceJail
from forge.types import RunMode, ToolMeta, ToolResult

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".forge",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        "egg-info",
    }
)


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Truncate text cleanly to max_chars, returning (truncated_text, was_truncated)."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    suffix = f"\n... [truncated {len(text) - max_chars} chars]"
    keep = max(0, max_chars - len(suffix))
    return text[:keep] + suffix, True


def tail_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Keep the tail of text (most useful for command/test output)."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    prefix = f"[truncated leading {len(text) - max_chars} chars] ...\n"
    keep = max(0, max_chars - len(prefix))
    tail = text[-keep:] if keep > 0 else ""
    return prefix + tail, True


@dataclass
class ToolContext:
    """Runtime dependencies and policy settings injected into every tool."""

    jail: WorkspaceJail
    config: ForgeConfig
    mode: RunMode
    approvals: ApprovalManager = field(default_factory=ApprovalManager)
    permissions: PermissionEngine | None = None
    explicit_approve_ask: bool = False
    repo_map_provider: Callable[[int], dict[str, Any]] | None = None
    docker_sandbox: Any = None
    lsp_manager: Any = None
    in_subagent: bool = False

    @property
    def max_output_chars(self) -> int:
        return self.config.max_tool_output_chars


class Tool(ABC):
    """Abstract base class for typed, auditable Forge tools."""

    name: str
    description: str
    mutating: bool = False
    timeout_seconds: float = 60.0

    @abstractmethod
    def input_schema(self) -> dict[str, Any]:
        """Return JSON Schema for the tool arguments."""

    @abstractmethod
    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        """Execute tool logic (exceptions are caught and wrapped by `run`)."""

    def run(self, ctx: ToolContext, args: dict[str, Any] | None = None) -> ToolResult:
        """Execute with timing, redaction, and structured error handling."""
        start = time.perf_counter()
        safe_args = args or {}
        try:
            result = self._execute(ctx, safe_args)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - start) * 1000)
            return ToolResult(
                ok=False,
                data=None,
                error=redact_text(f"{type(exc).__name__}: {exc}"),
                meta=ToolMeta(duration_ms=duration_ms, truncated=False),
            )
        duration_ms = int((time.perf_counter() - start) * 1000)
        return ToolResult(
            ok=result.ok,
            data=redact_obj(result.data) if result.data is not None else None,
            error=redact_text(result.error) if result.error is not None else None,
            meta=ToolMeta(duration_ms=duration_ms, truncated=result.meta.truncated),
        )

    def spec(self) -> dict[str, Any]:
        """Return serializable tool metadata for prompts and diagnostics."""
        return {
            "name": self.name,
            "description": self.description,
            "mutating": self.mutating,
            "parameters": self.input_schema(),
        }
