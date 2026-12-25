"""Minimal MCP (Model Context Protocol) JSON-RPC 2.0 client over stdio."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from collections.abc import Sequence
from types import TracebackType
from typing import Any

from forge.errors import ToolError
from forge.safety.redact import redact_obj, redact_text
from forge.tools.shell import build_sanitized_env


class MCPStdioClient:
    """Connects to a local MCP server process over stdio with bounded, redacted calls."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | None = None,
        timeout_seconds: float = 15.0,
        env_allowlist: Sequence[str] | None = None,
    ) -> None:
        self.command = list(command)
        self.cwd = cwd
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.env_allowlist = list(env_allowlist) if env_allowlist else None
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._responses: dict[int, dict[str, Any]] = {}
        self._closed = False
        self._reader_thread: threading.Thread | None = None

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        while True:
            try:
                raw_line = proc.stdout.readline()
            except Exception:
                raw_line = ""
            if not raw_line:
                with self._cond:
                    self._closed = True
                    self._cond.notify_all()
                return
            try:
                parsed = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict) or "id" not in parsed:
                continue
            raw_id = parsed.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                with self._cond:
                    if raw_id in getattr(self, "_timed_out_ids", set()):
                        self._timed_out_ids.discard(raw_id)
                        continue
                    self._responses[raw_id] = parsed
                    self._cond.notify_all()

    def start(self) -> dict[str, Any]:
        """Launch the MCP server subprocess and perform the JSON-RPC `initialize` handshake."""
        if not self.command:
            raise ToolError("MCP server command must not be empty.")
        if self._proc is not None:
            self.close()
        env = build_sanitized_env(allow_keys=self.env_allowlist, cwd=self.cwd)
        self._closed = False
        self._responses.clear()
        self._timed_out_ids: set[int] = set()
        self._proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        try:
            result = self.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "forge-agent", "version": "0.1.0"},
                },
            )
            self._notify("notifications/initialized", {})
            return result
        except Exception:
            self.close()
            raise

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        with self._cond:
            proc = self._proc
            closed = self._closed
        if closed or proc is None or proc.stdin is None:
            raise ToolError("MCP server is not started.")
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params})
        try:
            with self._write_lock:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ToolError(f"MCP notify failed for {method}: {exc}") from exc

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 request and return the redacted `result` dictionary."""
        with self._cond:
            proc = self._proc
            closed = self._closed
            if closed or proc is None or proc.stdin is None or proc.stdout is None:
                raise ToolError("MCP server is not started.")
            req_id = self._next_id
            self._next_id += 1
        message = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ToolError(f"MCP request write failed for {method}: {exc}") from exc

        deadline = time.monotonic() + self.timeout_seconds
        with self._cond:
            while req_id not in self._responses:
                if self._closed:
                    raise ToolError(
                        f"MCP server closed stdout while awaiting response to {method}."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not hasattr(self, "_timed_out_ids"):
                        self._timed_out_ids = set()
                    if len(self._timed_out_ids) < 256:
                        self._timed_out_ids.add(req_id)
                    raise ToolError(
                        f"MCP request timed out after {self.timeout_seconds:.1f}s waiting for {method}."
                    )
                self._cond.wait(timeout=remaining)
            parsed = self._responses.pop(req_id)

        if "error" in parsed and parsed["error"] is not None:
            raise ToolError(f"MCP error for {method}: {redact_text(str(parsed['error']))}")
        result = parsed.get("result")
        return redact_obj(result) if isinstance(result, dict) else {"value": redact_obj(result)}

    def list_tools(self) -> list[dict[str, Any]]:
        """Query tools exposed by the connected MCP server."""
        resp = self.request("tools/list", {})
        tools = resp.get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke an MCP tool by name with redacted arguments/results."""
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def list_resources(self) -> list[dict[str, Any]]:
        """List resources exposed by the MCP server."""
        resp = self.request("resources/list", {})
        items = resp.get("resources")
        return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []

    def read_resource(self, uri: str) -> dict[str, Any]:
        """Read one resource URI from the MCP server (redacted)."""
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[dict[str, Any]]:
        """List prompt templates exposed by the MCP server."""
        resp = self.request("prompts/list", {})
        items = resp.get("prompts")
        return [p for p in items if isinstance(p, dict)] if isinstance(items, list) else []

    def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Fetch a rendered prompt template from the MCP server (redacted)."""
        return self.request("prompts/get", {"name": name, "arguments": arguments or {}})

    def reconnect(self) -> dict[str, Any]:
        """Cleanly close and restart the MCP stdio subprocess."""
        self.close()
        return self.start()

    def close(self) -> None:
        with self._cond:
            proc = self._proc
            if proc is None:
                self._closed = True
                return
            self._proc = None
            self._closed = True
            self._cond.notify_all()
        with contextlib.suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.terminate()
            proc.wait(timeout=3.0)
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

    def __enter__(self) -> MCPStdioClient:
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
