"""Pure-Python polyglot code analyzer (JS/TS/Go/Rust symbols, imports, call edges, refs).

Uses a comment/string-stripping lexer and brace-depth scope tracker (zero external
parsers or non-Python binaries) so `find_definition`, `find_references`, and
`find_callers` work consistently across Python, JS/TS, Go, and Rust repositories.
"""

from __future__ import annotations

import re

POLYGLOT_EXTS: frozenset[str] = frozenset({".js", ".jsx", ".ts", ".tsx", ".go", ".rs"})

_KEYWORDS: frozenset[str] = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "case",
        "return",
        "break",
        "continue",
        "match",
        "new",
        "class",
        "function",
        "async",
        "await",
        "const",
        "let",
        "var",
        "import",
        "export",
        "from",
        "default",
        "try",
        "catch",
        "finally",
        "throw",
        "typeof",
        "instanceof",
        "void",
        "delete",
        "in",
        "of",
        "true",
        "false",
        "null",
        "undefined",
        "this",
        "super",
        "func",
        "type",
        "struct",
        "interface",
        "package",
        "defer",
        "go",
        "chan",
        "select",
        "range",
        "map",
        "nil",
        "fn",
        "pub",
        "mod",
        "use",
        "impl",
        "trait",
        "enum",
        "where",
        "mut",
        "ref",
        "self",
        "Self",
        "crate",
        "as",
        "unsafe",
        "extern",
        "move",
        "loop",
    }
)

_NOISE_REFS: frozenset[str] = frozenset(
    {
        "string",
        "number",
        "boolean",
        "any",
        "unknown",
        "never",
        "object",
        "symbol",
        "bigint",
        "error",
        "Error",
        "Promise",
        "Array",
        "Record",
        "Partial",
        "Required",
        "Readonly",
        "usize",
        "isize",
        "u8",
        "u16",
        "u32",
        "u64",
        "i8",
        "i16",
        "i32",
        "i64",
        "f32",
        "f64",
        "bool",
        "str",
        "char",
        "String",
        "Vec",
        "Option",
        "Result",
        "Box",
        "Arc",
        "Rc",
        "Ok",
        "Err",
        "Some",
        "None",
        "fmt",
        "err",
        "int",
        "byte",
        "rune",
        "context",
        "Context",
    }
)

_CALL_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)\s*\(")
_IDENT_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)(?![\w$])")
_JS_IMPORT_RE = re.compile(r"""^\s*import\s+(?:.+?\s+from\s+)?['"]([^'"]+)['"]""")
_JS_REQ_RE = re.compile(r"""\brequire\(\s*['"]([^'"]+)['"]\s*\)""")
_GO_IMPORT_SINGLE_RE = re.compile(r"""^\s*import\s+(?:([A-Za-z_]\w*)\s+)?['"]([^'"]+)['"]""")
_GO_IMPORT_ENTRY_RE = re.compile(r"""^\s*(?:([A-Za-z_]\w*)\s+)?['"]([^'"]+)['"]""")
_RUST_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);")

_DECL_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".js": (
        ("class", re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)")),
        (
            "function",
            re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
            ),
        ),
        (
            "method",
            re.compile(r"^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^;{}]*\)\s*\{"),
        ),
    ),
    ".go": (
        ("class", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("method", re.compile(r"^\s*func\s+\([^)]*\)\s*([A-Za-z_]\w*)\s*\(")),
        ("function", re.compile(r"^\s*func\s+([A-Za-z_]\w*)\s*\(")),
    ),
    ".rs": (
        (
            "class",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"),
        ),
        ("class", re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:[A-Za-z_]\w*\s+for\s+)?([A-Za-z_]\w*)")),
        (
            "function",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]"),
        ),
    ),
}
_DECL_PATTERNS[".jsx"] = _DECL_PATTERNS[".js"]
_DECL_PATTERNS[".ts"] = (
    *_DECL_PATTERNS[".js"],
    ("class", re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)\b")),
)
_DECL_PATTERNS[".tsx"] = _DECL_PATTERNS[".ts"]

# Tuple shapes matching CodeIndex tables.
PolySymbol = tuple[str, str, str, str, int, int, str, str]
PolyImport = tuple[str, str, str, int]
PolyEdge = tuple[str, str, str, int]
PolyRef = tuple[str, str, int, int]


