"""Real compiled tree-sitter CST/AST polyglot analyzer (optional `[ast]` extra).

Supports 10 major non-Python languages offline (zero runtime network fetch):
JS/JSX, TS/TSX, Go, Rust, Java, C, C++, Ruby, PHP, and C#.

Falls back cleanly to `forge.context.polyglot`'s lexical analyzer when optional
`tree-sitter` grammar wheels are not installed.
"""

from __future__ import annotations

import importlib
import re
from functools import lru_cache
from typing import Any

_IDENT_VALID_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

# Maps file suffix -> (module_name, loader_fn_name)
_GRAMMAR_SPECS: dict[str, tuple[str, str]] = {
    ".js": ("tree_sitter_javascript", "language"),
    ".jsx": ("tree_sitter_javascript", "language"),
    ".mjs": ("tree_sitter_javascript", "language"),
    ".cjs": ("tree_sitter_javascript", "language"),
    ".ts": ("tree_sitter_typescript", "language_typescript"),
    ".tsx": ("tree_sitter_typescript", "language_tsx"),
    ".go": ("tree_sitter_go", "language"),
    ".rs": ("tree_sitter_rust", "language"),
    ".java": ("tree_sitter_java", "language"),
    ".c": ("tree_sitter_c", "language"),
    ".h": ("tree_sitter_c", "language"),
    ".cc": ("tree_sitter_cpp", "language"),
    ".cpp": ("tree_sitter_cpp", "language"),
    ".hpp": ("tree_sitter_cpp", "language"),
    ".rb": ("tree_sitter_ruby", "language"),
    ".php": ("tree_sitter_php", "language_php"),
    ".cs": ("tree_sitter_c_sharp", "language"),
}
_PHP_ONLY_SPEC: tuple[str, str] = ("tree_sitter_php", "language_php_only")

_CONTAINER_KINDS: dict[str, str] = {
    "class_declaration": "class",
    "class_specifier": "class",
    "class": "class",
    "struct_item": "struct",
    "struct_specifier": "struct",
    "struct_declaration": "struct",
    "interface_declaration": "interface",
    "trait_item": "trait",
    "enum_item": "enum",
    "enum_declaration": "enum",
    "enum_specifier": "enum",
    "impl_item": "impl",
    "module": "module",
    "type_spec": "type",
}

_FUNC_KINDS: frozenset[str] = frozenset(
    {
        "function_declaration",
        "function_definition",
        "function_item",
        "method_declaration",
        "method_definition",
        "method",
        "singleton_method",
        "constructor_declaration",
        "arrow_function",
    }
)

_IMPORT_KINDS: frozenset[str] = frozenset(
    {
        "import_statement",
        "import_declaration",
        "use_declaration",
        "namespace_use_declaration",
        "preproc_include",
        "using_directive",
    }
)

_CALL_KINDS: frozenset[str] = frozenset(
    {
        "call_expression",
        "method_invocation",
        "invocation_expression",
        "function_call_expression",
    }
)

_IDENT_KINDS: frozenset[str] = frozenset(
    {
        "identifier",
        "type_identifier",
        "property_identifier",
        "field_identifier",
        "constant",
        "name",
    }
)


@lru_cache(maxsize=32)
def _load_language_spec(mod_name: str, fn_name: str) -> Any | None:
    try:
        ts = importlib.import_module("tree_sitter")
        gram = importlib.import_module(mod_name)
        lang_capsule = getattr(gram, fn_name)()
        return ts.Language(lang_capsule)
    except Exception:
        return None


def _load_language(suffix: str, *, text: str = "") -> Any | None:
    ext = suffix.lower()
    if ext == ".php" and text and "<?" not in text:
        return _load_language_spec(*_PHP_ONLY_SPEC)
    spec = _GRAMMAR_SPECS.get(ext)
    if spec is None:
        return None
    return _load_language_spec(*spec)


def _load_parser(suffix: str, *, text: str = "") -> Any | None:
    """Create a fresh thread-safe `ts.Parser` backed by a cached immutable `ts.Language`."""
    language = _load_language(suffix, text=text)
    if language is None:
        return None
    try:
        ts = importlib.import_module("tree_sitter")
        return ts.Parser(language)
    except Exception:
        return None


def has_treesitter_for(suffix: str) -> bool:
    """Return True when compiled tree-sitter + grammar wheel is available for `suffix`."""
    return _load_language(suffix) is not None


