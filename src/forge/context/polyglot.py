"""Pure-Python polyglot code analyzer covering 13 languages with zero external binaries.

Provides comment/string-stripping lexing, scope-tracked symbols (with `end_line`),
imports, scoped call-graph edges, and deduplicated identifier references for:
- Brace-scoped: JS/JSX/TS/TSX, Go, Rust, Java, Kotlin, C/C++, C#, PHP, Swift
- Block-scoped (`... end`): Ruby, Elixir

Note: This is a lexical/scope-tracked analyzer (not a type-checked compiler AST).
When external language servers (e.g. pyright, typescript-language-server, gopls,
rust-analyzer, clangd) are installed on PATH, `forge.lsp.manager.LSPManager` uses them.
"""

from __future__ import annotations

import re

POLYGLOT_EXTS: frozenset[str] = frozenset(
    {
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".php",
        ".swift",
        ".rb",
        ".ex",
        ".exs",
    }
)

_HASH_COMMENT_EXTS: frozenset[str] = frozenset({".rb", ".ex", ".exs"})
_PHP_EXTS: frozenset[str] = frozenset({".php"})
_BACKTICK_EXTS: frozenset[str] = frozenset({".js", ".jsx", ".ts", ".tsx", ".go"})
_BLOCK_END_EXTS: frozenset[str] = frozenset({".rb", ".ex", ".exs"})

_KEYWORDS: frozenset[str] = frozenset(
    {
        # Shared / JS / TS
        "if",
        "else",
        "elsif",
        "elif",
        "for",
        "while",
        "do",
        "until",
        "unless",
        "switch",
        "case",
        "when",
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
        "rescue",
        "ensure",
        "throw",
        "raise",
        "typeof",
        "instanceof",
        "void",
        "delete",
        "in",
        "of",
        "is",
        "true",
        "false",
        "null",
        "undefined",
        "this",
        "super",
        "begin",
        "end",
        # Go / Rust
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
        # Java / Kotlin / C# / C / C++ / PHP / Swift
        "public",
        "private",
        "protected",
        "internal",
        "fileprivate",
        "static",
        "final",
        "abstract",
        "virtual",
        "override",
        "sealed",
        "open",
        "readonly",
        "extends",
        "implements",
        "throws",
        "namespace",
        "using",
        "template",
        "typename",
        "inline",
        "constexpr",
        "noexcept",
        "nullptr",
        "sizeof",
        "typedef",
        "union",
        "auto",
        "register",
        "volatile",
        "fun",
        "val",
        "object",
        "data",
        "suspend",
        "companion",
        "protocol",
        "extension",
        "actor",
        "guard",
        "rethrows",
        "partial",
        "record",
        "echo",
        "include",
        "require",
        "require_once",
        # Ruby / Elixir
        "def",
        "defp",
        "defmodule",
        "defmacro",
        "defstruct",
        "defprotocol",
        "defimpl",
        "module",
        "alias",
        "puts",
        "and",
        "or",
        "not",
        "then",
    }
)

_NOISE_REFS: frozenset[str] = frozenset(
    {
        # JS / TS / Go / Rust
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
        # Java / Kotlin / C# / C / C++ / PHP / Swift
        "Override",
        "System",
        "Object",
        "Integer",
        "Boolean",
        "Long",
        "Double",
        "Float",
        "List",
        "Map",
        "Set",
        "std",
        "size_t",
        "int32_t",
        "int64_t",
        "uint8_t",
        "uint32_t",
        "uint64_t",
        "printf",
        "cout",
        "endl",
        "Int",
        "Bool",
        "Any",
        "Void",
    }
)

_CALL_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*(?:(?:\.|::)[A-Za-z_$][\w$]*)?)\s*\(")
_IDENT_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)(?![\w$])")

