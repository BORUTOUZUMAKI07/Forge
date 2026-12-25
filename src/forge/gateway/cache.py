"""Bounded, TTL-expiring local response cache with LRU eviction and versioned keys."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from forge.store.lock import atomic_write_text
from forge.types import Message, ModelResponse

CACHE_KEY_VERSION = "v2"


class ResponseCache:
    """File-backed JSON cache keyed by SHA-256 with TTL, max entries, and max MB caps."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        enabled: bool = False,
        ttl_seconds: float = 86_400.0,
        max_entries: int = 200,
        max_mb: float = 20.0,
    ) -> None:
        self.cache_dir = cache_dir
        self.enabled = enabled
        self.ttl_seconds = ttl_seconds
        self.max_entries = max(1, max_entries)
        self.max_bytes = max(1, int(max_mb * 1024 * 1024))
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._writes_since_evict = 0

    def _key(
        self,
        *,
        provider: str,
        model: str,
        messages: Sequence[Message],
        temperature: float,
        max_tokens: int,
    ) -> str:
        payload = {
            "v": CACHE_KEY_VERSION,
            "provider": provider,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [m.model_dump() for m in messages],
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _evict(self) -> None:
        if not self.cache_dir.is_dir():
            return
        now = time.time()
        entries: list[tuple[float, int, Path]] = []
        for path in self.cache_dir.glob("*.json"):
            try:
                st = path.stat()
            except OSError:
                continue
            if self.ttl_seconds > 0 and (now - st.st_mtime) > self.ttl_seconds:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                continue
            entries.append((st.st_mtime, st.st_size, path))

        # Oldest mtime first (LRU).
        entries.sort(key=lambda item: item[0])
        total_bytes = sum(size for _, size, _ in entries)
        count = len(entries)

        for _, size, path in entries:
            if count <= self.max_entries and total_bytes <= self.max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
                total_bytes -= size
                count -= 1
            except OSError:
                pass

    def get(
        self,
        *,
        provider: str,
        model: str,
        messages: Sequence[Message],
        temperature: float,
        max_tokens: int,
    ) -> ModelResponse | None:
        if not self.enabled:
            return None
        path = (
            self.cache_dir
            / f"{self._key(provider=provider, model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)}.json"
        )
        with self._lock:
            if not path.is_file():
                self.misses += 1
                return None
            try:
                st = path.stat()
                if self.ttl_seconds > 0 and (time.time() - st.st_mtime) > self.ttl_seconds:
                    path.unlink(missing_ok=True)
                    self.misses += 1
                    return None
                resp = ModelResponse.model_validate_json(path.read_text(encoding="utf-8"))
                # Touch mtime for LRU semantics without discarding a valid cached response.
                with contextlib.suppress(OSError):
                    os.utime(path, None)
                self.hits += 1
                return resp
            except Exception:
                self.misses += 1
                return None

    def put(
        self,
        *,
        provider: str,
        model: str,
        messages: Sequence[Message],
        temperature: float,
        max_tokens: int,
        response: ModelResponse,
    ) -> None:
        if not self.enabled:
            return
        path = (
            self.cache_dir
            / f"{self._key(provider=provider, model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)}.json"
        )
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, response.model_dump_json())
            self._writes_since_evict += 1
            # Evict immediately when approaching limits or every 16 writes (avoids O(N log N) glob/stat per put).
            if self._writes_since_evict >= 16 or self.max_entries <= 16:
                self._evict()
                self._writes_since_evict = 0
