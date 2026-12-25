"""Incremental pure-Python repository code index (AST + call graph + SQLite FTS5/BM25)."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import os
import re
import sqlite3
import time
import warnings
from pathlib import Path
from typing import Any

from forge.context.polyglot import POLYGLOT_EXTS, extract_polyglot_facts
from forge.safety.path_policy import is_sensitive_read_path
from forge.safety.redact import redact_text

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".forge",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

_INDEX_SCHEMA_VERSION = "1"
_MAX_FILE_BYTES = 512_000
DEFAULT_MAX_INDEX_FILES = 10_000
_MAX_CHUNK_CHARS = 800
_TEXT_EXTS: frozenset[str] = frozenset(
    {
        ".py",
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
        ".rb",
        ".php",
        ".cs",
        ".swift",
        ".ex",
        ".exs",
        ".sh",
        ".sql",
        ".md",
        ".toml",
        ".yaml",
        ".yml",
        ".json",
        ".txt",
        ".cfg",
        ".ini",
        ".rst",
    }
)
_GENERIC_SYMBOL_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".js": (
        ("class", re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)")),
        (
            "function",
            re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
        ),
    ),
    ".go": (
        ("class", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("function", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")),
    ),
    ".rs": (
        (
            "class",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"),
        ),
        (
            "function",
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]"),
        ),
    ),
    ".java": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|private|protected)?\s*(?:abstract|final|static)?\s*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"
            ),
        ),
    ),
    ".kt": (
        (
            "class",
            re.compile(
                r"^\s*(?:data\s+|sealed\s+|open\s+)?(?:class|interface|object)\s+([A-Za-z_]\w*)"
            ),
        ),
        ("function", re.compile(r"^\s*(?:suspend\s+)?fun\s+([A-Za-z_]\w*)\s*[<(]")),
    ),
    ".cs": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|internal|private|protected)?\s*(?:abstract|sealed|static|partial)?\s*(?:class|interface|struct|record|enum)\s+([A-Za-z_]\w*)"
            ),
        ),
    ),
    ".rb": (
        ("class", re.compile(r"^\s*(?:class|module)\s+([A-Za-z_][\w:]*)")),
        ("function", re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[!?=]?)")),
    ),
    ".php": (
        (
            "class",
            re.compile(
                r"^\s*(?:final\s+|abstract\s+)?(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:public|private|protected|static|\s)*function\s+([A-Za-z_]\w*)\s*\("
            ),
        ),
    ),
    ".swift": (
        (
            "class",
            re.compile(
                r"^\s*(?:public|internal|private|fileprivate|final|\s)*(?:class|struct|enum|protocol|actor)\s+([A-Za-z_]\w*)"
            ),
        ),
        (
            "function",
            re.compile(
                r"^\s*(?:public|internal|private|fileprivate|static|\s)*func\s+([A-Za-z_]\w*)\s*[<(]"
            ),
        ),
    ),
    ".ex": (
        ("class", re.compile(r"^\s*defmodule\s+([A-Za-z_][\w.]*)")),
        ("function", re.compile(r"^\s*defp?\s+([A-Za-z_]\w*[!?]?)")),
    ),
    ".cpp": (("class", re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_]\w*)\s*(?:[:{]|final\b)")),),
}
_GENERIC_SYMBOL_PATTERNS[".exs"] = _GENERIC_SYMBOL_PATTERNS[".ex"]
_GENERIC_SYMBOL_PATTERNS[".hpp"] = _GENERIC_SYMBOL_PATTERNS[".cpp"]
_GENERIC_SYMBOL_PATTERNS[".cc"] = _GENERIC_SYMBOL_PATTERNS[".cpp"]
_GENERIC_SYMBOL_PATTERNS[".jsx"] = _GENERIC_SYMBOL_PATTERNS[".js"]
_GENERIC_SYMBOL_PATTERNS[".ts"] = (
    *_GENERIC_SYMBOL_PATTERNS[".js"],
    ("class", re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)\b")),
)
_GENERIC_SYMBOL_PATTERNS[".tsx"] = _GENERIC_SYMBOL_PATTERNS[".ts"]
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")


def _load_gitignore_rules(repo_root: Path) -> list[tuple[bool, bool, str]]:
    """Parse root `.gitignore` into `(negated, dir_only, pattern)` tuples (pure Python)."""
    gi = repo_root / ".gitignore"
    if not gi.is_file():
        return []
    rules: list[tuple[bool, bool, str]] = []
    try:
        lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        line = line.lstrip("/")
        if line:
            rules.append((negated, dir_only, line))
    return rules


def _is_gitignored(rel_path: str, *, is_dir: bool, rules: list[tuple[bool, bool, str]]) -> bool:
    """Best-effort pure-Python `.gitignore` match (last matching rule wins)."""
    if not rules:
        return False
    norm = rel_path.replace("\\", "/").strip("/")
    base = norm.rsplit("/", 1)[-1]
    ignored = False
    for negated, dir_only, pat in rules:
        if dir_only and not is_dir:
            parts = norm.split("/")[:-1]
            if not any(fnmatch.fnmatch(p, pat) for p in parts) and not fnmatch.fnmatch(
                "/".join(parts), pat
            ):
                continue
        elif "/" in pat:
            if not fnmatch.fnmatch(norm, pat):
                continue
        elif not fnmatch.fnmatch(base, pat) and not fnmatch.fnmatch(norm, pat):
            continue
        ignored = not negated
    return ignored


def _extract_generic_symbols(
    rel_path: str, suffix: str, source: str
) -> list[tuple[str, str, str, str, int, int, str, str]]:
    """Lightweight regex declaration extractor for JS/TS/Go/Rust (pure Python)."""
    patterns = _GENERIC_SYMBOL_PATTERNS.get(suffix.lower())
    if not patterns:
        return []
    out: list[tuple[str, str, str, str, int, int, str, str]] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        for kind, rx in patterns:
            m = rx.match(line)
            if m:
                name = m.group(1)
                out.append((rel_path, name, name, kind, lineno, lineno, line.strip()[:160], ""))
                break
    return out


_BASE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    qualname TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT NOT NULL,
    docstring TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols (name);
CREATE INDEX IF NOT EXISTS idx_symbols_qualname ON symbols (qualname);
CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols (path);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    module TEXT NOT NULL,
    alias TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_imports_path ON imports (path);
CREATE INDEX IF NOT EXISTS idx_imports_module ON imports (module);

CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    caller TEXT NOT NULL,
    callee TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edges_path ON edges (path);
CREATE INDEX IF NOT EXISTS idx_edges_callee ON edges (callee);
CREATE INDEX IF NOT EXISTS idx_edges_caller ON edges (caller);

CREATE TABLE IF NOT EXISTS refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refs_path ON refs (path);
CREATE INDEX IF NOT EXISTS idx_refs_name ON refs (name);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    symbol TEXT NOT NULL,
    line INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks (path);
"""


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases) if node.bases else ""
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    try:
        args = ast.unparse(node.args)
    except Exception:
        args = "..."
    ret = ""
    if node.returns is not None:
        try:
            ret = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret = ""
    return f"{prefix} {node.name}({args}){ret}"


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = [func.attr]
        cur = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _extract_python_facts(
    rel_path: str, source: str
) -> tuple[
    list[tuple[str, str, str, str, int, int, str, str]],
    list[tuple[str, str, str, int]],
    list[tuple[str, str, str, int]],
    list[tuple[str, str, int, int]],
    list[tuple[str, str, int, str]],
]:
    """Parse one Python source file into symbols, imports, call edges, refs, and chunks."""
    symbols: list[tuple[str, str, str, str, int, int, str, str]] = []
    imports: list[tuple[str, str, str, int]] = []
    edges: list[tuple[str, str, str, int]] = []
    refs: list[tuple[str, str, int, int]] = []
    chunks: list[tuple[str, str, int, str]] = []

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        chunks.append((rel_path, "<file>", 1, redact_text(source[:_MAX_CHUNK_CHARS])))
        return symbols, imports, edges, refs, chunks

    lines = source.splitlines()

    def _visit(node: ast.AST, scope: list[str]) -> None:
        caller = ".".join(scope) if scope else "<module>"
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            kind = (
                "class"
                if isinstance(node, ast.ClassDef)
                else ("method" if scope and scope[-1][:1].isupper() else "function")
            )
            qual = ".".join([*scope, node.name]) if scope else node.name
            end_line = int(getattr(node, "end_lineno", None) or node.lineno)
            sig = _format_signature(node)
            doc = (ast.get_docstring(node) or "").strip()[:300]
            symbols.append((rel_path, node.name, qual, kind, node.lineno, end_line, sig, doc))
            snippet = "\n".join(lines[node.lineno - 1 : min(end_line, node.lineno + 14)])
            chunks.append(
                (
                    rel_path,
                    qual,
                    node.lineno,
                    redact_text(f"{sig}\n{doc}\n{snippet}"[:_MAX_CHUNK_CHARS]),
                )
            )
            next_scope = [*scope, node.name]
            for child in ast.iter_child_nodes(node):
                _visit(child, next_scope)
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((rel_path, alias.name, alias.asname or "", node.lineno))
            return
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                imports.append((rel_path, full, alias.asname or "", node.lineno))
            return
        if isinstance(node, ast.Call):
            callee = _callee_name(node.func)
            if callee:
                edges.append((rel_path, caller, callee, node.lineno))
        elif isinstance(node, ast.Name):
            refs.append((rel_path, node.id, node.lineno, node.col_offset))
        elif isinstance(node, ast.Attribute):
            refs.append((rel_path, node.attr, node.lineno, node.col_offset))

        for child in ast.iter_child_nodes(node):
            _visit(child, scope)

    _visit(tree, [])
    if not chunks and source.strip():
        chunks.append((rel_path, "<module>", 1, redact_text(source[:_MAX_CHUNK_CHARS])))
    return symbols, imports, edges, refs, chunks