# Per-language import regexes (matched on raw lines so string paths remain visible).
_JS_IMPORT_RE = re.compile(r"""^\s*import\s+(?:.+?\s+from\s+)?['"]([^'"]+)['"]""")
_JS_REQ_RE = re.compile(r"""\brequire\(\s*['"]([^'"]+)['"]\s*\)""")
_GO_IMPORT_SINGLE_RE = re.compile(r"""^\s*import\s+(?:([A-Za-z_]\w*)\s+)?['"]([^'"]+)['"]""")
_GO_IMPORT_ENTRY_RE = re.compile(r"""^\s*(?:([A-Za-z_]\w*)\s+)?['"]([^'"]+)['"]""")
_RUST_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);")
_JAVA_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z_][\w.*]*)\s*;?")
_C_INCLUDE_RE = re.compile(r"""^\s*#\s*include\s*[<"]([^>"]+)[>"]""")
_CS_USING_RE = re.compile(r"^\s*(?:global\s+)?using\s+(?:static\s+)?([A-Za-z_][\w.]*)\s*;")
_PHP_USE_RE = re.compile(r"^\s*use\s+([A-Za-z_\\][\w\\]*)(?:\s+as\s+([A-Za-z_]\w*))?\s*;")
_SWIFT_IMPORT_RE = re.compile(r"^\s*(?:@testable\s+)?import\s+([A-Za-z_][\w.]*)")
_RUBY_REQ_RE = re.compile(r"""^\s*require(?:_relative)?\s*\(?\s*['"]([^'"]+)['"]""")
_ELIXIR_USE_RE = re.compile(r"^\s*(?:alias|import|use)\s+([A-Za-z_][\w.]*)")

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
    ".java": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|private|protected|abstract|final|static|sealed|non-sealed|\s)*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "method",
            re.compile(
                r"^\s*(?:public|private|protected|static|final|abstract|synchronized|default|\s)+(?:<[^>]*>\s+)?[A-Za-z_][\w<>\[\],.? ]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:throws\s+[^{]+)?\{"
            ),
        ),
    ),
    ".kt": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|private|internal|protected|data|sealed|open|abstract|inline|value|\s)*(?:class|interface|object|enum\s+class)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:public|private|internal|protected|override|suspend|inline|open|\s)*fun\s+(?:<[^>]*>\s+)?(?:[A-Za-z_][\w<>?]*\.)?([A-Za-z_]\w*)\s*\("
            ),
        ),
    ),
    ".cpp": (
        (
            "class",
            re.compile(
                r"^\s*(?:template\s*<[^>]*>\s*)?(?:class|struct)\s+([A-Za-z_]\w*)\s*(?:[:{]|final\b)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:inline|static|virtual|constexpr|explicit|friend|\s)*(?:[A-Za-z_][\w:*&<>]*\s+)+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\([^;]*\)\s*(?:const|noexcept|override|final|\s)*\{"
            ),
        ),
    ),
    ".cs": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|internal|private|protected|abstract|sealed|static|partial|\s)*(?:class|interface|struct|record|enum)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "method",
            re.compile(
                r"^\s*(?:public|internal|private|protected|static|virtual|override|async|abstract|\s)+[A-Za-z_][\w<>\[\],.? ]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:where[^{]+)?\{"
            ),
        ),
    ),
    ".php": (
        (
            "class",
            re.compile(
                r"^\s*(?:final|abstract|readonly|\s)*(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:public|private|protected|static|final|abstract|\s)*function\s+([A-Za-z_]\w*)\s*\("
            ),
        ),
    ),
    ".swift": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|internal|private|fileprivate|open|final|\s)*(?:class|struct|enum|protocol|actor|extension)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:public|internal|private|fileprivate|open|static|class|override|mutating|\s)*func\s+([A-Za-z_]\w*)\s*[<(]"
            ),
        ),
    ),
    ".rb": (
        ("class", re.compile(r"^\s*(?:class|module)\s+([A-Za-z_][\w:]*)")),
        ("function", re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)")),
    ),
    ".ex": (
        ("class", re.compile(r"^\s*(?:defmodule|defprotocol|defimpl)\s+([A-Za-z_][\w.]*)")),
        ("function", re.compile(r"^\s*(?:defp?|defmacro)\s+([A-Za-z_]\w*[!?]?)")),
    ),
}
_DECL_PATTERNS[".jsx"] = _DECL_PATTERNS[".js"]
_DECL_PATTERNS[".ts"] = (
    *_DECL_PATTERNS[".js"],
    ("class", re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)\b")),
)
_DECL_PATTERNS[".tsx"] = _DECL_PATTERNS[".ts"]
_DECL_PATTERNS[".c"] = _DECL_PATTERNS[".cpp"]
_DECL_PATTERNS[".h"] = _DECL_PATTERNS[".cpp"]
_DECL_PATTERNS[".cc"] = _DECL_PATTERNS[".cpp"]
_DECL_PATTERNS[".hpp"] = _DECL_PATTERNS[".cpp"]
_DECL_PATTERNS[".exs"] = _DECL_PATTERNS[".ex"]

