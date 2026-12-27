"""Remote streamable-HTTP JSON-RPC 2.0 MCP client (bearer auth, resources, prompts)."""

from __future__ import annotations

import contextlib
import ipaddress
import json
import socket
import threading
from typing import Any
from urllib.parse import urlparse

import httpx

from forge.errors import ToolError
from forge.safety.redact import redact_obj, redact_text
from forge.tools.web_fetch import _build_pinned_request, _is_disallowed_ip

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_SSE_BYTES = 2_000_000
_MAX_SSE_LINES = 20_000


def _iter_sse_json_payloads(lines: list[str] | Any) -> Any:
    """Yield decoded JSON objects from SSE lines, properly buffering multi-line `data:` blocks."""
    data_buf: list[str] = []
    cur_id: str | None = None

    def _flush() -> tuple[str | None, Any] | None:
        nonlocal data_buf, cur_id
        if not data_buf:
            return None
        raw = "\n".join(data_buf).strip()
        evt_id = cur_id
        data_buf = []
        cur_id = None
        if not raw:
            return None
        try:
            return evt_id, json.loads(raw)
        except json.JSONDecodeError:
            return None

    for line in lines:
        if not line:
            flushed = _flush()
            if flushed is not None:
                yield flushed
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            cur_id = line[3:].strip() or cur_id
            continue
        if line.startswith("data:"):
            data_buf.append(line[5:].lstrip(" "))
            continue
    flushed = _flush()
    if flushed is not None:
        yield flushed


def validate_mcp_url(url: str, *, resolve_dns: bool = False) -> str | None:
    """Validate a remote MCP/OAuth endpoint URL against insecure HTTP and SSRF targets.

    - Remote hosts must use `https://`.
    - `http://` is permitted only for explicit loopback hosts (`localhost`, `127.0.0.1`, `::1`).
    - Private, link-local, metadata, and non-global IPs are rejected for non-loopback targets.
    - When `resolve_dns=True`, returns the first validated public IP for connection pinning.
    """
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"https", "http"}:
        raise ToolError(f"Invalid MCP HTTP URL scheme: {cleaned!r}")
    if parsed.username or parsed.password:
        raise ToolError("MCP HTTP URL must not contain embedded credentials.")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ToolError(f"MCP HTTP URL is missing hostname: {cleaned!r}")
    try:
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ToolError(f"Invalid port in MCP HTTP URL: {cleaned!r}") from exc
    is_loopback = hostname in _LOOPBACK_HOSTS
    if parsed.scheme == "http" and not is_loopback:
        raise ToolError(
            f"MCP HTTP URL must use https:// for non-loopback host {hostname!r} (got http://)."
        )
    if is_loopback:
        return None
    if hostname == "metadata.google.internal" or hostname.endswith(".local"):
        raise ToolError(f"MCP HTTP URL blocks internal/metadata host: {hostname!r}")
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_disallowed_ip(str(ip_obj)):
            raise ToolError(f"MCP HTTP URL blocks non-public IP address: {hostname!r}")
        return str(ip_obj)
    if not resolve_dns:
        return None
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ToolError(f"MCP HTTP DNS resolution failed for {hostname!r}: {exc}") from exc
    if not infos:
        raise ToolError(f"MCP HTTP DNS resolution returned no addresses for {hostname!r}.")
    first_ip = ""
    for info in infos:
        ip_str = str(info[4][0])
        if _is_disallowed_ip(ip_str):
            raise ToolError(f"MCP HTTP URL {hostname!r} resolves to blocked IP address {ip_str!r}.")
        if not first_ip:
            first_ip = ip_str
    return first_ip


