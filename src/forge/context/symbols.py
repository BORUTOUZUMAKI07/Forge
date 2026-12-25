"""Lightweight AST symbol index for Python repositories (zero external deps)."""

from __future__ import annotations

import ast
import warnings
from pathlib import Path

from pydantic import BaseModel, Field

from forge.safety.path_policy import is_sensitive_read_path


class SymbolEntry(BaseModel):
    name: str
    kind: str  # "class" | "function" | "method"
    line: int
    end_line: int
    signature: str = ""
    parent: str | None = None


class FileSymbols(BaseModel):
    path: str
    language: str = "python"
    imports: list[str] = Field(default_factory=list)
    symbols: list[SymbolEntry] = Field(default_factory=list)

    def to_compact_text(self) -> str:
        lines: list[str] = [f"{self.path} ({len(self.symbols)} symbols)"]
        for sym in self.symbols[:60]:
            prefix = f"{sym.parent}." if sym.parent else ""
            sig = f"({sym.signature})" if sym.signature else ""
            lines.append(f"  L{sym.line}-{sym.end_line} {sym.kind} {prefix}{sym.name}{sig}")
        if len(self.symbols) > 60:
            lines.append(f"  ... ({len(self.symbols) - 60} more symbols)")
        return "\n".join(lines)


def _format_args(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    parts: list[str] = []
    for arg in node.args.args:
        parts.append(arg.arg)
    if node.args.vararg:
        parts.append(f"*{node.args.vararg.arg}")
    for arg in node.args.kwonlyargs:
        parts.append(arg.arg)
    if node.args.kwarg:
        parts.append(f"**{node.args.kwarg.arg}")
    return ", ".join(parts[:8]) + (", ..." if len(parts) > 8 else "")


def extract_python_symbols(source: str, *, rel_path: str) -> FileSymbols:
    """Parse Python source with stdlib ast and return imports + top-level/class symbols."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return FileSymbols(path=rel_path, language="python")

    imports: list[str] = []
    symbols: list[SymbolEntry] = []

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imports.append(mod)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            symbols.append(
                SymbolEntry(
                    name=node.name,
                    kind="function",
                    line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    signature=_format_args(node),
                )
            )
        elif isinstance(node, ast.ClassDef):
            symbols.append(
                SymbolEntry(
                    name=node.name,
                    kind="class",
                    line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                )
            )
            for child in node.body:
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    symbols.append(
                        SymbolEntry(
                            name=child.name,
                            kind="method",
                            line=child.lineno,
                            end_line=child.end_lineno or child.lineno,
                            signature=_format_args(child),
                            parent=node.name,
                        )
                    )

    return FileSymbols(
        path=rel_path,
        language="python",
        imports=sorted(set(i for i in imports if i))[:30],
        symbols=symbols,
    )


def build_symbol_outline(repo_root: Path, rel_paths: list[str], *, max_files: int = 20) -> str:
    """Build a compact hybrid symbol outline across Python (AST) and 12 polyglot languages."""
    from forge.context.polyglot import POLYGLOT_EXTS, extract_polyglot_facts

    sections: list[str] = []
    root = repo_root.resolve()
    count = 0
    for rel in rel_paths:
        if count >= max_files:
            break
        if is_sensitive_read_path(rel):
            continue
        full = root / rel
        if not full.is_file():
            continue
        suffix = full.suffix.lower()
        is_py = suffix in {".py", ".pyi"}
        if not is_py and suffix not in POLYGLOT_EXTS:
            continue
        try:
            with full.open("rb") as fh:
                raw = fh.read(256_000)
            if b"\x00" in raw[:4096]:
                continue
            source = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        if is_py:
            parsed = extract_python_symbols(source, rel_path=rel)
            if parsed.symbols:
                sections.append(parsed.to_compact_text())
                count += 1
        else:
            p_syms, _, _, _ = extract_polyglot_facts(rel, suffix, source, max_refs=1)
            if p_syms:
                lines = [f"{rel} ({len(p_syms)} symbols)"]
                for sym in p_syms[:60]:
                    lines.append(f"  L{sym[4]}-{sym[5]} {sym[3]} {sym[2]}")
                if len(p_syms) > 60:
                    lines.append(f"  ... ({len(p_syms) - 60} more symbols)")
                sections.append("\n".join(lines))
                count += 1
    return "\n".join(sections)
