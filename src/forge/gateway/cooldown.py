"""Temporary cooldown registry for rate-limited or broken provider/model pairs."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class ProviderCooldown:
    """Track short-lived provider outages so fallback/eval runs avoid hammering dead endpoints.

    Cooldowns are keyed by `(provider, model)` for model-specific errors (404 model not found)
    and `(provider, None)` for provider-wide outages (429 quotas, auth failures, 5xx).
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: dict[tuple[str, str | None], float] = {}
        self._reasons: dict[tuple[str, str | None], str] = {}
        self._lock = threading.Lock()

    def mark(
        self,
        provider: str,
        *,
        seconds: float,
        reason: str = "",
        model: str | None = None,
    ) -> None:
        if seconds <= 0:
            return
        key = (provider.lower(), model or None)
        until = self._clock() + seconds
        with self._lock:
            self._until[key] = max(self._until.get(key, 0.0), until)
            if reason:
                self._reasons[key] = reason

    def remaining(self, provider: str, model: str | None = None) -> float:
        """Return the longest remaining cooldown in seconds (0.0 if available)."""
        now = self._clock()
        name = provider.lower()
        with self._lock:
            keys = ((name, model), (name, None))
            remaining = max((self._until.get(k, 0.0) - now for k in keys), default=0.0)
            for key in list(self._until):
                if self._until[key] <= now:
                    self._until.pop(key, None)
                    self._reasons.pop(key, None)
            return max(0.0, remaining)

    def is_cooling(self, provider: str, model: str | None = None) -> bool:
        return self.remaining(provider, model) > 0.0

    def reason(self, provider: str, model: str | None = None) -> str:
        name = provider.lower()
        with self._lock:
            for key in ((name, model), (name, None)):
                if key in self._reasons:
                    return self._reasons[key]
        return ""

    def snapshot(self) -> dict[str, float]:
        """Return a non-secret view of active cooldowns for diagnostics."""
        now = self._clock()
        with self._lock:
            return {
                f"{provider}:{model or '*'}": round(until - now, 1)
                for (provider, model), until in self._until.items()
                if until > now
            }