def _sanitize_fts_query(raw: str) -> str:
    tokens = _TOKEN_RE.findall(raw)
    if not tokens:
        return ""
    deduped = list(dict.fromkeys(tokens[:12]))
    return " OR ".join(f'"{tok}"' for tok in deduped)


class CodeIndex:
    """Persistent incremental SQLite code index stored inside `<forge_dir>/index.db`."""

    def __init__(
        self,
        repo_root: Path,
        *,
        forge_dir: str = ".forge",
        db_path: Path | None = None,
        max_file_bytes: int = _MAX_FILE_BYTES,
        max_files: int = DEFAULT_MAX_INDEX_FILES,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.forge_dir = forge_dir.replace("\\", "/").strip().strip("/") or ".forge"
        self.db_path = db_path or (self.repo_root / self.forge_dir / "index.db")
        self.max_file_bytes = max_file_bytes
        self.max_files = max(1, max_files)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=15000;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_BASE_SCHEMA_SQL)
        self._fts_enabled = self._init_fts()
        self._conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('schema_version', ?)",
            (_INDEX_SCHEMA_VERSION,),
        )
        self._conn.commit()

    def _init_fts(self) -> bool:
        try:
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS fts_chunks
                USING fts5(path, symbol, body, tokenize='unicode61')
                """
            )
            return True
        except sqlite3.OperationalError:
            return False

    @property
    def fts_enabled(self) -> bool:
        return self._fts_enabled

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> CodeIndex:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _iter_repo_files(self) -> tuple[dict[str, Path], bool]:
        skip_dirs = set(_IGNORED_DIRS) | {self.forge_dir.split("/")[0]}
        gi_rules = _load_gitignore_rules(self.repo_root)
        found: dict[str, Path] = {}
        truncated = False
        for dirpath, dirnames, filenames in os.walk(self.repo_root):
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in skip_dirs:
                    continue
                d_rel = os.path.relpath(os.path.join(dirpath, d), self.repo_root).replace("\\", "/")
                if _is_gitignored(d_rel, is_dir=True, rules=gi_rules):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                if full.suffix.lower() not in _TEXT_EXTS:
                    continue
                rel = os.path.relpath(full, self.repo_root).replace("\\", "/")
                if is_sensitive_read_path(rel) or _is_gitignored(rel, is_dir=False, rules=gi_rules):
                    continue
                found[rel] = full
                if len(found) >= self.max_files:
                    truncated = True
                    return found, truncated
        return found, truncated

    def _delete_path(self, rel_path: str) -> None:
        for table in ("symbols", "imports", "edges", "refs", "chunks", "files"):
            self._conn.execute(
                f"DELETE FROM {table} WHERE path = ?",  # nosec B608
                (rel_path,),
            )
        if self._fts_enabled:
            self._conn.execute("DELETE FROM fts_chunks WHERE path = ?", (rel_path,))

    def sync(self) -> dict[str, int]:
        """Incrementally update the index for added, modified, and deleted files."""
        start = time.perf_counter()
        existing = {
            str(r["path"]): (float(r["mtime"]), int(r["size"]), str(r["sha256"]))
            for r in self._conn.execute("SELECT path, mtime, size, sha256 FROM files").fetchall()
        }
        on_disk, truncated = self._iter_repo_files()
        indexed = 0
        skipped = 0
        removed = 0

        with self._conn:
            for stale in sorted(set(existing) - set(on_disk)):
                self._delete_path(stale)
                removed += 1

            for rel, full in sorted(on_disk.items()):
                try:
                    st = full.stat()
                except OSError:
                    continue
                if st.st_size > self.max_file_bytes:
                    skipped += 1
                    continue
                prev = existing.get(rel)
                if prev is not None and prev[0] == st.st_mtime and prev[1] == st.st_size:
                    skipped += 1
                    continue
                try:
                    raw = full.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw[:4096]:
                    skipped += 1
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                if prev is not None and prev[2] == digest:
                    self._conn.execute(
                        "UPDATE files SET mtime = ?, size = ? WHERE path = ?",
                        (st.st_mtime, st.st_size, rel),
                    )
                    skipped += 1
                    continue

                text = raw.decode("utf-8", errors="replace")
                # Only delete existing rows when updating a previously indexed file.
                # On cold sync (prev is None), calling DELETE on FTS5 virtual tables
                # triggers an O(N) full-table scan per file (O(N^2) overall).
                if prev is not None:
                    self._delete_path(rel)
                self._conn.execute(
                    "INSERT INTO files (path, mtime, size, sha256) VALUES (?, ?, ?, ?)",
                    (rel, st.st_mtime, st.st_size, digest),
                )
                if full.suffix.lower() == ".py":
                    symbols, imports, edges, refs, chunks = _extract_python_facts(rel, text)
                    if symbols:
                        self._conn.executemany(
                            """
                            INSERT INTO symbols (path, name, qualname, kind, line, end_line, signature, docstring)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            symbols,
                        )
                    if imports:
                        self._conn.executemany(
                            "INSERT INTO imports (path, module, alias, line) VALUES (?, ?, ?, ?)",
                            imports,
                        )
                    if edges:
                        self._conn.executemany(
                            "INSERT INTO edges (path, caller, callee, line) VALUES (?, ?, ?, ?)",
                            edges,
                        )
                    if refs:
                        self._conn.executemany(
                            "INSERT INTO refs (path, name, line, col) VALUES (?, ?, ?, ?)",
                            refs,
                        )
                else:
                    if full.suffix.lower() in POLYGLOT_EXTS:
                        p_syms, p_imps, p_edges, p_refs = extract_polyglot_facts(
                            rel, full.suffix, text
                        )
                        if p_syms:
                            self._conn.executemany(
                                """
                                INSERT INTO symbols (path, name, qualname, kind, line, end_line, signature, docstring)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                p_syms,
                            )
                        if p_imps:
                            self._conn.executemany(
                                "INSERT INTO imports (path, module, alias, line) VALUES (?, ?, ?, ?)",
                                p_imps,
                            )
                        if p_edges:
                            self._conn.executemany(
                                "INSERT INTO edges (path, caller, callee, line) VALUES (?, ?, ?, ?)",
                                p_edges,
                            )
                        if p_refs:
                            self._conn.executemany(
                                "INSERT INTO refs (path, name, line, col) VALUES (?, ?, ?, ?)",
                                p_refs,
                            )
                    else:
                        generic_syms = _extract_generic_symbols(rel, full.suffix, text)
                        if generic_syms:
                            self._conn.executemany(
                                """
                                INSERT INTO symbols (path, name, qualname, kind, line, end_line, signature, docstring)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                generic_syms,
                            )
                    chunks = []
                    for i in range(0, min(len(text), _MAX_CHUNK_CHARS * 6), _MAX_CHUNK_CHARS):
                        part = text[i : i + _MAX_CHUNK_CHARS].strip()
                        if part:
                            line_no = text.count("\n", 0, i) + 1
                            chunks.append((rel, "<doc>", line_no, redact_text(part)))

                if chunks:
                    self._conn.executemany(
                        "INSERT INTO chunks (path, symbol, line, body) VALUES (?, ?, ?, ?)",
                        chunks,
                    )
                    if self._fts_enabled:
                        self._conn.executemany(
                            "INSERT INTO fts_chunks (path, symbol, body) VALUES (?, ?, ?)",
                            [(p, s, b) for p, s, _, b in chunks],
                        )
                indexed += 1

        duration_ms = int((time.perf_counter() - start) * 1000)
        return {
            "indexed": indexed,
            "skipped": skipped,
            "removed": removed,
            "total_files": len(on_disk),
            "truncated": 1 if truncated else 0,
            "duration_ms": duration_ms,
        }

    def find_definition(self, name: str, *, limit: int = 25) -> list[dict[str, Any]]:
        """Find symbol definitions matching `name` (exact name/qualname first)."""
        needle = name.strip()
        if not needle:
            return []
        rows = self._conn.execute(
            """
            SELECT path, name, qualname, kind, line, end_line, signature, docstring
            FROM symbols
            WHERE name = ? OR qualname = ? OR name LIKE ?
            ORDER BY
                CASE WHEN qualname = ? THEN 0 WHEN name = ? THEN 1 ELSE 2 END,
                path ASC,
                line ASC
            LIMIT ?
            """,
            (needle, needle, f"%{needle}%", needle, needle, max(1, min(limit, 100))),
        ).fetchall()
        return [
            {
                "path": str(r["path"]),
                "name": str(r["name"]),
                "qualname": str(r["qualname"]),
                "kind": str(r["kind"]),
                "line": int(r["line"]),
                "end_line": int(r["end_line"]),
                "signature": str(r["signature"]),
                "docstring": str(r["docstring"]),
            }
            for r in rows
            if not is_sensitive_read_path(str(r["path"]))
        ]

    def find_references(self, name: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """Find AST identifier/attribute references matching `name`."""
        needle = name.strip()
        if not needle:
            return []
        rows = self._conn.execute(
            """
            SELECT path, name, line, col
            FROM refs
            WHERE name = ?
            ORDER BY path ASC, line ASC, col ASC
            LIMIT ?
            """,
            (needle, max(1, min(limit, 200))),
        ).fetchall()
        return [
            {
                "path": str(r["path"]),
                "name": str(r["name"]),
                "line": int(r["line"]),
                "col": int(r["col"]),
            }
            for r in rows
            if not is_sensitive_read_path(str(r["path"]))
        ]

    def find_callers(self, name: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """Find AST call-graph edges invoking `name` (direct or `obj.name`)."""
        needle = name.strip()
        if not needle:
            return []
        rows = self._conn.execute(
            """
            SELECT path, caller, callee, line
            FROM edges
            WHERE callee = ? OR callee LIKE ?
            ORDER BY path ASC, line ASC
            LIMIT ?
            """,
            (needle, f"%.{needle}", max(1, min(limit, 200))),
        ).fetchall()
        return [
            {
                "path": str(r["path"]),
                "caller": str(r["caller"]),
                "callee": str(r["callee"]),
                "line": int(r["line"]),
            }
            for r in rows
            if not is_sensitive_read_path(str(r["path"]))
        ]

    def semantic_search(self, query: str, *, limit: int = 15) -> list[dict[str, Any]]:
        """BM25-ranked FTS5 search over indexed symbols and chunks (LIKE fallback if no FTS5)."""
        capped = max(1, min(limit, 50))
        if self._fts_enabled:
            safe_q = _sanitize_fts_query(query)
            if not safe_q:
                return []
            try:
                rows = self._conn.execute(
                    """
                    SELECT path, symbol, snippet(fts_chunks, 2, '[', ']', '...', 24) AS snippet,
                           bm25(fts_chunks) AS score
                    FROM fts_chunks
                    WHERE fts_chunks MATCH ?
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (safe_q, capped),
                ).fetchall()
                return [
                    {
                        "path": str(r["path"]),
                        "symbol": str(r["symbol"]),
                        "snippet": redact_text(str(r["snippet"])),
                        "score": round(float(r["score"]), 4),
                        "engine": "fts5_bm25",
                    }
                    for r in rows
                    if not is_sensitive_read_path(str(r["path"]))
                ]
            except sqlite3.OperationalError:
                pass

        tokens = list(dict.fromkeys(_TOKEN_RE.findall(query.lower())[:8]))
        if not tokens:
            return []
        clauses = " OR ".join("LOWER(body) LIKE ?" for _ in tokens)
        params: list[Any] = [f"%{t}%" for t in tokens]
        params.append(capped * 3)
        rows = self._conn.execute(
            f"SELECT path, symbol, line, body FROM chunks WHERE {clauses} LIMIT ?",  # nosec B608
            params,
        ).fetchall()
        scored: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            rel = str(r["path"])
            if is_sensitive_read_path(rel):
                continue
            body_l = str(r["body"]).lower()
            hits = sum(body_l.count(t) for t in tokens)
            scored.append(
                (
                    hits,
                    {
                        "path": rel,
                        "symbol": str(r["symbol"]),
                        "line": int(r["line"]),
                        "snippet": redact_text(str(r["body"])[:240]),
                        "score": float(hits),
                        "engine": "like_fallback",
                    },
                )
            )
        scored.sort(key=lambda pair: (-pair[0], pair[1]["path"]))
        return [item for _, item in scored[:capped]]

    def summary_for_keywords(self, keywords: list[str], *, limit: int = 10) -> str:
        """Render a concise context snippet of top matching definitions and callers."""
        if not keywords:
            return ""
        query = " ".join(keywords[:8])
        hits = self.semantic_search(query, limit=limit)
        lines: list[str] = []
        for h in hits:
            snippet = str(h.get("snippet", "")).replace("\n", " ")[:120]
            lines.append(f"{h['path']} ({h['symbol']}): {snippet}")
        for kw in keywords[:3]:
            defs = self.find_definition(kw, limit=2)
            for d in defs:
                callers = self.find_callers(d["name"], limit=3)
                caller_str = (
                    ", ".join(f"{c['path']}:{c['line']}:{c['caller']}" for c in callers)
                    if callers
                    else "none"
                )
                lines.append(
                    f"def {d['qualname']} @ {d['path']}:{d['line']} | callers: {caller_str}"
                )
        deduped = list(dict.fromkeys(lines))
        return "\n".join(deduped[:limit])
