"""Optional web_fetch tool with SSRF protection (disabled unless WEB_FETCH_ENABLED=true)."""

from __future__ import annotations

import html
import ipaddress
import re
import socket
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

from forge.errors import PolicyError
from forge.tools.base import Tool, ToolContext, truncate_text
from forge.types import ToolMeta, ToolResult

MAX_BODY_BYTES = 512_000
MAX_REDIRECTS = 5
MAX_FETCH_SECONDS = 20.0
ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Allow only public http/https URLs on ports 80/443; block local/private/metadata IPs.

    Returns the first validated IP address string for audit/pinning context.
    """
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise PolicyError(f"web_fetch only allows http/https URLs (got {parsed.scheme!r}).")
    if parsed.username or parsed.password:
        raise PolicyError("web_fetch blocks URLs containing embedded credentials.")
    hostname = parsed.hostname
    if not hostname:
        raise PolicyError("web_fetch URL is missing hostname.")
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default_port
    if port not in ALLOWED_PORTS:
        raise PolicyError(f"web_fetch only allows ports {sorted(ALLOWED_PORTS)} (got {port}).")
    lowered = hostname.lower().rstrip(".")
    if lowered in {"localhost", "metadata.google.internal"} or lowered.endswith(".local"):
        raise PolicyError(f"web_fetch blocks local/internal host: {hostname}")

    # Direct IP literal check
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if _is_disallowed_ip(str(ip_obj)):
            raise PolicyError(f"web_fetch blocks non-public IP: {hostname}")
        return str(ip_obj)
    except ValueError:
        pass

    # DNS resolution check (all returned addresses must be public)
    try:
        infos = socket.getaddrinfo(hostname, port)
    except socket.gaierror as exc:
        raise PolicyError(f"Could not resolve hostname {hostname}: {exc}") from exc

    if not infos:
        raise PolicyError(f"Could not resolve any IP for hostname {hostname}")

    first_addr = ""
    for info in infos:
        addr = str(info[4][0])
        if _is_disallowed_ip(addr):
            raise PolicyError(f"web_fetch blocks host resolving to non-public IP: {addr}")
        if not first_addr:
            first_addr = addr
    return first_addr


def _build_pinned_request(url: str, pinned_ip: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Rewrite URL to connect directly to pinned_ip while preserving Host and TLS SNI.

    Prevents DNS-rebinding TOCTOU between validate_public_url() and the actual TCP connect.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default_port
    host_header = hostname if port == default_port else f"{hostname}:{port}"

    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = ip_host if port == default_port else f"{ip_host}:{port}"
    pinned_url = urlunparse(
        (parsed.scheme, pinned_netloc, parsed.path, parsed.params, parsed.query, "")
    )
    headers = {"User-Agent": "forge-agent/0.1", "Host": host_header}
    extensions: dict[str, Any] = {}
    if parsed.scheme == "https" and hostname and hostname != pinned_ip:
        extensions["sni_hostname"] = hostname
    return pinned_url, headers, extensions


def fetch_public_url(
    url: str,
    *,
    client: httpx.Client | None = None,
    max_body_bytes: int = MAX_BODY_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    timeout_seconds: float = MAX_FETCH_SECONDS,
) -> tuple[str, int, str, bytes]:
    """Fetch a URL with IP-pinned connections and per-hop SSRF redirect validation."""
    deadline = time.monotonic() + timeout_seconds
    current_url = url
    own_client = client is None
    active_client = (
        httpx.Client(timeout=min(15.0, timeout_seconds), follow_redirects=False, trust_env=False)
        if own_client
        else client
    )
    assert active_client is not None
    try:
        for _ in range(max_redirects + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PolicyError(f"web_fetch exceeded total timeout of {timeout_seconds:.1f}s")
            pinned_ip = validate_public_url(current_url)
            pinned_url, headers, extensions = _build_pinned_request(current_url, pinned_ip)
            with active_client.stream(
                "GET",
                pinned_url,
                headers=headers,
                extensions=extensions,
                timeout=min(15.0, remaining),
            ) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location", "").strip()
                    if not location:
                        raise PolicyError("Redirect response missing Location header.")
                    next_url = urljoin(current_url, location)
                    current_url = next_url
                    continue
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    if time.monotonic() > deadline:
                        raise PolicyError(
                            f"web_fetch exceeded total timeout of {timeout_seconds:.1f}s"
                        )
                    total += len(chunk)
                    if total > max_body_bytes:
                        chunks.append(chunk[: max_body_bytes - (total - len(chunk))])
                        break
                    chunks.append(chunk)
                return (
                    current_url,
                    resp.status_code,
                    resp.headers.get("content-type", ""),
                    b"".join(chunks),
                )
        raise PolicyError(f"web_fetch exceeded max redirects ({max_redirects}).")
    finally:
        if own_client:
            active_client.close()


class _TextExtractor(HTMLParser):
    """Single-pass O(N) HTML-to-text parser ignoring script/style content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag.lower() in {"script", "style"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def text(self) -> str:
        return re.sub(r"\s+", " ", html.unescape(" ".join(self._parts))).strip()


def _html_to_text(raw: str) -> str:
    parser = _TextExtractor()
    parser.feed(raw)
    parser.close()
    return parser.text()


class WebFetchTool(Tool):
    name = "web_fetch"
    description = "Fetch text from a public HTTP/HTTPS URL (requires WEB_FETCH_ENABLED=true)."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": 100, "default": 20000},
            },
            "required": ["url"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.config.web_fetch_enabled:
            return ToolResult(
                ok=False, error="web_fetch is disabled (set WEB_FETCH_ENABLED=true to enable)."
            )
        url = str(args.get("url", "")).strip()
        if not url:
            return ToolResult(ok=False, error="url is required")
        max_chars = max(
            1, min(int(args.get("max_chars") or ctx.max_output_chars), ctx.max_output_chars)
        )

        final_url, status_code, content_type, body = fetch_public_url(url)
        raw_text = body.decode("utf-8", errors="replace")
        if "html" in content_type.lower():
            raw_text = _html_to_text(raw_text)
        text_out, truncated = truncate_text(raw_text, max_chars)

        return ToolResult(
            ok=True,
            data={
                "url": final_url,
                "status_code": status_code,
                "content_type": content_type,
                "text": text_out,
            },
            meta=ToolMeta(truncated=truncated),
        )
