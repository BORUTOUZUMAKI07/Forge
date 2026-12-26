"""Strict loopback-only security guards for `forge web` (token auth, Host & Origin CSRF)."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Mapping
from http.cookies import SimpleCookie
from urllib.parse import urlparse

COOKIE_NAME = "forge_web_token"


def generate_session_token() -> str:
    """Generate a high-entropy per-launch authentication token."""
    return secrets.token_urlsafe(32)


def is_valid_host(host_header: str, port: int) -> bool:
    """Allow only loopback Host headers matching this server's bound port."""
    cleaned = host_header.strip().lower()
    allowed = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
    }
    return cleaned in allowed


def is_valid_origin(origin_header: str | None, port: int) -> bool:
    """Reject cross-origin browser requests (CSRF / DNS-rebinding defense).

    Absent `Origin` headers are permitted for same-origin GETs and direct CLI probes
    that already present the random per-launch token.
    """
    if not origin_header:
        return True
    parsed = urlparse(origin_header.strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} and parsed.port == port


def extract_token(headers: Mapping[str, str], query_token: str | None = None) -> str:
    """Extract session token from `X-Forge-Token`, `Authorization: Bearer`, query, or cookie.

    An explicit `?token=` query parameter takes precedence over cookies so opening a
    fresh `forge web` launch URL cleanly replaces any stale loopback cookie from a prior run.
    """
    direct = headers.get("X-Forge-Token") or headers.get("x-forge-token")
    if direct:
        return direct.strip()
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if query_token and query_token.strip():
        return query_token.strip()
    raw_cookie = headers.get("Cookie") or headers.get("cookie") or ""
    if raw_cookie:
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            pass
        else:
            morsel = cookie.get(COOKIE_NAME)
            if morsel is not None and morsel.value:
                return morsel.value.strip()
    return ""


def verify_token(provided: str, expected: str) -> bool:
    """Constant-time token comparison."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
