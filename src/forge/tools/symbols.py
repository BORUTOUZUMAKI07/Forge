"""Symbol extraction tool backed by Python stdlib AST."""

from __future__ import annotations

from typing import Any

from forge.lsp.client import get_symbols_with_fallback
from forge.safety.path_policy import assert_read_allowed
from forge.tools.base import Tool, ToolContext
from forge.types import ToolResult


class GetSymbolsTool(Tool):
    name = "get_symbols"
    description = (
        "Extract classes, functions, methods, line ranges, and imports "
        "(Python AST, live LSP when installed, or scope-tracked lexical analyzer across 12 other languages)."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative source file path."},
            },
            "required": ["path"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolResult(ok=False, error="path is required")
        resolved = ctx.jail.resolve(raw_path, must_exist=True)
        rel = ctx.jail.relative(resolved)
        assert_read_allowed(rel)
        if not resolved.is_file():
            return ToolResult(ok=False, error=f"Not a regular file: {raw_path}")
        info = get_symbols_with_fallback(ctx.jail.repo_root, rel)
        if info.get("engine") == "unavailable":
            return ToolResult(
                ok=False,
                error=f"No AST parser or LSP server installed for file: {rel}",
                data=info,
            )
        return ToolResult(ok=True, data=info)


class GetDiagnosticsTool(Tool):
    name = "get_diagnostics"
    description = (
        "Fetch diagnostics for a file using a live LSP server when installed, "
        "falling back to Python AST syntax diagnostics labeled 'ast_degraded'."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative source file path."},
            },
            "required": ["path"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from forge.lsp.manager import LSPManager

        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolResult(ok=False, error="path is required")
        resolved = ctx.jail.resolve(raw_path, must_exist=True)
        rel = ctx.jail.relative(resolved)
        assert_read_allowed(rel)
        if not resolved.is_file():
            return ToolResult(ok=False, error=f"Not a regular file: {raw_path}")
        if ctx.lsp_manager is not None:
            report = ctx.lsp_manager.get_diagnostics(rel)
            return ToolResult(ok=True, data=report.model_dump())
        mgr = LSPManager(ctx.jail.repo_root)
        try:
            report = mgr.get_diagnostics(rel)
        finally:
            mgr.close()
        return ToolResult(ok=True, data=report.model_dump())
