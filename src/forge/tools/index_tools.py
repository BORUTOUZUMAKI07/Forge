"""Read-only repository code-index tools backed by `forge.context.index.CodeIndex`."""

from __future__ import annotations

from typing import Any

from forge.context.index import CodeIndex
from forge.tools.base import Tool, ToolContext
from forge.types import ToolMeta, ToolResult


def _open_synced_index(ctx: ToolContext) -> CodeIndex:
    idx = CodeIndex(ctx.jail.repo_root, forge_dir=ctx.config.forge_dir)
    idx.sync()
    return idx


class FindDefinitionTool(Tool):
    name = "find_definition"
    description = (
        "Locate Python symbol definitions (classes, functions, methods) across the repository "
        "using the incremental SQLite AST index."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Symbol name or qualified name."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
            },
            "required": ["name"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name", "")).strip()
        if not name:
            return ToolResult(ok=False, error="name is required")
        limit = max(1, min(int(args.get("limit") or 25), 100))
        with _open_synced_index(ctx) as idx:
            defs = idx.find_definition(name, limit=limit)
        return ToolResult(
            ok=True,
            data={"name": name, "definitions": defs, "count": len(defs)},
            meta=ToolMeta(truncated=len(defs) >= limit),
        )


class FindReferencesTool(Tool):
    name = "find_references"
    description = (
        "Find AST identifier and attribute references to a symbol across Python files "
        "using the incremental SQLite code index."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Identifier or attribute name."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["name"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name", "")).strip()
        if not name:
            return ToolResult(ok=False, error="name is required")
        limit = max(1, min(int(args.get("limit") or 50), 200))
        with _open_synced_index(ctx) as idx:
            refs = idx.find_references(name, limit=limit)
        return ToolResult(
            ok=True,
            data={"name": name, "references": refs, "count": len(refs)},
            meta=ToolMeta(truncated=len(refs) >= limit),
        )


class FindCallersTool(Tool):
    name = "find_callers"
    description = (
        "Find call-graph edges invoking a function or method across Python files "
        "using the incremental SQLite AST call graph."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Function or method name."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["name"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name", "")).strip()
        if not name:
            return ToolResult(ok=False, error="name is required")
        limit = max(1, min(int(args.get("limit") or 50), 200))
        with _open_synced_index(ctx) as idx:
            callers = idx.find_callers(name, limit=limit)
        return ToolResult(
            ok=True,
            data={"name": name, "callers": callers, "count": len(callers)},
            meta=ToolMeta(truncated=len(callers) >= limit),
        )


class SemanticSearchTool(Tool):
    name = "semantic_search"
    description = (
        "BM25-ranked FTS5 search over indexed symbols, docstrings, and code/doc chunks "
        "(pure Python, falls back to LIKE search if SQLite FTS5 is unavailable)."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural-language or symbol query."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "required": ["query"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(ok=False, error="query is required")
        limit = max(1, min(int(args.get("limit") or 15), 50))
        with _open_synced_index(ctx) as idx:
            hits = idx.semantic_search(query, limit=limit)
            engine = "fts5_bm25" if idx.fts_enabled else "like_fallback"
        return ToolResult(
            ok=True,
            data={"query": query, "results": hits, "count": len(hits), "engine": engine},
            meta=ToolMeta(truncated=len(hits) >= limit),
        )
