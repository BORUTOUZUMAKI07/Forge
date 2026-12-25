"""RFC 7636 OAuth 2.0 PKCE helpers for remote MCP server authentication.

Generates cryptographically random code verifiers, S256 challenges, authorization URLs,
and performs authorization-code token exchanges without hardcoding credentials.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from forge.errors import ConfigError, ToolError
from forge.mcp.http_client import validate_mcp_url
from forge.safety.redact import redact_text
from forge.store.lock import atomic_write_text


def _validate_oauth_url(url: str, *, resolve_dns: bool) -> None:
    try:
        validate_mcp_url(url, resolve_dns=resolve_dns)
    except ToolError as exc:
        raise ConfigError(str(exc)) from exc


@dataclass(frozen=True)
class PKCEPair:
    verifier: str
    challenge: str
    method: str = "S256"


def generate_pkce_pair(length: int = 64) -> PKCEPair:
    """Generate a URL-safe RFC 7636 code verifier and its SHA-256 S256 challenge."""
    bounded = max(43, min(length, 128))
    verifier = secrets.token_urlsafe(bounded)[:bounded]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return PKCEPair(verifier=verifier, challenge=challenge)


def build_authorization_url(
    *,
    authorize_endpoint: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    pkce: PKCEPair,
    state: str | None = None,
) -> tuple[str, str]:
    """Return `(authorization_url, state)` ready to open in the user's browser."""
    _validate_oauth_url(authorize_endpoint, resolve_dns=False)
    csrf_state = state or secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "code_challenge": pkce.challenge,
        "code_challenge_method": pkce.method,
        "state": csrf_state,
    }
    sep = "&" if "?" in authorize_endpoint else "?"
    return f"{authorize_endpoint}{sep}{urlencode(params)}", csrf_state


def exchange_authorization_code(
    *,
    token_endpoint: str,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    timeout_seconds: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code + PKCE verifier for token JSON."""
    _validate_oauth_url(token_endpoint, resolve_dns=(client is None))
    payload = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    active = client if client is not None else httpx.Client(timeout=timeout_seconds)
    own = client is None
    try:
        resp = active.post(token_endpoint, data=payload, timeout=timeout_seconds)
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
        raise ConfigError(f"OAuth token exchange failed: {redact_text(str(exc))}") from exc
    finally:
        if own:
            active.close()

    if resp.status_code >= 400:
        raise ConfigError(
            f"OAuth token endpoint returned HTTP {resp.status_code}: {redact_text(resp.text[:200])}"
        )
    data = resp.json()
    if not isinstance(data, dict) or "access_token" not in data:
        raise ConfigError("OAuth token response missing access_token.")
    return data


def extract_code_and_state(raw_input: str) -> tuple[str, str | None]:
    """Parse either a bare authorization code or a full redirect callback URL."""
    cleaned = raw_input.strip()
    if not cleaned:
        raise ConfigError("Authorization code or callback URL must not be empty.")
    if cleaned.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(cleaned).query)
        code_vals = qs.get("code")
        code = code_vals[0].strip() if code_vals else ""
        state_vals = qs.get("state")
        state: str | None = state_vals[0] if state_vals else None
        if not code:
            raise ConfigError("Callback URL is missing the 'code' query parameter.")
        return code, state
    return cleaned, None


def load_mcp_token_entry(token_path: Path, server_name: str) -> dict[str, Any] | None:
    """Return the full stored token metadata entry for `server_name`, or None."""
    if not token_path.is_file():
        return None
    try:
        store = json.loads(token_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(store, dict):
        return None
    entry = store.get(server_name)
    return entry if isinstance(entry, dict) else None


def refresh_access_token(
    *,
    token_endpoint: str,
    client_id: str,
    refresh_token: str,
    scope: str | None = None,
    timeout_seconds: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth 2.0 refresh token for a fresh access token."""
    if not refresh_token.strip():
        raise ConfigError("Refresh token must not be empty.")
    _validate_oauth_url(token_endpoint, resolve_dns=(client is None))
    payload: dict[str, str] = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token.strip(),
    }
    if scope:
        payload["scope"] = scope
    active = client if client is not None else httpx.Client(timeout=timeout_seconds)
    own = client is None
    try:
        resp = active.post(token_endpoint, data=payload, timeout=timeout_seconds)
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
        raise ConfigError(f"OAuth token refresh failed: {redact_text(str(exc))}") from exc
    finally:
        if own:
            active.close()

    if resp.status_code >= 400:
        raise ConfigError(
            f"OAuth refresh endpoint returned HTTP {resp.status_code}: {redact_text(resp.text[:200])}"
        )
    data = resp.json()
    if not isinstance(data, dict) or "access_token" not in data:
        raise ConfigError("OAuth refresh response missing access_token.")
    # Preserve original refresh_token if the provider did not rotate it.
    if not data.get("refresh_token"):
        data["refresh_token"] = refresh_token.strip()
    return data


def save_mcp_token(token_path: Path, server_name: str, token_data: dict[str, Any]) -> None:
    """Persist an MCP OAuth token bundle locally inside `.forge/mcp_tokens.json`."""
    store: dict[str, Any] = {}
    if token_path.is_file():
        try:
            loaded = json.loads(token_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                store = loaded
        except (OSError, json.JSONDecodeError):
            store = {}
    store[server_name] = {
        "access_token": str(token_data.get("access_token", "")),
        "token_type": str(token_data.get("token_type", "Bearer")),
        "scope": str(token_data.get("scope", "")),
        "expires_in": token_data.get("expires_in"),
        "refresh_token": token_data.get("refresh_token"),
    }
    atomic_write_text(token_path, json.dumps(store, indent=2))
