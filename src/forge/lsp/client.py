"""Minimal LSP (Language Server Protocol) stdio client with Content-Length framing."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import unquote

from forge.errors import ToolError


def _norm_uri(uri: str) -> str:
    """Normalize file URIs across Windows drive-letter casing and `%3A` encoding."""
    return unquote(uri).replace("\\", "/").lower()


LANGUAGE_IDS: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".mjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".c": "c",
    ".h": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".php": "php",
    ".swift": "swift",
    ".rb": "ruby",
    ".ex": "elixir",
    ".exs": "elixir",
}

DEFAULT_LSP_SERVERS: dict[str, tuple[list[str], ...]] = {
    ".py": (["pyright-langserver", "--stdio"], ["pylsp"]),
    ".pyi": (["pyright-langserver", "--stdio"], ["pylsp"]),
    ".ts": (["typescript-language-server", "--stdio"],),
    ".tsx": (["typescript-language-server", "--stdio"],),
    ".js": (["typescript-language-server", "--stdio"],),
    ".jsx": (["typescript-language-server", "--stdio"],),
    ".mjs": (["typescript-language-server", "--stdio"],),
    ".go": (["gopls"],),
    ".rs": (["rust-analyzer"],),
    ".java": (["jdtls"],),
    ".kt": (["kotlin-language-server"],),
    ".c": (["clangd"],),
    ".h": (["clangd"],),
    ".cc": (["clangd"],),
    ".cpp": (["clangd"],),
    ".hpp": (["clangd"],),
    ".cs": (["csharp-ls"], ["omnisharp", "-lsp"]),
    ".php": (["intelephense", "--stdio"], ["phpactor", "language-server"]),
    ".swift": (["sourcekit-lsp"],),
    ".rb": (["ruby-lsp"], ["solargraph", "stdio"]),
    ".ex": (["elixir-ls"],),
    ".exs": (["elixir-ls"],),
}

_WIN_CMD_SCRIPT_RE = re.compile(r'"%dp0%\\([^"]+\.(?:c|m)?js)"', re.IGNORECASE)


def _unwrap_windows_shim(resolved: str, args: list[str]) -> list[str]:
    """Unwrap npm `.ps1`/`.cmd` shims on Windows to `[node, script, ...]` for reliable stdio."""
    low = resolved.lower()
    if low.endswith(".ps1"):
        cmd_sibling = Path(resolved).with_suffix(".cmd")
        if cmd_sibling.is_file():
            resolved = str(cmd_sibling)
            low = resolved.lower()
    if low.endswith(".cmd"):
        node_bin = shutil.which("node")
        if node_bin:
            try:
                text = Path(resolved).read_text(encoding="utf-8", errors="ignore")
                match = _WIN_CMD_SCRIPT_RE.search(text)
                if match:
                    script_path = Path(resolved).parent / match.group(1)
                    if script_path.is_file():
                        return [node_bin, str(script_path), *args]
            except OSError:
                pass
    return [resolved, *args]


def encode_lsp_message(payload: dict[str, Any]) -> bytes:
    """Encode a JSON-RPC message using standard LSP Content-Length framing."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


_MAX_LSP_MESSAGE_BYTES = 64 * 1024 * 1024


def read_lsp_message(stream: Any) -> dict[str, Any] | None:
    """Decode one LSP Content-Length framed JSON message from a binary stream."""
    content_length = 0
    while True:
        header_line = stream.readline()
        if not header_line:
            return None
        decoded = header_line.decode("ascii", errors="replace").strip()
        if not decoded:
            break
        if decoded.lower().startswith("content-length:"):
            try:
                content_length = int(decoded.split(":", 1)[1].strip())
            except ValueError:
                return None
    if content_length <= 0 or content_length > _MAX_LSP_MESSAGE_BYTES:
        return None
    remaining = content_length
    chunks: list[bytes] = []
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    return parsed if isinstance(parsed, dict) else None


