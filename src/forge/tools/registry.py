"""Typed tool registry wiring all built-in Forge tools."""

from __future__ import annotations

from typing import Any

from forge.tools.base import Tool, ToolContext
from forge.tools.browser_check import BrowserCheckTool
from forge.tools.fs import ListFilesTool, ReadFileTool, WriteFileTool
from forge.tools.git_tools import GetRepoMapTool, GitDiffTool, GitRestoreTool, GitStatusTool
from forge.tools.index_tools import (
    FindCallersTool,
    FindDefinitionTool,
    FindReferencesTool,
    SemanticSearchTool,
)
from forge.tools.patch import ApplyPatchTool
from forge.tools.search import SearchTextTool
from forge.tools.shell import RunCommandTool
from forge.tools.subagent_tool import DelegateSubagentTool
from forge.tools.symbols import GetDiagnosticsTool, GetSymbolsTool
from forge.tools.web_fetch import WebFetchTool
from forge.tools.web_search import WebSearchTool
from forge.tools.workspace_tools import AskUserTool, GlobFilesTool, TodoTool
from forge.types import ToolResult


class ToolRegistry:
    """Stores and dispatches registered Forge tools by name."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools.keys())

    def specs(self, *, include_web: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in sorted(self._tools):
            if not include_web and name in {"web_search", "web_fetch", "browser_check"}:
                continue
            out.append(self._tools[name].spec())
        return out

    def invoke(self, name: str, ctx: ToolContext, args: dict[str, Any] | None = None) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(ok=False, error=f"Unknown tool: {name}")
        safe_args = {} if args is None else args
        if not isinstance(safe_args, dict):
            return ToolResult(ok=False, error=f"Tool '{name}' arguments must be a JSON object.")
        schema = tool.input_schema()
        required = schema.get("required", [])
        if isinstance(required, list):
            missing = [k for k in required if k not in safe_args or safe_args[k] is None]
            if missing:
                return ToolResult(
                    ok=False,
                    error=f"Tool '{name}' missing required argument(s): {', '.join(missing)}",
                )
        return tool.run(ctx, safe_args)


def build_default_registry(*, include_web: bool = True) -> ToolRegistry:
    """Construct a ToolRegistry containing all core (and optionally web) tools."""
    registry = ToolRegistry()
    for tool in (
        ReadFileTool(),
        ListFilesTool(),
        GlobFilesTool(),
        SearchTextTool(),
        ApplyPatchTool(),
        WriteFileTool(),
        RunCommandTool(),
        GitStatusTool(),
        GitDiffTool(),
        GitRestoreTool(),
        GetRepoMapTool(),
        GetSymbolsTool(),
        GetDiagnosticsTool(),
        FindDefinitionTool(),
        FindReferencesTool(),
        FindCallersTool(),
        SemanticSearchTool(),
        TodoTool(),
        AskUserTool(),
        DelegateSubagentTool(),
    ):
        registry.register(tool)
    if include_web:
        registry.register(WebSearchTool())
        registry.register(WebFetchTool())
        registry.register(BrowserCheckTool())
    return registry