class MCPHttpClient:
    """Connects to a remote streamable-HTTP MCP server using JSON-RPC 2.0 POST requests."""

    PROTOCOL_VERSION = "2025-11-25"

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        bearer_token: str | None = None,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.url = url.strip()
        validate_mcp_url(self.url, resolve_dns=False)
        self._headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if headers:
            for hk, hv in headers.items():
                if hk.lower() == "authorization" and bearer_token and bearer_token.strip():
                    continue
                self._headers[hk] = hv
        if bearer_token and bearer_token.strip():
            self._headers["Authorization"] = f"Bearer {bearer_token.strip()}"
        self.timeout_seconds = timeout_seconds
        self._client = client
        self._owned_client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._next_id = 1
        self.capabilities: dict[str, Any] = {}
        self.protocol_version = self.PROTOCOL_VERSION
        self.session_id: str | None = None
        self.last_event_id: str | None = None
        self._initialized = False

    def _get_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._owned_client is None:
                self._owned_client = httpx.Client(
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
                    trust_env=False,
                )
            return self._owned_client

    def _prepare_target(
        self, base_headers: dict[str, str]
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        if self._client is not None:
            return self.url, dict(base_headers), {}
        pinned_ip = validate_mcp_url(self.url, resolve_dns=True)
        if pinned_ip is None:
            return self.url, dict(base_headers), {}
        pinned_url, pin_headers, extensions = _build_pinned_request(self.url, pinned_ip)
        merged = dict(base_headers)
        if "Host" in pin_headers:
            merged["Host"] = pin_headers["Host"]
        return pinned_url, merged, extensions

    def _capture_session(self, resp: httpx.Response) -> None:
        sid = resp.headers.get("mcp-session-id") or resp.headers.get("MCP-Session-Id")
        if sid and sid.strip():
            with self._lock:
                self.session_id = sid.strip()
                self._headers["MCP-Session-Id"] = self.session_id

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        with self._lock:
            base_headers = dict(self._headers)
        target_url, req_headers, extensions = self._prepare_target(base_headers)
        active_client = self._get_client()
        try:
            resp = active_client.post(
                target_url,
                headers=req_headers,
                json=payload,
                extensions=extensions,
                timeout=self.timeout_seconds,
                follow_redirects=False,
            )
            self._capture_session(resp)
            return resp
        except (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
            httpx.TransportError,
        ) as exc:
            raise ToolError(
                f"MCP HTTP request failed for {payload.get('method')}: {redact_text(str(exc))}"
            ) from exc

    def open_event_stream(
        self,
        *,
        last_event_id: str | None = None,
        timeout_seconds: float | None = None,
        max_events: int = 50,
    ) -> list[dict[str, Any]]:
        """Open a resumable GET SSE stream (per MCP streamable HTTP spec) and return parsed events."""
        with self._lock:
            headers = {**self._headers, "Accept": "text/event-stream"}
            resume_id = last_event_id or self.last_event_id
        if resume_id:
            headers["Last-Event-ID"] = resume_id
        target_url, req_headers, extensions = self._prepare_target(headers)
        active_client = self._get_client()
        events: list[dict[str, Any]] = []
        try:
            with active_client.stream(
                "GET",
                target_url,
                headers=req_headers,
                extensions=extensions,
                timeout=timeout_seconds or self.timeout_seconds,
                follow_redirects=False,
            ) as resp:
                self._capture_session(resp)
                if resp.status_code == 405:
                    return []
                if resp.status_code >= 400:
                    resp.read()
                    raise ToolError(
                        f"MCP HTTP GET stream {resp.status_code}: {redact_text(resp.text[:200])}"
                    )

                def _bounded_lines() -> Any:
                    seen_bytes = 0
                    for idx, line in enumerate(resp.iter_lines(), 1):
                        seen_bytes += len(line) + 1
                        if idx > _MAX_SSE_LINES or seen_bytes > _MAX_SSE_BYTES:
                            break
                        yield line

                for evt_id, parsed in _iter_sse_json_payloads(_bounded_lines()):
                    if evt_id:
                        self.last_event_id = evt_id
                    if isinstance(parsed, dict):
                        events.append(redact_obj(parsed))
                        if len(events) >= max_events:
                            break
        except (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
            httpx.TransportError,
        ) as exc:
            raise ToolError(f"MCP HTTP event stream failed: {redact_text(str(exc))}") from exc
        return events

    def terminate_session(self) -> bool:
        """Send HTTP DELETE with `MCP-Session-Id` to close the remote session cleanly."""
        with self._lock:
            if not self.session_id:
                return False
            base_headers = dict(self._headers)
        try:
            target_url, req_headers, extensions = self._prepare_target(base_headers)
            resp = self._get_client().delete(
                target_url,
                headers=req_headers,
                extensions=extensions,
                timeout=self.timeout_seconds,
                follow_redirects=False,
            )
            return resp.status_code in {200, 202, 204, 404, 405}
        except (
            ToolError,
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
            httpx.TransportError,
        ):
            return False

    def reconnect(self) -> dict[str, Any]:
        """Reset transient session state and re-run the MCP `initialize` handshake."""
        with self._lock:
            self.session_id = None
            self._headers.pop("MCP-Session-Id", None)
            self._initialized = False
        return self.initialize()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a JSON-RPC notification (no id, no response expected)."""
        resp = self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})
        if resp.status_code >= 400:
            raise ToolError(
                f"MCP HTTP {resp.status_code} for notification {method}: {redact_text(resp.text[:200])}"
            )
        if resp.content and resp.headers.get("content-type", "").lower().startswith(
            "application/json"
        ):
            try:
                parsed = resp.json()
            except ValueError:
                return
            if isinstance(parsed, dict) and parsed.get("error"):
                raise ToolError(
                    f"MCP HTTP error for notification {method}: {redact_text(str(parsed['error']))}"
                )

    def _parse_response(self, resp: httpx.Response, method: str, req_id: int) -> dict[str, Any]:
        content_type = resp.headers.get("content-type", "").lower()
        payloads: list[Any] = []
        if "text/event-stream" in content_type:
            raw_text = resp.text
            if len(raw_text.encode("utf-8", errors="ignore")) > _MAX_SSE_BYTES:
                raw_text = raw_text[:_MAX_SSE_BYTES]
            for _, parsed in _iter_sse_json_payloads(raw_text.splitlines()[:_MAX_SSE_LINES]):
                payloads.append(parsed)
        else:
            try:
                payloads.append(resp.json())
            except ValueError as exc:
                raise ToolError(f"MCP HTTP returned malformed JSON for {method}: {exc}") from exc

        for parsed in payloads:
            if not isinstance(parsed, dict):
                continue
            pid = parsed.get("id")
            if isinstance(pid, bool) or pid != req_id:
                continue
            if parsed.get("error") is not None:
                raise ToolError(f"MCP HTTP error for {method}: {redact_text(str(parsed['error']))}")
            result = parsed.get("result")
            return redact_obj(result) if isinstance(result, dict) else {"value": redact_obj(result)}
        raise ToolError(f"MCP HTTP response for {method} did not include request id {req_id}.")

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        resp = self._post(payload)
        if resp.status_code >= 400:
            raise ToolError(
                f"MCP HTTP {resp.status_code} for {method}: {redact_text(resp.text[:200])}"
            )
        return self._parse_response(resp, method, req_id)

    def start(self) -> dict[str, Any]:
        """Perform the MCP initialize handshake and send notifications/initialized."""
        return self.initialize()

    def initialize(self) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": self.PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "forge-agent", "version": "0.1.0"},
            },
        )
        caps = result.get("capabilities")
        self.capabilities = caps if isinstance(caps, dict) else {}
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated.strip():
            self.protocol_version = negotiated.strip()
            self._headers["MCP-Protocol-Version"] = self.protocol_version
        self.notify("notifications/initialized", {})
        self._initialized = True
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        resp = self.request("tools/list", {})
        tools = resp.get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def list_resources(self) -> list[dict[str, Any]]:
        resp = self.request("resources/list", {})
        items = resp.get("resources")
        return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []

    def read_resource(self, uri: str) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[dict[str, Any]]:
        resp = self.request("prompts/list", {})
        items = resp.get("prompts")
        return [p for p in items if isinstance(p, dict)] if isinstance(items, list) else []

    def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("prompts/get", {"name": name, "arguments": arguments or {}})

    def close(self) -> None:
        with contextlib.suppress(Exception):
            if self.session_id:
                self.terminate_session()
        with self._lock:
            owned = self._owned_client
            self._owned_client = None
        if owned is not None:
            with contextlib.suppress(Exception):
                owned.close()