def _node_text(node: Any, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_name(node: Any, src: bytes) -> str:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(name_node, src).strip()
    # C/C++ function_definition uses declarator -> function_declarator -> identifier
    decl = node.child_by_field_name("declarator")
    while decl is not None:
        if decl.type in {"identifier", "field_identifier", "qualified_identifier"}:
            return _node_text(decl, src).strip()
        next_d = decl.child_by_field_name("declarator")
        if next_d is not None:
            decl = next_d
            continue
        break
    # Rust impl_item uses `type` field
    type_node = node.child_by_field_name("type")
    if type_node is not None:
        return _node_text(type_node, src).strip()
    return ""


def _extract_call_target(node: Any, src: bytes) -> str:
    fn = node.child_by_field_name("function") or node.child_by_field_name("name")
    if fn is None:
        return ""
    raw = _node_text(fn, src).strip()
    if len(raw) > 80 or "\n" in raw:
        return ""
    return raw


def _first_line(node: Any, src: bytes) -> str:
    raw = _node_text(node, src)
    return raw.splitlines()[0].strip()[:160] if raw else ""


def extract_treesitter_facts(
    rel_path: str,
    suffix: str,
    text: str,
    *,
    max_refs: int = 800,
) -> (
    tuple[
        list[tuple[str, str, str, str, int, int, str, str]],
        list[tuple[str, str, str, int]],
        list[tuple[str, str, str, int]],
        list[tuple[str, str, int, int]],
    ]
    | None
):
    """Parse `text` via compiled tree-sitter AST; return `None` if grammar unavailable."""
    parser = _load_parser(suffix, text=text)
    if parser is None:
        return None
    from forge.context.polyglot import _extract_imports

    ext = suffix.lower()
    src = text.encode("utf-8", errors="replace")
    tree = parser.parse(src)
    symbols: list[tuple[str, str, str, str, int, int, str, str]] = []
    imports: list[tuple[str, str, str, int]] = []
    edges: list[tuple[str, str, str, int]] = []
    refs: list[tuple[str, str, int, int]] = []
    seen_refs: set[tuple[str, int]] = set()

    # Iterative DFS with explicit scope stack avoids RecursionError on deeply nested ASTs.
    stack: list[tuple[Any, tuple[str, ...]]] = [(tree.root_node, ())]
    while stack:
        node, scopes = stack.pop()
        ntype = node.type
        start_line = int(node.start_point[0]) + 1
        end_line = int(node.end_point[0]) + 1
        next_scopes = scopes

        if ntype in _IMPORT_KINDS:
            in_go_block = False
            for offset, raw_line in enumerate(_node_text(node, src).splitlines()):
                in_go_block = _extract_imports(
                    ext,
                    rel_path,
                    raw_line,
                    start_line + offset,
                    in_go_import_block=in_go_block,
                    imports=imports,
                )
            continue

        if ntype in _CONTAINER_KINDS:
            name = _extract_name(node, src)
            if name:
                qual = f"{scopes[-1]}.{name}" if scopes else name
                symbols.append(
                    (
                        rel_path,
                        name,
                        qual,
                        _CONTAINER_KINDS[ntype],
                        start_line,
                        end_line,
                        _first_line(node, src),
                        "",
                    )
                )
                next_scopes = (*scopes, qual)
        elif ntype in _FUNC_KINDS:
            name = _extract_name(node, src)
            if (
                not name
                and ntype == "arrow_function"
                and node.parent is not None
                and node.parent.type == "variable_declarator"
            ):
                name = _extract_name(node.parent, src)
            if name:
                parent = scopes[-1] if scopes else ""
                qual = f"{parent}.{name}" if parent else name
                kind = "method" if parent else "function"
                symbols.append(
                    (rel_path, name, qual, kind, start_line, end_line, _first_line(node, src), "")
                )
                next_scopes = (*scopes, qual)
        elif ntype == "call" and ext == ".rb":
            method_node = node.child_by_field_name("method")
            mname = _node_text(method_node, src).strip() if method_node is not None else ""
            if mname in {"require", "require_relative"}:
                _extract_imports(
                    ext,
                    rel_path,
                    _first_line(node, src),
                    start_line,
                    in_go_import_block=False,
                    imports=imports,
                )
                continue
            if mname:
                caller = scopes[-1] if scopes else "<module>"
                edges.append((rel_path, caller, mname, start_line))
        elif ntype in _CALL_KINDS:
            callee = _extract_call_target(node, src)
            if callee:
                caller = scopes[-1] if scopes else "<module>"
                edges.append((rel_path, caller, callee, start_line))
        elif ntype in _IDENT_KINDS and len(refs) < max_refs:
            ident = _node_text(node, src).strip()
            if len(ident) >= 2 and _IDENT_VALID_RE.match(ident):
                key = (ident, start_line)
                if key not in seen_refs:
                    seen_refs.add(key)
                    byte_col = int(node.start_point[1])
                    line_start_byte = max(0, int(node.start_byte) - byte_col)
                    char_col = len(
                        src[line_start_byte : int(node.start_byte)].decode(
                            "utf-8", errors="replace"
                        )
                    )
                    refs.append((rel_path, ident, start_line, char_col))

        children = node.children
        for child in reversed(children):
            stack.append((child, next_scopes))

    return symbols, imports, edges, refs
