"""Pure-Python loopback-only HTTP + SSE server for the Forge Local Web IDE Workbench.

Modularized into:
- `forge.web.routes`: authenticated GET/POST `/api/*` dispatchers
- `forge.web.fs_utils`: pruned tree walk, EOL/BOM-safe writes, safe env status/updates
- `forge.web.events`: SSE EventHub & InteractiveApprovalBridge
- `forge.web.state`: WorkbenchState controller (AgentRunner, diff cache, LSP, embeddings, shell)
- `forge.web.ide_ops`: local Go-to-Def, Find Refs, Rename, AI Tab, provider status
- `forge.web.git_ops`: safe git/GitHub & hunk helpers
- `forge.web.security`: token, Host, and Origin CSRF guards
"""

from __future__ import annotations

import contextlib
import json
import mimetypes
import queue
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from forge.web.events import EventHub as _EventHub
from forge.web.events import InteractiveApprovalBridge as _InteractiveApprovalBridge
from forge.web.fs_utils import _IGNORED_TREE_DIRS
from forge.web.fs_utils import list_repo_tree as _list_repo_tree
from forge.web.fs_utils import read_safe_env_status as _read_safe_env_status
from forge.web.fs_utils import strip_ansi as _strip_ansi
from forge.web.fs_utils import update_local_env as _update_local_env
from forge.web.fs_utils import write_preserving_eol_and_bom as _write_preserving_eol_and_bom
from forge.web.routes import dispatch_api_get, dispatch_api_post
from forge.web.security import (
    COOKIE_NAME,
    extract_token,
    generate_session_token,
    is_valid_host,
    is_valid_origin,
    verify_token,
)
from forge.web.state import WorkbenchState as _WorkbenchState

__all__ = [
    "ForgeWebServer",
    "_EventHub",
    "_IGNORED_TREE_DIRS",
    "_InteractiveApprovalBridge",
    "_WorkbenchState",
    "_list_repo_tree",
    "_read_safe_env_status",
    "_strip_ansi",
    "_update_local_env",
    "_write_preserving_eol_and_bom",
    "start_web_server",
]

_STATIC_DIR = Path(__file__).parent / "static"
_MAX_BODY_BYTES = 2 * 1024 * 1024


