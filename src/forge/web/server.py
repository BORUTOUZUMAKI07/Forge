"""Pure-Python loopback-only HTTP + SSE server for the Forge Local Web IDE Workbench.

Modularized into:
- `forge.web.fs_utils`: pruned tree walk, EOL/BOM-safe writes, safe env status/updates
- `forge.web.events`: SSE EventHub & InteractiveApprovalBridge
- `forge.web.state`: WorkbenchState controller (AgentRunner, diff cache, LSP, embeddings, shell)
- `forge.web.git_ops`: safe git/GitHub & hunk helpers
- `forge.web.security`: token, Host, and Origin CSRF guards
"""

from __future__ import annotations

import contextlib
import json
import mimetypes
import queue
import shutil
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from forge.agent.walkthrough import load_walkthrough
from forge.config import load_config, resolve_forge_dir
from forge.errors import ConfigError, ForgeError
from forge.safety.path_policy import (
    is_protected_write_path,
    is_sensitive_read_path,
    validate_session_id,
)
from forge.safety.redact import redact_text
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter
from forge.tools.search import _search_python, _search_with_rg
from forge.web.events import EventHub as _EventHub
from forge.web.events import InteractiveApprovalBridge as _InteractiveApprovalBridge
from forge.web.fs_utils import _IGNORED_TREE_DIRS
from forge.web.fs_utils import list_repo_tree as _list_repo_tree
from forge.web.fs_utils import read_safe_env_status as _read_safe_env_status
from forge.web.fs_utils import strip_ansi as _strip_ansi
from forge.web.fs_utils import update_local_env as _update_local_env
from forge.web.fs_utils import write_preserving_eol_and_bom as _write_preserving_eol_and_bom
from forge.web.git_ops import (
    gh_create_pr,
    git_checkout_branch,
    git_commit,
    git_push,
    git_stage,
    git_status_summary,
)
from forge.web.ide_ops import check_providers_status
from forge.web.security import (
    COOKIE_NAME,
    extract_token,
    generate_session_token,
    is_valid_host,
    is_valid_origin,
    verify_token,
)
from forge.web.state import WorkbenchState as _WorkbenchState
from forge.web.updater import check_for_updates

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

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return {}
            if length <= 0 or length > _MAX_BODY_BYTES:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}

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
            self._dispatch_api_get(path, query)

        def _dispatch_api_get(self, path: str, query: dict[str, list[str]]) -> None:
            ws = server_ref.state
            repo = ws.repo_root

            if path == "/api/events":
                self._handle_sse()
                return
            if path == "/api/status":
                self._send_json(
                    {
                        "running": ws.is_running(),
                        "parallel_running": ws.is_parallel_running(),
                        "parallel_results": list(ws._parallel_results),
                        "chat_turns": len(ws._chat_turns),
                        "last_session_id": ws._last_session_id,
                        "settings": _read_safe_env_status(repo),
                        "pending_plan": ws._pending_plan,
                        "pending_approval": ws.approvals.current(),
                        "last_verdict": ws._last_verdict,
                        "recent_events": ws.hub.recent(60),
                    }
                )
                return
            if path == "/api/files":
                self._send_json({"files": _list_repo_tree(repo)})
                return
            if path in {"/api/file", "/api/diagnostics"}:
                rel = (query.get("path", [""])[0] or "").strip()
                if not rel:
                    self._send_json({"error": "path is required"}, status=HTTPStatus.BAD_REQUEST)
                    return
                try:
                    resolved = ws.jail.resolve(rel, must_exist=True)
                    norm_rel = ws.jail.relative(resolved)
                except ForgeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                    return
                if is_sensitive_read_path(norm_rel):
                    self._send_json(
                        {"error": "Sensitive file access blocked."}, status=HTTPStatus.FORBIDDEN
                    )
                    return
                if path == "/api/diagnostics":
                    self._send_json(ws.get_diagnostics(norm_rel))
                    return
                if not resolved.is_file():
                    self._send_json({"error": "Not a file."}, status=HTTPStatus.NOT_FOUND)
                    return
                text = resolved.read_text(encoding="utf-8", errors="replace")
                self._send_json(
                    {"path": norm_rel, "content": text[:200_000], "truncated": len(text) > 200_000}
                )
                return
            if path == "/api/search":
                pattern = (query.get("q", [""])[0] or "").strip()
                if not pattern:
                    self._send_json({"matches": [], "truncated": False})
                    return
                rg_bin = shutil.which("rg")
                try:
                    if rg_bin:
                        matches, trunc = _search_with_rg(
                            rg_bin=rg_bin,
                            pattern=pattern,
                            search_root=repo,
                            repo_root=repo,
                            glob=None,
                            max_results=80,
                            case_sensitive=False,
                            timeout=10.0,
                        )
                    else:
                        matches, trunc = _search_python(
                            pattern=pattern,
                            search_root=repo,
                            repo_root=repo,
                            glob=None,
                            max_results=80,
                            case_sensitive=False,
                        )
                    self._send_json({"matches": matches, "truncated": trunc})
                except Exception as exc:
                    self._send_json({"error": redact_text(str(exc)), "matches": []})
                return
            if path == "/api/semantic":
                q_text = (query.get("q", [""])[0] or "").strip()
                self._send_json({"results": ws.semantic_search(q_text) if q_text else []})
                return
            if path == "/api/parallel/status":
                self._send_json(
                    {"running": ws.is_parallel_running(), "results": list(ws._parallel_results)}
                )
                return
            if path == "/api/sessions":
                cfg = load_config(repo_root=repo)
                db_path = resolve_forge_dir(repo, cfg) / "state.db"
                if not db_path.is_file():
                    self._send_json({"sessions": []})
                    return
                with ForgeStore(db_path) as store:
                    items = [r.model_dump() for r in store.list_sessions(limit=50)]
                self._send_json({"sessions": items})
                return
            if path in {"/api/walkthrough", "/api/logs"}:
                sid = (query.get("session_id", [""])[0] or "").strip()
                try:
                    validate_session_id(sid)
                except ConfigError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                fdir = resolve_forge_dir(repo, load_config(repo_root=repo))
                if path == "/api/walkthrough":
                    md = load_walkthrough(fdir, sid)
                    self._send_json(
                        {"session_id": sid, "markdown": redact_text(md) if md is not None else None}
                    )
                else:
                    events = TraceWriter.read_events(fdir / "traces" / f"{sid}.jsonl", tail=100)
                    self._send_json({"session_id": sid, "events": events})
                return
            if path == "/api/git/status":
                self._send_json(git_status_summary(repo))
                return
            if path == "/api/git/diff":
                staged = query.get("staged", ["0"])[0] in {"1", "true", "yes"}
                hunks, raw = ws.refresh_hunks(staged=staged)
                self._send_json({"staged": staged, "hunks": hunks, "raw": raw})
                return
            if path == "/api/rules":
                rules_file = repo / "AGENTS.md"
                mem_file = resolve_forge_dir(repo, load_config(repo_root=repo)) / "memory.md"
                self._send_json(
                    {
                        "agents_md": rules_file.read_text(encoding="utf-8", errors="replace")
                        if rules_file.is_file()
                        else "",
                        "memory_md": mem_file.read_text(encoding="utf-8", errors="replace")
                        if mem_file.is_file()
                        else "",
                    }
                )
                return
            if path == "/api/update-check":
                self._send_json(check_for_updates())
                return
            if path == "/api/settings":
                self._send_json(_read_safe_env_status(repo))
                return
            if path == "/api/providers/status":
                self._send_json(check_providers_status(repo))
                return
            if path == "/api/ide/definition":
                sym = (query.get("name", [""])[0] or "").strip()
                cur_path = (query.get("path", [""])[0] or "").strip()
                self._send_json(ws.ide_definition(sym, current_path=cur_path))
                return
            if path == "/api/ide/references":
                sym = (query.get("name", [""])[0] or "").strip()
                self._send_json(ws.ide_references(sym))
                return
            if path == "/api/pty/status":
                self._send_json(ws.pty_status())
                return
            if path == "/api/pty/read":
                raw_flag = query.get("raw", ["0"])[0] in {"1", "true", "yes"}
                self._send_json(ws.pty_read(raw=raw_flag))
                return
            self._send_json({"error": "Unknown API endpoint."}, status=HTTPStatus.NOT_FOUND)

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
            self._dispatch_api_post(path, self._read_json_body())

        def _dispatch_api_post(self, path: str, body: dict[str, Any]) -> None:
            ws = server_ref.state
            repo = ws.repo_root

            if path == "/api/file/save":
                rel = str(body.get("path") or "").strip()
                content = body.get("content")
                if not rel or not isinstance(content, str):
                    self._send_json(
                        {"ok": False, "error": "path and string content are required."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                try:
                    resolved = ws.jail.resolve(rel, must_exist=False)
                    norm_rel = ws.jail.relative(resolved)
                except ForgeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                    return
                if is_sensitive_read_path(norm_rel):
                    self._send_json(
                        {"ok": False, "error": "Sensitive file write blocked."},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return
                blocked, reason = is_protected_write_path(norm_rel)
                if blocked:
                    self._send_json({"ok": False, "error": reason}, status=HTTPStatus.FORBIDDEN)
                    return
                _write_preserving_eol_and_bom(resolved, content)
                ws.invalidate_index()
                self._send_json(
                    {"ok": True, "path": norm_rel, "bytes": len(content.encode("utf-8"))}
                )
                return
            if path == "/api/run":
                task = str(body.get("task") or "").strip()
                if not task:
                    self._send_json(
                        {"ok": False, "error": "Task is required."}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                ok, msg = ws.start_run(
                    task=task,
                    mode=str(body.get("mode") or "edit"),
                    sandbox=str(body.get("sandbox") or "host"),
                    verify_command=str(body.get("verify_command") or ""),
                    approve_plan=bool(body.get("approve_plan", True)),
                    plan_only=bool(body.get("plan_only", False)),
                    context_refs=list(body.get("context_refs") or []),
                    continue_chat=bool(body.get("continue_chat", True)),
                )
                self._send_json(
                    {"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT
                )
                return
            if path == "/api/chat/new":
                ws.reset_chat()
                self._send_json({"ok": True})
                return
            if path == "/api/steer":
                instruction = str(body.get("instruction") or "").strip()
                self._send_json({"ok": ws.steer(instruction) if instruction else False})
                return
            if path == "/api/cancel":
                self._send_json({"ok": ws.cancel()})
                return
            if path == "/api/plan/decision":
                raw_steps = body.get("steps")
                steps = [str(s) for s in raw_steps] if isinstance(raw_steps, list) else None
                self._send_json({"ok": ws.resolve_plan(bool(body.get("approved", False)), steps)})
                return
            if path == "/api/approval/decision":
                self._send_json(
                    {
                        "ok": ws.approvals.resolve(
                            str(body.get("id") or ""), str(body.get("decision") or "deny")
                        )
                    }
                )
                return
            if path == "/api/parallel":
                raw_tasks = body.get("tasks") or []
                if not isinstance(raw_tasks, list) or not raw_tasks:
                    self._send_json(
                        {"ok": False, "error": "tasks list required"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                ok, msg = ws.start_parallel(raw_tasks)
                self._send_json(
                    {"ok": ok, "message": msg},
                    status=HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT,
                )
                return
            if path == "/api/git/checkout":
                self._send_json(
                    git_checkout_branch(
                        repo, str(body.get("branch") or ""), create=bool(body.get("create", False))
                    )
                )
                return
            if path == "/api/git/stage":
                self._send_json(
                    git_stage(
                        repo, str(body.get("path") or ""), unstage=bool(body.get("unstage", False))
                    )
                )
                return
            if path == "/api/git/hunk":
                self._send_json(
                    ws.apply_hunk(
                        hunk_id=str(body.get("id") or ""),
                        patch=str(body.get("patch") or ""),
                        reverse=bool(body.get("reverse", False)),
                    )
                )
                return
            if path == "/api/git/commit":
                self._send_json(git_commit(repo, str(body.get("message") or "")))
                return
            if path == "/api/git/push":
                self._send_json(git_push(repo, approved=bool(body.get("approved", False))))
                return
            if path == "/api/git/pr":
                self._send_json(
                    gh_create_pr(
                        repo,
                        title=str(body.get("title") or ""),
                        body=str(body.get("body") or ""),
                        approved=bool(body.get("approved", False)),
                    )
                )
                return
            if path == "/api/rules":
                target = str(body.get("target") or "memory_md")
                content = str(body.get("content") or "")
                if target == "agents_md":
                    blocked, reason = is_protected_write_path("AGENTS.md")
                    if blocked:
                        self._send_json({"ok": False, "error": reason}, status=HTTPStatus.FORBIDDEN)
                        return
                    atomic_write_text(repo / "AGENTS.md", redact_text(content))
                else:
                    fdir = resolve_forge_dir(repo, load_config(repo_root=repo))
                    atomic_write_text(fdir / "memory.md", redact_text(content))
                self._send_json({"ok": True})
                return
            if path == "/api/settings":
                res = _update_local_env(repo, body.get("values") or {})
                self._send_json(
                    res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                )
                return
            if path == "/api/ide/rename":
                res = ws.ide_rename(
                    str(body.get("old_name") or ""),
                    str(body.get("new_name") or ""),
                    dry_run=bool(body.get("dry_run", True)),
                    approved=bool(body.get("approved", False)),
                )
                self._send_json(
                    res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                )
                return
            if path == "/api/ide/complete":
                rel = str(body.get("path") or "").strip()
                res = ws.ide_complete(
                    rel_path=rel,
                    prefix=str(body.get("prefix") or ""),
                    suffix=str(body.get("suffix") or ""),
                )
                self._send_json(res)
                return
            if path == "/api/terminal":
                cmd = str(body.get("command") or "").strip()
                if not cmd:
                    self._send_json(
                        {"ok": False, "error": "command is required"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                status_code, payload = ws.run_terminal_command(
                    cmd, approved=bool(body.get("approved", False))
                )
                self._send_json(payload, status=status_code)
                return
            if path == "/api/pty/start":
                try:
                    cols = int(body.get("cols") or 120)
                    rows = int(body.get("rows") or 30)
                except (TypeError, ValueError):
                    cols, rows = 120, 30
                status_code, payload = ws.pty_start(cols=cols, rows=rows)
                self._send_json(payload, status=status_code)
                return
            if path == "/api/pty/write":
                data = body.get("data")
                if not isinstance(data, str):
                    self._send_json(
                        {"ok": False, "error": "string data is required"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                status_code, payload = ws.pty_write(data)
                self._send_json(payload, status=status_code)
                return
            if path == "/api/pty/resize":
                try:
                    cols = int(body.get("cols") or 120)
                    rows = int(body.get("rows") or 30)
                except (TypeError, ValueError):
                    cols, rows = 120, 30
                self._send_json(ws.pty_resize(cols, rows))
                return
            if path == "/api/pty/stop":
                self._send_json(ws.pty_stop())
                return
            self._send_json({"error": "Unknown API endpoint."}, status=HTTPStatus.NOT_FOUND)

    return _Handler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses noisy tracebacks on benign client disconnects."""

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
