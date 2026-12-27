"""Live multi-language LSP session manager with explicit AST degraded fallback."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from forge.lsp.client import LANGUAGE_IDS, LSPClient, _norm_uri


class LSPDiagnostic(BaseModel):
    """Normalized diagnostic entry returned by a live LSP server."""

    path: str
    line: int
    severity: int = 1  # 1=Error, 2=Warning, 3=Info, 4=Hint
    message: str
    source: str = "lsp"


class LSPDiagnosticsReport(BaseModel):
    """Result from querying diagnostics for a file or set of files."""

    engine: str  # "lsp" | "ast_degraded" | "unavailable"
    server: str = ""
    diagnostics: list[LSPDiagnostic] = Field(default_factory=list)


class LSPManager:
    """Lazily manages per-language LSPClient sessions inside a workspace root."""

    def __init__(self, repo_root: Path) -> None:
        import threading

        self.repo_root = repo_root.resolve()
        self._lock = threading.Lock()
        self._clients: dict[str, LSPClient] = {}
        self._clients_by_server: dict[tuple[str, ...], LSPClient] = {}
        self._unavailable_suffixes: set[str] = set()
        self._failed_cmds: set[tuple[str, ...]] = set()
        self._doc_versions: dict[str, int] = {}
        self._open_paths: dict[str, tuple[LSPClient, Path]] = {}

    @staticmethod
    def _is_alive(client: LSPClient) -> bool:
        if getattr(client, "_closed", False):
            return False
        proc = getattr(client, "_proc", None)
        return proc is None or proc.poll() is None

    def _evict_client(self, dead: LSPClient) -> None:
        with self._lock:
            for k in [k for k, v in self._clients.items() if v is dead]:
                self._clients.pop(k, None)
            for sk in [sk for sk, v in self._clients_by_server.items() if v is dead]:
                self._clients_by_server.pop(sk, None)
            for uri in [u for u, (c, _) in self._open_paths.items() if c is dead]:
                self._open_paths.pop(uri, None)
                self._doc_versions.pop(uri, None)
        with contextlib.suppress(Exception):
            dead.close()

    def _sync_document(self, client: LSPClient, full: Path, lang_id: str, text: str) -> None:
        uri = _norm_uri(full.as_uri())
        with self._lock:
            if uri not in self._doc_versions:
                client.did_open(full, lang_id, text)
                self._doc_versions[uri] = 1
                self._open_paths[uri] = (client, full)
            else:
                next_ver = self._doc_versions[uri] + 1
                client.did_change(full, next_ver, text)
                self._doc_versions[uri] = next_ver

    def _get_or_start(self, suffix: str) -> LSPClient | None:
        key = suffix.lower()
        with self._lock:
            cached = self._clients.get(key)
        if cached is not None:
            if self._is_alive(cached):
                return cached
            self._evict_client(cached)
        with self._lock:
            if key in self._unavailable_suffixes:
                return None
        cmd = LSPClient.detect_server_for_suffix(key, repo_root=self.repo_root)
        if cmd is None:
            with self._lock:
                self._unavailable_suffixes.add(key)
            return None
        cmd_key = tuple(cmd)
        with self._lock:
            if cmd_key in self._failed_cmds:
                self._unavailable_suffixes.add(key)
                return None
            existing = self._clients_by_server.get(cmd_key)
        if existing is not None:
            if self._is_alive(existing):
                with self._lock:
                    self._clients[key] = existing
                return existing
            self._evict_client(existing)
        client = LSPClient(cmd, root_path=self.repo_root)
        try:
            client.start()
        except Exception:
            client.close()
            with self._lock:
                self._failed_cmds.add(cmd_key)
                self._unavailable_suffixes.add(key)
            return None
        with self._lock:
            self._clients_by_server[cmd_key] = client
            self._clients[key] = client
        return client

    def _safe_file(self, rel_path: str) -> Path | None:
        full = (self.repo_root / rel_path).resolve()
        try:
            full.relative_to(self.repo_root)
        except ValueError:
            return None
        return full if full.is_file() else None

    def get_diagnostics(self, rel_path: str, *, wait_seconds: float = 5.0) -> LSPDiagnosticsReport:
        """Return live LSP diagnostics when available, else explicit AST degraded fallback."""
        full = self._safe_file(rel_path)
        if full is None:
            return LSPDiagnosticsReport(engine="unavailable")
        suffix = full.suffix.lower()
        client = self._get_or_start(suffix)
        if client is None:
            if suffix in {".py", ".pyi"}:
                try:
                    source = full.read_text(encoding="utf-8", errors="replace")
                    import ast
                    import warnings

                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", SyntaxWarning)
                        ast.parse(source, filename=rel_path)
                    return LSPDiagnosticsReport(engine="ast_degraded", diagnostics=[])
                except SyntaxError as exc:
                    return LSPDiagnosticsReport(
                        engine="ast_degraded",
                        diagnostics=[
                            LSPDiagnostic(
                                path=rel_path,
                                line=int(exc.lineno or 1),
                                severity=1,
                                message=str(exc.msg),
                                source="python-ast",
                            )
                        ],
                    )
                except OSError:
                    return LSPDiagnosticsReport(engine="unavailable")
            return LSPDiagnosticsReport(engine="unavailable")

        lang_id = LANGUAGE_IDS.get(suffix, "plaintext")
        text = full.read_text(encoding="utf-8", errors="replace")
        uri = full.as_uri()
        since_ver = client.diagnostics_version(uri) if hasattr(client, "diagnostics_version") else 0
        try:
            self._sync_document(client, full, lang_id, text)
            if hasattr(client, "wait_for_diagnostics"):
                raw_diags = client.wait_for_diagnostics(
                    uri, since_version=since_ver, timeout_seconds=wait_seconds
                )
            else:
                with contextlib.suppress(Exception):
                    client.document_symbols(full)
                raw_diags = client.diagnostics.get(_norm_uri(uri), [])
        except Exception:
            return LSPDiagnosticsReport(engine="unavailable", server=client.command[0])

        parsed: list[LSPDiagnostic] = []
        for entry in raw_diags:
            rng = entry.get("range") or {}
            start = rng.get("start") or {}
            line = int(start.get("line", 0)) + 1
            parsed.append(
                LSPDiagnostic(
                    path=rel_path,
                    line=line,
                    severity=int(entry.get("severity", 1)),
                    message=str(entry.get("message", "")),
                    source=str(entry.get("source") or client.command[0]),
                )
            )
        return LSPDiagnosticsReport(engine="lsp", server=client.command[0], diagnostics=parsed)

    def get_symbols(self, rel_path: str) -> dict[str, Any]:
        """Return symbols via live LSP if running/available, else AST fallback labeled degraded."""
        full = self._safe_file(rel_path)
        if full is None:
            return {"engine": "unavailable", "path": rel_path, "symbols": []}
        suffix = full.suffix.lower()
        client = self._get_or_start(suffix)
        if client is not None:
            lang_id = LANGUAGE_IDS.get(suffix, "plaintext")
            text = full.read_text(encoding="utf-8", errors="replace")
            try:
                self._sync_document(client, full, lang_id, text)
                symbols = client.document_symbols(full)
                return {
                    "engine": "lsp",
                    "server": client.command[0],
                    "path": rel_path,
                    "symbols": symbols,
                }
            except Exception:
                pass
        if suffix in {".py", ".pyi"}:
            from forge.context.symbols import extract_python_symbols

            text = full.read_text(encoding="utf-8", errors="replace")
            return {
                "engine": "ast_degraded",
                **extract_python_symbols(text, rel_path=rel_path).model_dump(),
            }
        from forge.context.polyglot import POLYGLOT_EXTS, extract_polyglot_facts

        if suffix in POLYGLOT_EXTS:
            from forge.context.treesitter import has_treesitter_for

            text = full.read_text(encoding="utf-8", errors="replace")
            p_syms, p_imps, p_edges, _ = extract_polyglot_facts(rel_path, suffix, text)
            engine = "tree_sitter" if has_treesitter_for(suffix) else "lexical_degraded"
            return {
                "engine": engine,
                "path": rel_path,
                "language": LANGUAGE_IDS.get(suffix, suffix.lstrip(".")),
                "imports": sorted({i[1] for i in p_imps})[:40],
                "call_count": len(p_edges),
                "symbols": [
                    {
                        "name": s[1],
                        "qualname": s[2],
                        "kind": s[3],
                        "line": s[4],
                        "end_line": s[5],
                        "signature": s[6],
                    }
                    for s in p_syms[:120]
                ],
            }
        return {"engine": "unavailable", "path": rel_path, "symbols": []}

    def close(self) -> None:
        with self._lock:
            open_snapshot = list(self._open_paths.values())
            self._open_paths.clear()
            self._doc_versions.clear()
            clients_snapshot = [*self._clients_by_server.values(), *self._clients.values()]
            self._clients_by_server.clear()
            self._clients.clear()
            self._unavailable_suffixes.clear()
            self._failed_cmds.clear()
        for client, path in open_snapshot:
            with contextlib.suppress(Exception):
                client.did_close(path)
        seen: set[int] = set()
        for client in clients_snapshot:
            cid = id(client)
            if cid in seen:
                continue
            seen.add(cid)
            with contextlib.suppress(Exception):
                client.close()