class LSPClient:
    """Optional stdio LSP client; falls back cleanly to AST symbols when no server is installed."""

    def __init__(self, command: list[str], *, root_path: Path) -> None:
        self.command = command
        self.root_path = root_path.resolve()
        self._proc: subprocess.Popen[bytes] | None = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._responses: dict[int, dict[str, Any]] = {}
        self._diag_versions: dict[str, int] = {}
        self._closed = False
        self._reader_thread: threading.Thread | None = None
        self.diagnostics: dict[str, list[dict[str, Any]]] = {}

    def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        stdout = self._proc.stdout
        while True:
            try:
                msg = read_lsp_message(stdout)
            except Exception:
                msg = None
            if msg is None:
                with self._cond:
                    self._closed = True
                    self._cond.notify_all()
                return
            if msg.get("method") == "textDocument/publishDiagnostics":
                diag_params = msg.get("params")
                if isinstance(diag_params, dict):
                    uri = str(diag_params.get("uri", ""))
                    diags = diag_params.get("diagnostics")
                    if uri and isinstance(diags, list):
                        norm = _norm_uri(uri)
                        with self._cond:
                            self.diagnostics[norm] = [d for d in diags if isinstance(d, dict)]
                            self._diag_versions[norm] = self._diag_versions.get(norm, 0) + 1
                            self._cond.notify_all()
                continue
            if "id" in msg and "method" in msg:
                # Reply to server-initiated requests (e.g. client/registerCapability)
                # so conforming LSP servers do not stall waiting for a response.
                raw_id = msg.get("id")
                method = str(msg.get("method", ""))
                reply: dict[str, Any]
                if method in {
                    "client/registerCapability",
                    "client/unregisterCapability",
                    "window/workDoneProgress/create",
                }:
                    reply = {"jsonrpc": "2.0", "id": raw_id, "result": None}
                elif method == "workspace/configuration":
                    items = (msg.get("params") or {}).get("items") or []
                    reply = {"jsonrpc": "2.0", "id": raw_id, "result": [None for _ in items]}
                else:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": raw_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                with contextlib.suppress(OSError, ValueError):
                    proc = self._proc
                    if proc is not None and proc.stdin is not None:
                        with self._write_lock:
                            proc.stdin.write(encode_lsp_message(reply))
                            proc.stdin.flush()
                continue
            if "id" in msg and "method" not in msg:
                raw_id = msg.get("id")
                if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                    with self._cond:
                        if "error" in msg and msg["error"] is not None:
                            self._responses[raw_id] = {"__lsp_error__": msg["error"]}
                        else:
                            res = msg.get("result")
                            self._responses[raw_id] = (
                                res if isinstance(res, dict) else {"result": res}
                            )
                        self._cond.notify_all()

    @staticmethod
    def detect_server_for_suffix(suffix: str, *, repo_root: Path | None = None) -> list[str] | None:
        candidates = DEFAULT_LSP_SERVERS.get(suffix.lower())
        if not candidates:
            return None
        search_path: str | None = None
        if repo_root is not None:
            from forge.tools.shell import build_sanitized_env

            base_path = build_sanitized_env(cwd=repo_root).get("PATH", "")
            node_bin = repo_root / "node_modules" / ".bin"
            if node_bin.is_dir() and base_path:
                search_path = f"{node_bin}{os.pathsep}{base_path}"
            elif node_bin.is_dir():
                search_path = str(node_bin)
            else:
                search_path = base_path or None
        for cmd in candidates:
            resolved = shutil.which(cmd[0], path=search_path)
            if resolved:
                return _unwrap_windows_shim(resolved, cmd[1:])
        return None

    def _detect_tsserver_path(self) -> str | None:
        """Locate workspace or global `typescript/lib` for `typescript-language-server`."""
        local_lib = self.root_path / "node_modules" / "typescript" / "lib"
        if (local_lib / "tsserver.js").is_file():
            return str(local_lib)
        candidates: list[Path] = []
        for entry in self.command[1:]:
            p = Path(entry)
            if "typescript-language-server" in str(p).lower():
                # Global npm layout: <npm_root>/typescript-language-server/lib/cli.mjs
                # sibling:           <npm_root>/typescript/lib
                for parent in p.parents:
                    if parent.name.lower() == "node_modules":
                        candidates.append(parent / "typescript" / "lib")
                        break
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "npm" / "node_modules" / "typescript" / "lib")
        candidates.append(Path("/usr/local/lib/node_modules/typescript/lib"))
        candidates.append(Path("/usr/lib/node_modules/typescript/lib"))
        for cand in candidates:
            if (cand / "tsserver.js").is_file():
                return str(cand)
        return None

    def start(self) -> dict[str, Any]:
        from forge.tools.shell import build_sanitized_env

        env = build_sanitized_env(cwd=self.root_path)
        # Preserve npm global dir / APPDATA on Windows so `.cmd` shims locate node scripts.
        self._closed = False
        self._proc = subprocess.Popen(
            self.command,
            cwd=str(self.root_path),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        try:
            init_params: dict[str, Any] = {
                "processId": None,
                "rootUri": self.root_path.as_uri(),
                "capabilities": {"textDocument": {"publishDiagnostics": {}}},
            }
            if any("typescript-language-server" in str(c).lower() for c in self.command):
                ts_lib = self._detect_tsserver_path()
                if ts_lib:
                    init_params["initializationOptions"] = {"tsserver": {"path": ts_lib}}
            init_result = self.request("initialize", init_params)
            # LSP spec requires sending `initialized` notification after `initialize` response.
            with contextlib.suppress(Exception):
                self.notify("initialized", {})
            return init_result
        except Exception:
            self.close()
            raise

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise ToolError("LSP server is not started.")
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
        frame = encode_lsp_message(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        )
        with self._write_lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()
        deadline = time.monotonic() + max(0.1, timeout_seconds)
        with self._cond:
            while req_id not in self._responses:
                if self._closed:
                    raise ToolError(f"LSP server closed connection waiting for {method}.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ToolError(f"LSP request timed out waiting for {method}.")
                self._cond.wait(timeout=remaining)
            payload = self._responses.pop(req_id)
        if "__lsp_error__" in payload:
            raise ToolError(f"LSP error for {method}: {payload['__lsp_error__']}")
        return payload

    def diagnostics_version(self, uri: str) -> int:
        """Return monotonic update counter for `publishDiagnostics` events on `uri`."""
        norm = _norm_uri(uri)
        with self._lock:
            return self._diag_versions.get(norm, 0)

    def wait_for_diagnostics(
        self, uri: str, *, since_version: int = 0, timeout_seconds: float = 5.0
    ) -> list[dict[str, Any]]:
        """Block until a newer `publishDiagnostics` arrives for `uri` or timeout expires."""
        norm = _norm_uri(uri)
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._cond:
            while self._diag_versions.get(norm, 0) <= since_version:
                if self._closed:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            return list(self.diagnostics.get(norm, []))

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ToolError("LSP server is not started.")
        frame = encode_lsp_message({"jsonrpc": "2.0", "method": method, "params": params or {}})
        with self._write_lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def did_open(self, file_path: Path, language_id: str, text: str) -> None:
        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": file_path.resolve().as_uri(),
                    "languageId": language_id,
                    "version": 1,
                    "text": text,
                }
            },
        )

    def did_change(self, file_path: Path, version: int, text: str) -> None:
        self.notify(
            "textDocument/didChange",
            {
                "textDocument": {
                    "uri": file_path.resolve().as_uri(),
                    "version": version,
                },
                "contentChanges": [{"text": text}],
            },
        )

    def did_close(self, file_path: Path) -> None:
        self.notify(
            "textDocument/didClose",
            {"textDocument": {"uri": file_path.resolve().as_uri()}},
        )

    def document_symbols(self, file_path: Path) -> list[dict[str, Any]]:
        res = self.request(
            "textDocument/documentSymbol",
            {"textDocument": {"uri": file_path.resolve().as_uri()}},
        )
        raw = res.get("result")
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        with contextlib.suppress(Exception):
            self.request("shutdown", {}, timeout_seconds=2.0)
        with contextlib.suppress(Exception):
            self.notify("exit", {})
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.terminate()
            proc.wait(timeout=2.0)
        if proc.poll() is None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                proc.wait(timeout=1.0)
        if self._reader_thread is not None and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.0)
        if self._reader_thread is None or not self._reader_thread.is_alive():
            for pipe in (proc.stdout, proc.stderr):
                with contextlib.suppress(OSError):
                    if pipe:
                        pipe.close()
        self._proc = None

    def __enter__(self) -> LSPClient:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.close()


