"""Redacted JSONL trace writer/reader per session."""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from pathlib import Path
from typing import Any

from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_obj
from forge.types import utc_now_iso

MAX_TRACE_BYTES = 10 * 1024 * 1024  # 10 MiB per session trace cap

ALLOWED_EVENT_TYPES = frozenset(
    {
        "state_transition",
        "model_call",
        "tool_call",
        "command_result",
        "patch_applied",
        "verification",
        "verdict",
        "info",
        "error",
    }
)


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class TraceWriter:
    """Appends structured, redacted JSONL events for a single session safely."""

    def __init__(
        self,
        trace_dir: Path,
        session_id: str,
        *,
        max_bytes: int = MAX_TRACE_BYTES,
    ) -> None:
        validate_session_id(session_id)
        self.trace_dir = trace_dir
        self.session_id = session_id
        self.max_bytes = max_bytes
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.trace_dir / f"{session_id}.jsonl"
        self._lock = _get_path_lock(self.path)

    def write(self, event: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Write one redacted JSONL trace event with thread-safe size-cap rotation."""
        import time

        record: dict[str, Any] = {
            "ts": utc_now_iso(),
            "session_id": self.session_id,
            "event": event if event in ALLOWED_EVENT_TYPES else "info",
            "data": redact_obj(data or {}),
        }
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        line_bytes = len(line.encode("utf-8"))
        with self._lock:
            if self.path.is_file() and self.path.stat().st_size + line_bytes > self.max_bytes:
                rotated = self.path.with_suffix(".jsonl.1")
                for attempt in range(3):
                    try:
                        os.replace(self.path, rotated)
                        break
                    except PermissionError:
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))
                    except FileNotFoundError:
                        break
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
        return record

    @classmethod
    def read_events(cls, trace_path: Path, *, tail: int | None = None) -> list[dict[str, Any]]:
        """Read trace events from disk, optionally returning only the last `tail` records."""
        if not trace_path.is_file():
            return []
        if tail is not None and tail == 0:
            return []
        buf: deque[dict[str, Any]] | list[dict[str, Any]] = (
            deque(maxlen=tail) if (tail is not None and tail > 0) else []
        )
        with trace_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    buf.append(parsed)
        return list(buf)