def strip_comments_and_strings(source: str) -> str:
    """Replace comments and string contents with spaces while keeping line/column positions."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.extend((" ", " "))
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out.extend((" ", " "))
                    i += 2
                    break
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        if ch in {'"', "'", "`"}:
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                cur = source[i]
                if cur == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                    continue
                if cur == quote:
                    out.append(" ")
                    i += 1
                    break
                out.append("\n" if cur == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_polyglot_facts(
    rel_path: str, suffix: str, source: str
) -> tuple[list[PolySymbol], list[PolyImport], list[PolyEdge], list[PolyRef]]:
    """Extract symbols, imports, scoped call edges, and identifier refs for JS/TS/Go/Rust."""
    ext = suffix.lower()
    patterns = _DECL_PATTERNS.get(ext)
    if not patterns:
        return [], [], [], []

    raw_lines = source.splitlines()
    code_lines = strip_comments_and_strings(source).splitlines()
    symbols: list[PolySymbol] = []
    imports: list[PolyImport] = []
    edges: list[PolyEdge] = []
    refs: list[PolyRef] = []

    # Stack of (name, kind, open_brace_depth, sym_index_or_none)
    scopes: list[tuple[str, str, int, int | None]] = []
    depth = 0
    in_go_import_block = False

    for idx, (raw, code) in enumerate(zip(raw_lines, code_lines, strict=False)):
        lineno = idx + 1

        # 1. Imports (parsed from raw lines so string paths are visible).
        if ext in {".js", ".jsx", ".ts", ".tsx"}:
            m = _JS_IMPORT_RE.match(raw)
            if m:
                imports.append((rel_path, m.group(1), "", lineno))
            for rm in _JS_REQ_RE.finditer(raw):
                imports.append((rel_path, rm.group(1), "", lineno))
        elif ext == ".go":
            stripped = raw.strip()
            if in_go_import_block:
                if stripped.startswith(")"):
                    in_go_import_block = False
                else:
                    gm = _GO_IMPORT_ENTRY_RE.match(raw)
                    if gm:
                        imports.append((rel_path, gm.group(2), gm.group(1) or "", lineno))
            elif stripped.startswith("import ("):
                in_go_import_block = True
            else:
                gm = _GO_IMPORT_SINGLE_RE.match(raw)
                if gm:
                    imports.append((rel_path, gm.group(2), gm.group(1) or "", lineno))
        elif ext == ".rs":
            rm_rs = _RUST_USE_RE.match(raw)
            if rm_rs:
                imports.append((rel_path, rm_rs.group(1).strip(), "", lineno))

        # 2. Declarations (matched on comment/string-stripped code lines).
        declared_name: str | None = None
        if code.strip():
            for kind, rx in patterns:
                dm = rx.match(code)
                if dm:
                    name = dm.group(1)
                    if name in _KEYWORDS:
                        continue
                    declared_name = name
                    parent = next(
                        (s[0] for s in reversed(scopes) if s[1] == "class"),
                        "",
                    )
                    qual = f"{parent}.{name}" if parent else name
                    sym_kind = "method" if (kind == "function" and parent) else kind
                    sig = raw.strip()[:160]
                    sym_idx = len(symbols)
                    symbols.append((rel_path, name, qual, sym_kind, lineno, lineno, sig, ""))
                    if "{" in code:
                        scopes.append((qual, sym_kind, depth + 1, sym_idx))
                    break

        # 3. Call-graph edges scoped to current enclosing function/method/class.
        caller = scopes[-1][0] if scopes else "<module>"
        if code.strip():
            for cm in _CALL_RE.finditer(code):
                callee = cm.group(1)
                tail = callee.rsplit(".", 1)[-1]
                if tail in _KEYWORDS or (declared_name is not None and callee == declared_name):
                    continue
                edges.append((rel_path, caller, callee, lineno))

            # 4. Identifier references (skip ultra-common builtin type names).
            for im in _IDENT_RE.finditer(code):
                ident = im.group(1)
                if ident in _KEYWORDS or ident in _NOISE_REFS or len(ident) < 2:
                    continue
                refs.append((rel_path, ident, lineno, im.start(1)))

        # 5. Track brace depth and close ended scopes with accurate `end_line`.
        opens = code.count("{")
        closes = code.count("}")
        depth = max(0, depth + opens - closes)
        while scopes and depth < scopes[-1][2]:
            _, _, _, s_idx = scopes.pop()
            if s_idx is not None:
                p, nm, q, k, start_l, _, sig, doc = symbols[s_idx]
                symbols[s_idx] = (p, nm, q, k, start_l, lineno, sig, doc)

    return symbols, imports, edges, refs