# Avoid double-counting Elixir/Ruby `def ... do` or single-line `def ..., do:`.
_BLOCK_OPEN_RE = re.compile(
    r"(?:^|\s)(?:class|module|def|defmodule|defprotocol|defimpl|defp|defmacro|if|unless|case|begin|while|until|for)\b(?!.*,\s*do:)"
)
_BLOCK_DO_ONLY_RE = re.compile(r"\bdo(?:\s*\|[^|]*\|)?\s*$")
_BLOCK_END_RE = re.compile(r"(?:^|[\s;])end(?:$|[\s;])")

# Tuple shapes matching CodeIndex tables.
PolySymbol = tuple[str, str, str, str, int, int, str, str]
PolyImport = tuple[str, str, str, int]
PolyEdge = tuple[str, str, str, int]
PolyRef = tuple[str, str, int, int]


def strip_comments_and_strings(source: str, *, suffix: str = ".ts") -> str:
    """Replace comments and string contents with spaces while keeping line/column positions."""
    ext = suffix.lower()
    hash_comments = ext in _HASH_COMMENT_EXTS or ext in _PHP_EXTS
    c_comments = ext not in _HASH_COMMENT_EXTS
    allow_backtick = ext in _BACKTICK_EXTS
    quotes = {'"', "'", "`"} if allow_backtick else {'"', "'"}

    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if c_comments and ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c_comments and ch == "/" and nxt == "*":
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
        if hash_comments and ch == "#":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "'" and ext == ".rs":
            # Rust lifetimes (`'a`, `'static`, `'_`) are not string literals.
            # Only treat `'` as a char literal when closed as `'x'` or `'\...'`.
            is_char_lit = (i + 2 < n and source[i + 2] == "'") or (
                i + 1 < n and source[i + 1] == "\\"
            )
            if not is_char_lit:
                out.append(ch)
                i += 1
                continue
        if ch in quotes:
            quote = ch
            is_go_raw = ext == ".go" and quote == "`"
            out.append(" ")
            i += 1
            while i < n:
                cur = source[i]
                if not is_go_raw and cur == "\\" and i + 1 < n:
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


def _extract_imports(
    ext: str,
    rel_path: str,
    raw: str,
    lineno: int,
    *,
    in_go_import_block: bool,
    imports: list[PolyImport],
) -> bool:
    """Append import entries for one raw line and return updated `in_go_import_block`."""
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
                return False
            gm = _GO_IMPORT_ENTRY_RE.match(raw)
            if gm:
                imports.append((rel_path, gm.group(2), gm.group(1) or "", lineno))
        elif stripped.startswith("import ("):
            return True
        else:
            gm = _GO_IMPORT_SINGLE_RE.match(raw)
            if gm:
                imports.append((rel_path, gm.group(2), gm.group(1) or "", lineno))
    elif ext == ".rs":
        rm_rs = _RUST_USE_RE.match(raw)
        if rm_rs:
            imports.append((rel_path, rm_rs.group(1).strip(), "", lineno))
    elif ext in {".java", ".kt"}:
        jm = _JAVA_IMPORT_RE.match(raw)
        if jm:
            imports.append((rel_path, jm.group(1), "", lineno))
    elif ext in {".c", ".h", ".cc", ".cpp", ".hpp"}:
        cm = _C_INCLUDE_RE.match(raw)
        if cm:
            imports.append((rel_path, cm.group(1), "", lineno))
    elif ext == ".cs":
        csm = _CS_USING_RE.match(raw)
        if csm:
            imports.append((rel_path, csm.group(1), "", lineno))
    elif ext == ".php":
        pm = _PHP_USE_RE.match(raw)
        if pm:
            imports.append((rel_path, pm.group(1), pm.group(2) or "", lineno))
    elif ext == ".swift":
        sm = _SWIFT_IMPORT_RE.match(raw)
        if sm:
            imports.append((rel_path, sm.group(1), "", lineno))
    elif ext == ".rb":
        rbm = _RUBY_REQ_RE.match(raw)
        if rbm:
            imports.append((rel_path, rbm.group(1), "", lineno))
    elif ext in {".ex", ".exs"}:
        em = _ELIXIR_USE_RE.match(raw)
        if em:
            imports.append((rel_path, em.group(1), "", lineno))
    return in_go_import_block


