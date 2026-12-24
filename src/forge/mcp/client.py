"""Minimal MCP (Model Context Protocol) JSON-RPC 2.0 client over stdio."""

from __future__ import annotations

import contextlib
import json
import subprocess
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
        self.timeout_seconds = timeout_seconds
        self.env_allowlist = list(env_allowlist) if env_allowlist else None
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1

    def start(self) -> dict[str, Any]:
        """Launch the MCP server subprocess and perform the JSON-RPC `initialize` handshake."""
        if not self.command:
            raise ToolError("MCP server command must not be empty.")
        env = build_sanitized_env(allow_keys=self.env_allowlist)
        self._proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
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

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ToolError("MCP server is not started.")
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params})
        self._proc.stdin.write(payload + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 request and return the redacted `result` dictionary."""
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise ToolError("MCP server is not started.")
        req_id = self._next_id
        self._next_id += 1
        message = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

        while True:
            raw_line = self._proc.stdout.readline()
            if not raw_line:
                raise ToolError(f"MCP server closed stdout while awaiting response to {method}.")
            try:
                parsed = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict) or parsed.get("id") != req_id:
                continue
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
        if self._proc is None:
            return
        with contextlib.suppress(OSError):
            if self._proc.stdin:
                self._proc.stdin.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._proc.terminate()
            self._proc.wait(timeout=3.0)
        with contextlib.suppress(OSError):
            self._proc.kill()
        self._proc = None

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
