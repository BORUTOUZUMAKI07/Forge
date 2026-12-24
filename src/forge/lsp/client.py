"""Minimal LSP (Language Server Protocol) stdio client with Content-Length framing."""

from __future__ import annotations

import contextlib
import json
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


DEFAULT_LSP_SERVERS: dict[str, list[str]] = {
    ".py": ["pyright-langserver", "--stdio"],
    ".ts": ["typescript-language-server", "--stdio"],
    ".tsx": ["typescript-language-server", "--stdio"],
    ".js": ["typescript-language-server", "--stdio"],
    ".go": ["gopls"],
    ".rs": ["rust-analyzer"],
}


def encode_lsp_message(payload: dict[str, Any]) -> bytes:
    """Encode a JSON-RPC message using standard LSP Content-Length framing."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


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
    if content_length <= 0:
        return None
    raw_body = stream.read(content_length)
    if not raw_body:
        return None
    parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
    return parsed if isinstance(parsed, dict) else None


class LSPClient:
    """Optional stdio LSP client; falls back cleanly to AST symbols when no server is installed."""

    def __init__(self, command: list[str], *, root_path: Path) -> None:
        self.command = command
        self.root_path = root_path.resolve()
        self._proc: subprocess.Popen[bytes] | None = None
        self._next_id = 1
        self._lock = threading.Lock()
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
            if "id" in msg and "method" not in msg:
                raw_id = msg.get("id")
                if isinstance(raw_id, int):
                    with self._cond:
                        res = msg.get("result")
                        self._responses[raw_id] = res if isinstance(res, dict) else {"result": res}
                        self._cond.notify_all()

    @staticmethod
    def detect_server_for_suffix(suffix: str) -> list[str] | None:
        cmd = DEFAULT_LSP_SERVERS.get(suffix.lower())
        if not cmd:
            return None
        resolved = shutil.which(cmd[0])
        if not resolved:
            return None
        # On Windows, npm installs `.ps1` + `.cmd` shims; unwrap to `[node, script]` for reliable stdio.
        if resolved.lower().endswith(".ps1"):
            cmd_sibling = Path(resolved).with_suffix(".cmd")
            if cmd_sibling.is_file():
                resolved = str(cmd_sibling)
        if resolved.lower().endswith(".cmd"):
            node_bin = shutil.which("node")
            if node_bin:
                try:
                    text = Path(resolved).read_text(encoding="utf-8", errors="ignore")
                    import re

                    match = re.search(r'"%dp0%\\([^"]+\.(?:c|m)?js)"', text, re.IGNORECASE)
                    if match:
                        script_path = Path(resolved).parent / match.group(1)
                        if script_path.is_file():
                            return [node_bin, str(script_path), *cmd[1:]]
                except OSError:
                    pass
        return [resolved, *cmd[1:]]

    def start(self) -> dict[str, Any]:
        from forge.tools.shell import build_sanitized_env

        env = build_sanitized_env()
        # Preserve npm global dir / APPDATA on Windows so `.cmd` shims locate node scripts.
        self._closed = False
        self._proc = subprocess.Popen(
            self.command,
            cwd=str(self.root_path),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        init_result = self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": self.root_path.as_uri(),
                "capabilities": {},
            },
        )
        # LSP spec requires sending `initialized` notification after `initialize` response.
        with contextlib.suppress(Exception):
            self.notify("initialized", {})
        return init_result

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
        self._proc.stdin.write(
            encode_lsp_message(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
            )
        )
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
            return self._responses.pop(req_id)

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
        self._proc.stdin.write(
            encode_lsp_message({"jsonrpc": "2.0", "method": method, "params": params or {}})
        )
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
        if self._proc is None:
            return
        with contextlib.suppress(Exception):
            self.request("shutdown", {})
        with contextlib.suppress(OSError):
            if self._proc.stdin:
                self._proc.stdin.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._proc.terminate()
            self._proc.wait(timeout=2.0)
        with contextlib.suppress(OSError):
            self._proc.kill()
        for pipe in (self._proc.stdout, self._proc.stderr):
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
    """Return symbol info using AST for Python (or detected LSP metadata)."""
    full = (repo_root / rel_path).resolve()
    if rel_path.endswith((".py", ".pyi")) and full.is_file():
        from forge.context.symbols import extract_python_symbols

        text = full.read_text(encoding="utf-8", errors="replace")
        return {"engine": "ast", **extract_python_symbols(text, rel_path=rel_path).model_dump()}
    server = LSPClient.detect_server_for_suffix(full.suffix)
    if server is None:
        return {"engine": "unavailable", "path": rel_path, "symbols": []}
    return {"engine": "lsp_available", "server": server[0], "path": rel_path, "symbols": []}
