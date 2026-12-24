"""Secret redaction for logs, traces, prompts, and user-facing errors."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"

# Compiled regex patterns for common secret formats.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Private key blocks
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    # Authorization headers / Bearer tokens
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([A-Za-z0-9._\-+/=]{8,})"),
    re.compile(r"(?i)(authorization\s*[:=]\s*basic\s+)([A-Za-z0-9._\-+/=]{8,})"),
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]{16,})"),
    # Provider-specific token prefixes
    re.compile(r"\b(sk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(gsk_[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(tvly-[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(fc-[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(e2b_[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    # Generic key=value / key: value / JSON "key": "value" assignments for sensitive names
    re.compile(
        r"(?i)([\"']?\b[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|COOKIE|SESSION_ID)"
        r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;\}]{6,})([\"']?)"
    ),
    # URL query parameters carrying keys/tokens
    re.compile(r"(?i)([?&](?:api_?key|key|token|access_token|secret|signature)=)([^&\s\"']{6,})"),
    # Connection string passwords (scheme://user:password@host)
    re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/\s@]+:)([^@/\s]+)(@)"),
)

_SENSITIVE_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "private_key",
    "access_key",
    "authorization",
    "credential",
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a dict/env key name looks sensitive."""
    lowered = key.lower()
    return any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS)


class Redactor:
    """Stateful redactor combining explicit known secret values and regex patterns."""

    def __init__(self, secret_values: Iterable[str] | None = None) -> None:
        self._literals: list[str] = []
        if secret_values:
            self.add_secrets(secret_values)

    def add_secrets(self, values: Iterable[str]) -> None:
        """Register literal secret strings to mask (minimum length 6 to avoid false positives)."""
        seen = set(self._literals)
        for raw in values:
            val = raw.strip()
            if len(val) >= 6 and val not in seen:
                seen.add(val)
                self._literals.append(val)
        # Mask longest literals first to avoid partial leftovers.
        self._literals.sort(key=len, reverse=True)

    def add_env_secrets(self, env: Mapping[str, str]) -> None:
        """Register all sensitive-looking values from an environment mapping."""
        to_add = [val for key, val in env.items() if is_sensitive_key(key) and val]
        self.add_secrets(to_add)

    def redact_text(self, text: str) -> str:
        """Return text with known literals and secret-like patterns masked."""
        if not text:
            return text
        out = text
        for secret in self._literals:
            if secret in out:
                out = out.replace(secret, REDACTED)

        for pattern in _SECRET_PATTERNS:
            if pattern.groups in (0, 1):
                out = pattern.sub(REDACTED, out)
            elif pattern.groups == 2:
                out = pattern.sub(rf"\1{REDACTED}", out)
            elif pattern.groups == 3:
                out = pattern.sub(rf"\1{REDACTED}\3", out)
        return out

    def redact_obj(self, value: Any, *, key_name: str | None = None) -> Any:
        """Recursively redact secrets from JSON-like nested objects."""
        if key_name and is_sensitive_key(key_name) and isinstance(value, str) and value:
            # Avoid hiding pure token count fields or model names if someone ever misnames them.
            return REDACTED
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, Mapping):
            return {
                str(k): (
                    v
                    if isinstance(v, int | float | bool) or v is None
                    else self.redact_obj(v, key_name=str(k))
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.redact_obj(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_obj(item) for item in value]
        return value


_DEFAULT_REDACTOR = Redactor()


def get_default_redactor() -> Redactor:
    """Return the process-wide default Redactor instance."""
    return _DEFAULT_REDACTOR


def redact_text(text: str) -> str:
    """Redact text using the process-wide default Redactor."""
    return _DEFAULT_REDACTOR.redact_text(text)


def redact_obj(value: Any) -> Any:
    """Redact nested objects using the process-wide default Redactor."""
    return _DEFAULT_REDACTOR.redact_obj(value)


def redact_for_path(path: str, content: str) -> str:
    """Apply aggressive value masking when content comes from an env/secret-like file."""
    from forge.safety.path_policy import is_sensitive_read_path

    if is_sensitive_read_path(path):
        masked_lines: list[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                masked_lines.append(line)
            else:
                k, _ = line.split("=", 1)
                masked_lines.append(f"{k}={REDACTED}")
        return "\n".join(masked_lines)
    return redact_text(content)
