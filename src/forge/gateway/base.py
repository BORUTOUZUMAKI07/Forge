"""Base provider interface, token estimator, and HTTP retry classification."""

from __future__ import annotations

import math
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from forge.errors import ProviderError
from forge.gateway.tokenizer import count_tokens as _count_tokens
from forge.gateway.tools import ToolCall
from forge.safety.redact import redact_obj, redact_text
from forge.types import Message, ModelResponse

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 409, 429, 500, 502, 503, 504})
NON_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({400, 401, 402, 403, 404, 422})

_RETRY_HINT_RE = re.compile(
    r"(?:retry[-_\s]*after|retry[-_\s]*delay|retry\s+in|try\s+again\s+in)\W*"
    r"([0-9]+(?:\.[0-9]+)?)\s*(?:s|sec|secs|seconds)?\b"
    r"(?!\s*(?:ms|msec|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)\b)",
    re.IGNORECASE,
)


def is_retryable_status(status_code: int) -> bool:
    """Return True only for transient HTTP status codes."""
    if status_code in NON_RETRYABLE_STATUS_CODES:
        return False
    return status_code in RETRYABLE_STATUS_CODES or status_code >= 500


def parse_retry_after(resp: httpx.Response) -> float | None:
    """Return a provider-advertised wait duration in seconds, or None.

    Supports the standard `Retry-After` header (delta-seconds or HTTP-date) and
    common provider body hints (Groq `try again in 16.2s`, Gemini `retryDelay: "17s"`).
    """
    header = resp.headers.get("retry-after")
    if header:
        raw = header.strip()
        try:
            delta = float(raw)
            if math.isfinite(delta) and delta >= 0.0:
                return delta
        except ValueError:
            pass
        try:
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            delta = (when - datetime.now(UTC)).total_seconds()
            if delta > 0.0:
                return delta
        except (TypeError, ValueError, OverflowError):
            pass

    body = resp.text[:2000]
    match = _RETRY_HINT_RE.search(body)
    if match:
        try:
            delta = float(match.group(1))
            if math.isfinite(delta) and delta >= 0.0:
                return delta
        except ValueError:
            pass
    return None


_TPM_LIMIT_RE = re.compile(r"\blimit\s+([0-9]{3,7})\b", re.IGNORECASE)


def parse_token_limit_from_413(body_snippet: str) -> int | None:
    """Extract numeric token limit from an HTTP 413 message (e.g. Groq `Limit 8000`)."""
    match = _TPM_LIMIT_RE.search(body_snippet)
    if not match:
        return None
    try:
        val = int(match.group(1))
    except ValueError:
        return None
    return val if val >= 500 else None


def classify_provider_error(status: int, body_snippet: str) -> str:
    """Return a concise machine-readable error classification (never echoes secrets)."""
    lowered = body_snippet.lower()
    if status == 429:
        if any(
            marker in lowered
            for marker in (
                "quota",
                "insufficient_quota",
                "free-models-per-day",
                "free_daily_limit",
                "tokens per day",
                "requests per day",
                "daily limit",
                "per-day",
            )
        ):
            return "quota"
        return "rate_limit"
    if status == 413:
        return "request_too_large"
    if status == 402:
        return "quota"
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "model_not_found" if "model" in lowered else "not_found"
    if status >= 500:
        return "server_error"
    return "http_error"


def count_tokens_estimate(text: str, model: str = "") -> int:
    """Best-effort token count via optional tiktoken or calibrated stdlib estimator."""
    count, _ = _count_tokens(text, model)
    return count


def redact_messages(messages: Sequence[Message]) -> list[Message]:
    """Redact potential secrets from all messages before sending to any provider."""
    out: list[Message] = []
    for m in messages:
        redacted_calls: list[dict[str, Any]] | None = None
        if m.tool_calls is not None:
            redacted_calls = [
                {
                    **tc,
                    "arguments": (
                        redact_text(tc["arguments"])
                        if isinstance(tc.get("arguments"), str)
                        else redact_obj(tc.get("arguments"))
                    ),
                }
                for tc in m.tool_calls
            ]
        out.append(
            Message(
                role=m.role,
                content=redact_text(m.content),
                tool_calls=redacted_calls,
                tool_call_id=m.tool_call_id,
                name=m.name,
            )
        )
    return out


class ModelProvider(ABC):
    """Abstract adapter for a single LLM provider."""

    name: str
    default_model: str = ""
    fast_model: str = ""

    def __init__(self, *, client: httpx.Client | None = None) -> None:
        self._client = client
        self._client_lock = threading.Lock()
        self._owned_client: httpx.Client | None = None

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if credentials/config for this provider are present."""

    @abstractmethod
    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        """Execute a single completion request (no retry loop inside adapter)."""

    def complete_stream(
        self,
        messages: Sequence[Message],
        *,
        on_delta: Callable[[str], None] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        """Execute a streaming completion (default falls back to complete() + single delta)."""
        resp = self.complete(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
        if on_delta is not None and resp.text:
            on_delta(resp.text)
        return resp

    def complete_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        """Execute a completion with native tool schemas (override in supporting adapters)."""
        del messages, tool_specs, model, temperature, max_tokens, timeout_seconds
        raise ProviderError(
            f"{self.name} does not implement native tool calling.",
            provider=self.name,
            retryable=False,
        )

    def complete_stream_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        on_delta: Callable[[str], None] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        """Stream text and native tool calls (default falls back to complete_with_tools)."""
        resp, calls = self.complete_with_tools(
            messages,
            tool_specs,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
        if on_delta is not None and resp.text:
            on_delta(resp.text)
        return resp, calls

    def healthcheck(self, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        """Lightweight connectivity check (override in providers that support it)."""
        del timeout_seconds
        return (self.is_configured(), "configured" if self.is_configured() else "not configured")

    def _get_client(self, timeout_seconds: float) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        lock = getattr(self, "_client_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._client_lock = lock
        with lock:
            owned: httpx.Client | None = getattr(self, "_owned_client", None)
            if owned is None:
                owned = httpx.Client(timeout=timeout_seconds, trust_env=False)
                self._owned_client = owned
            return owned, False

    def close(self) -> None:
        """Close any lazily pooled HTTP client owned by this provider."""
        lock = getattr(self, "_client_lock", None)
        if lock is None:
            owned: httpx.Client | None = getattr(self, "_owned_client", None)
            if owned is not None:
                owned.close()
                self._owned_client = None
            return
        with lock:
            owned = getattr(self, "_owned_client", None)
            if owned is not None:
                owned.close()
                self._owned_client = None

    def _raise_http_error(self, resp: httpx.Response) -> None:
        status = resp.status_code
        retry_after = parse_retry_after(resp)
        error_kind = classify_provider_error(status, resp.text[:500])
        body_snippet = redact_text(resp.text[:300])
        retryable = is_retryable_status(status)
        if status in (401, 403):
            raise ProviderError(
                f"{self.name} authentication failed (HTTP {status}): {body_snippet}",
                provider=self.name,
                status_code=status,
                retryable=False,
                retry_after_seconds=retry_after,
                error_kind=error_kind,
                hint=f"Check your {self.name.upper()} API key in .env.",
            )
        if status == 429 and retry_after is not None:
            extra = f" Retry-After: {retry_after:.1f}s."
        else:
            extra = ""
        raise ProviderError(
            f"{self.name} returned HTTP {status}: {body_snippet}{extra}",
            provider=self.name,
            status_code=status,
            retryable=retryable,
            retry_after_seconds=retry_after,
            error_kind=error_kind,
        )