def extract_polyglot_facts(
    rel_path: str,
    suffix: str,
    source: str,
    *,
    max_refs: int = 2000,
) -> tuple[list[PolySymbol], list[PolyImport], list[PolyEdge], list[PolyRef]]:
    """Extract symbols, imports, scoped call edges, and capped/deduped refs.

    Uses compiled `tree-sitter` AST parsing when the optional `[ast]` extra is
    installed; falls back seamlessly to the built-in lexical analyzer otherwise.
    """
    ext = suffix.lower()
    from forge.context.treesitter import extract_treesitter_facts

    ts_result = extract_treesitter_facts(rel_path, ext, source, max_refs=max_refs)
    if ts_result is not None:
        return ts_result
    patterns = _DECL_PATTERNS.get(ext)
    if not patterns:
        return [], [], [], []

    raw_lines = source.splitlines()
    code_lines = strip_comments_and_strings(source, suffix=ext).splitlines()
    symbols: list[PolySymbol] = []
    imports: list[PolyImport] = []
    edges: list[PolyEdge] = []
    refs: list[PolyRef] = []
    seen_refs: set[tuple[str, int]] = set()

    # Stack of (name, kind, open_depth, sym_index_or_none)
    scopes: list[tuple[str, str, int, int | None]] = []
    depth = 0
    in_go_import_block = False
    block_end_lang = ext in _BLOCK_END_EXTS

    for idx, (raw, code) in enumerate(zip(raw_lines, code_lines, strict=False)):
        lineno = idx + 1

        in_go_import_block = _extract_imports(
            ext,
            rel_path,
            raw,
            lineno,
            in_go_import_block=in_go_import_block,
            imports=imports,
        )

        # Declarations (matched on comment/string-stripped code lines).
        declared_name: str | None = None
        stripped_code = code.strip()
        if stripped_code:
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
                    qual = f"{parent}.{name}" if parent and "." not in name else name
                    sym_kind = "method" if (kind == "function" and parent) else kind
                    sig = raw.strip()[:160]
                    sym_idx = len(symbols)
                    symbols.append((rel_path, name, qual, sym_kind, lineno, lineno, sig, ""))
                    if block_end_lang or "{" in code:
                        scopes.append((qual, sym_kind, depth + 1, sym_idx))
                    break

        # Scoped call-graph edges and capped, per-line-deduped identifier refs.
        caller = scopes[-1][0] if scopes else "<module>"
        if stripped_code:
            for cm in _CALL_RE.finditer(code):
                callee = cm.group(1)
                tail = callee.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
                if tail in _KEYWORDS or (declared_name is not None and callee == declared_name):
                    continue
                edges.append((rel_path, caller, callee, lineno))

            if len(refs) < max_refs:
                for im in _IDENT_RE.finditer(code):
                    ident = im.group(1)
                    if ident in _KEYWORDS or ident in _NOISE_REFS or len(ident) < 2:
                        continue
                    key = (ident, lineno)
                    if key in seen_refs:
                        continue
                    seen_refs.add(key)
                    refs.append((rel_path, ident, lineno, im.start(1)))
                    if len(refs) >= max_refs:
                        break

        # Track scope depth and close ended scopes with accurate `end_line`.
        if block_end_lang:
            opens = len(_BLOCK_OPEN_RE.findall(stripped_code)) if stripped_code else 0
            if opens == 0 and stripped_code and _BLOCK_DO_ONLY_RE.search(stripped_code):
                opens = 1
            closes = len(_BLOCK_END_RE.findall(stripped_code)) if stripped_code else 0
            depth = max(0, depth + opens - closes)
        else:
            opens = code.count("{")
            closes = code.count("}")
            depth = max(0, depth + opens - closes)
        while scopes and depth < scopes[-1][2]:
            _, _, _, s_idx = scopes.pop()
            if s_idx is not None:
                p, nm, q, k, start_l, _, sig, doc = symbols[s_idx]
                symbols[s_idx] = (p, nm, q, k, start_l, lineno, sig, doc)

    return symbols, imports, edges, refs