def get_symbols_with_fallback(repo_root: Path, rel_path: str) -> dict[str, Any]:
    """Return symbol info via Python AST or hybrid polyglot analyzer across all 13 languages."""
    from forge.context.polyglot import POLYGLOT_EXTS, extract_polyglot_facts

    full = (repo_root / rel_path).resolve()
    if not full.is_file():
        return {"engine": "unavailable", "path": rel_path, "symbols": []}
    suffix = full.suffix.lower()
    if suffix in {".py", ".pyi"}:
        from forge.context.symbols import extract_python_symbols

        text = full.read_text(encoding="utf-8", errors="replace")
        return {"engine": "ast", **extract_python_symbols(text, rel_path=rel_path).model_dump()}

    server = LSPClient.detect_server_for_suffix(suffix, repo_root=repo_root)
    if suffix in POLYGLOT_EXTS:
        text = full.read_text(encoding="utf-8", errors="replace")
        p_syms, p_imps, p_edges, _ = extract_polyglot_facts(rel_path, suffix, text)
        out: dict[str, Any] = {
            "engine": "lexical_degraded",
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
        if server is not None:
            out["lsp_server"] = server[0]
        return out
    if server is None:
        return {"engine": "unavailable", "path": rel_path, "symbols": []}
    return {"engine": "lsp_available", "server": server[0], "path": rel_path, "symbols": []}