def _make_handler(server_ref: ForgeWebServer) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: Any, *, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            *,
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_host_origin(self) -> bool:
            host = self.headers.get("Host", "")
            if not is_valid_host(host, server_ref.port):
                self._send_json({"error": "Invalid Host header."}, status=HTTPStatus.FORBIDDEN)
                return False
            origin = self.headers.get("Origin")
            if not is_valid_origin(origin, server_ref.port):
                self._send_json(
                    {"error": "Cross-origin request blocked."}, status=HTTPStatus.FORBIDDEN
                )
                return False
            return True

        def _require_auth(self, query: dict[str, list[str]]) -> bool:
            q_tok = query.get("token", [None])[0]
            provided = extract_token(dict(self.headers.items()), query_token=q_tok)
            if not verify_token(provided, server_ref.token):
                self._send_json(
                    {"error": "Unauthorized: valid launch token required."},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
            return True

        def _read_json_body(self) -> tuple[dict[str, Any] | None, int | None]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return {}, None
            if length > _MAX_BODY_BYTES:
                return None, HTTPStatus.REQUEST_ENTITY_TOO_LARGE
            if length <= 0:
                return {}, None
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return {}, None
            return (parsed if isinstance(parsed, dict) else {}), None

        def _handle_sse(self) -> None:
            ws = server_ref.state
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = ws.hub.subscribe()
            try:
                hello = json.dumps({"running": ws.is_running()})
                self.wfile.write(f"event: connected\ndata: {hello}\n\n".encode())
                self.wfile.flush()
                while not server_ref._stop_event.is_set():
                    try:
                        msg = q.get(timeout=15.0)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                ws.hub.unsubscribe(q)

        def do_GET(self) -> None:
            if not self._check_host_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/":
                q_tok = query.get("token", [None])[0]
                provided = extract_token(dict(self.headers.items()), query_token=q_tok)
                if not verify_token(provided, server_ref.token):
                    html = (
                        b"<!doctype html><html><body style='font-family:sans-serif;background:#0c0c0e;"
                        b"color:#ececef;padding:48px'><h2>Forge Local Web IDE</h2>"
                        b"<p>Unauthorized. Open the exact authenticated launch URL printed by "
                        b"<code>forge web</code>.</p></body></html>"
                    )
                    self._send_bytes(
                        html, "text/html; charset=utf-8", status=HTTPStatus.UNAUTHORIZED
                    )
                    return
                index_file = _STATIC_DIR / "index.html"
                cookie_hdr = f"{COOKIE_NAME}={server_ref.token}; HttpOnly; SameSite=Strict; Path=/"
                self._send_bytes(
                    index_file.read_bytes(),
                    "text/html; charset=utf-8",
                    extra_headers={"Set-Cookie": cookie_hdr},
                )
                return

            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                if not rel or ".." in rel or "\\" in rel or rel.startswith("/"):
                    self._send_json({"error": "Invalid static path."}, status=HTTPStatus.FORBIDDEN)
                    return
                parts = rel.split("/")
                if len(parts) > 2 or (len(parts) == 2 and parts[0] != "vendor"):
                    self._send_json({"error": "Invalid static path."}, status=HTTPStatus.FORBIDDEN)
                    return
                static_root = _STATIC_DIR.resolve()
                target = (static_root / rel).resolve()
                if not target.is_file() or not target.is_relative_to(static_root):
                    self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                    return
                if target.suffix == ".js":
                    ctype = "text/javascript; charset=utf-8"
                elif target.suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                else:
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                self._send_bytes(target.read_bytes(), ctype)
                return

            if not path.startswith("/api/"):
                self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                return
            if not self._require_auth(query):
                return
            if path == "/api/events":
                self._handle_sse()
                return
            status_code, payload = dispatch_api_get(server_ref.state, path, query)
            self._send_json(payload, status=status_code)

        def do_POST(self) -> None:
            if not self._check_host_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if not path.startswith("/api/"):
                self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
                return
            if not self._require_auth(query):
                return
            body, err_status = self._read_json_body()
            if err_status is not None or body is None:
                self._send_json(
                    {"error": f"Request body exceeds {_MAX_BODY_BYTES} byte limit."},
                    status=err_status or HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            status_code, payload = dispatch_api_post(server_ref.state, path, body)
            self._send_json(payload, status=status_code)

    return _Handler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses noisy tracebacks on benign client disconnects."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(
            exc, ConnectionAbortedError | ConnectionResetError | BrokenPipeError | TimeoutError
        ):
            return
        super().handle_error(request, client_address)


class ForgeWebServer:
    """Loopback-only local Web IDE server bound strictly to `127.0.0.1`."""

    def __init__(self, *, repo_root: Path, port: int = 0, token: str | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.token = token or generate_session_token()
        self.state = _WorkbenchState(self.repo_root)
        self._stop_event = threading.Event()
        self._serving = False
        handler_cls = _make_handler(self)
        self._httpd: ThreadingHTTPServer = _QuietThreadingHTTPServer(
            ("127.0.0.1", port), handler_cls
        )
        self.port = int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def launch_url(self) -> str:
        return f"{self.base_url}/?token={self.token}"

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self._httpd.serve_forever()
        finally:
            self._serving = False

    def shutdown(self) -> None:
        self._stop_event.set()
        self.state.close()
        if self._serving:
            with contextlib.suppress(Exception):
                self._httpd.shutdown()
        with contextlib.suppress(Exception):
            self._httpd.server_close()


def start_web_server(repo_root: Path, *, port: int = 0, open_browser: bool = True) -> None:
    """Run `forge web` on `127.0.0.1` until Ctrl-C."""
    srv = ForgeWebServer(repo_root=repo_root, port=port)
    print(
        f"Forge Web IDE running locally at:\n  {srv.launch_url}\nPress Ctrl-C to stop.", flush=True
    )
    if open_browser:
        webbrowser.open(srv.launch_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Forge Web IDE...")
    finally:
        srv.shutdown()
