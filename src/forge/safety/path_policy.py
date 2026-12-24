"""Path access policy and session ID validation for Forge safety boundaries."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path, PurePosixPath

from forge.errors import ConfigError, PolicyError

# Session IDs must be safe single-segment identifiers (no path separators or traversal).
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

_DENY_READ_BASENAMES: tuple[str, ...] = (
    ".env",
    ".env.*",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
    "id_dsa",
    "id_dsa.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "credentials.json",
    "service-account*.json",
    ".netrc",
    ".pypirc",
    ".npmrc",
    "secrets.yaml",
    "secrets.yml",
    "secrets.json",
    "secrets.toml",
)

_ALLOW_READ_EXACT_BASENAMES: frozenset[str] = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
    }
)

_DENY_READ_DIR_PARTS: frozenset[str] = frozenset({".ssh", ".aws", ".gnupg"})

_DENY_WRITE_DIR_PARTS: frozenset[str] = frozenset({".git", ".forge"})

_DENY_WRITE_BASENAMES: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
)

LOCKFILE_BASENAMES: frozenset[str] = frozenset(
    {
        "uv.lock",
        "poetry.lock",
        "pipfile.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "cargo.lock",
        "go.sum",
        "gemfile.lock",
        "composer.lock",
    }
)


def validate_session_id(session_id: str) -> str:
    """Validate that a session ID is safe for SQLite keys and trace filenames."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise ConfigError(
            f"Invalid session ID: {session_id!r}",
            hint="Session IDs must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$",
        )
    return session_id


def _normalize_rel(rel_path: str | Path) -> str:
    raw = str(rel_path).replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    return raw.strip("/")


def is_sensitive_read_path(rel_path: str | Path) -> bool:
    """Return True if reading this repo-relative path could expose secrets/credentials."""
    norm = _normalize_rel(rel_path)
    if not norm:
        return False
    posix = PurePosixPath(norm)
    parts_low = [p.lower() for p in posix.parts]
    name_low = posix.name.lower()

    if name_low in _ALLOW_READ_EXACT_BASENAMES:
        return False

    if any(part in _DENY_READ_DIR_PARTS for part in parts_low):
        return True

    return any(fnmatch.fnmatch(name_low, pattern) for pattern in _DENY_READ_BASENAMES)


def is_protected_write_path(
    rel_path: str | Path, *, allow_lockfiles: bool = False
) -> tuple[bool, str]:
    """Return (blocked, reason) for write/patch/delete/restore operations."""
    norm = _normalize_rel(rel_path)
    if not norm:
        return True, "empty target path"
    posix = PurePosixPath(norm)
    parts_low = [p.lower() for p in posix.parts]
    name_low = posix.name.lower()

    for part in parts_low:
        if part in _DENY_WRITE_DIR_PARTS:
            return True, f"modifying internal directory '{part}/' is blocked by policy"

    if name_low in _ALLOW_READ_EXACT_BASENAMES:
        return False, ""

    for pattern in _DENY_WRITE_BASENAMES:
        if fnmatch.fnmatch(name_low, pattern):
            return True, f"modifying sensitive file '{posix.name}' is blocked by policy"

    if not allow_lockfiles and name_low in LOCKFILE_BASENAMES:
        return (
            True,
            f"modifying lockfile '{posix.name}' is blocked unless explicitly allowed",
        )

    return False, ""


def assert_read_allowed(rel_path: str | Path) -> None:
    """Raise PolicyError if reading rel_path is denied by path policy."""
    if is_sensitive_read_path(rel_path):
        raise PolicyError(
            f"Reading sensitive file is blocked by policy: {_normalize_rel(rel_path)}",
            hint="Keep secrets in .env (never exposed to model tools); use .env.example for templates.",
        )


def assert_write_allowed(rel_path: str | Path, *, allow_lockfiles: bool = False) -> None:
    """Raise PolicyError if modifying rel_path is denied by path policy."""
    blocked, reason = is_protected_write_path(rel_path, allow_lockfiles=allow_lockfiles)
    if blocked:
        raise PolicyError(
            f"Write blocked for '{_normalize_rel(rel_path)}': {reason}",
        )
