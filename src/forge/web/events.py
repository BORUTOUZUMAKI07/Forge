"""SSE event fan-out hub and interactive command approval bridge for Forge Web IDE."""

from __future__ import annotations

import contextlib
import json
import queue
import threading
import time
from typing import Any

from forge.safety.approvals import ApprovalManager
from forge.safety.redact import redact_text


class EventHub:
    """Thread-safe fan-out hub broadcasting JSON events to active SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[str]] = []
        self._history: list[dict[str, Any]] = []

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._clients.remove(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"type": event_type, "ts": time.time(), "data": data}
        encoded = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            self._history.append(payload)
            if len(self._history) > 200:
                self._history = self._history[-200:]
            for q in list(self._clients):
                with contextlib.suppress(queue.Full):
                    q.put_nowait(encoded)

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history[-limit:])


class InteractiveApprovalBridge(ApprovalManager):
    """Bridges tool `approve_command()` calls to the Web IDE Approval Inbox modal."""

    def __init__(self, hub: EventHub) -> None:
        super().__init__(interactive=True)
        self._hub = hub
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending: dict[str, Any] | None = None
        self._decision: str = "deny"
        self._session_allows: set[str] = set()
        self._counter = 0

    def approve_command(self, command: str, reason: str) -> bool:
        key = command.strip()
        with self._lock:
            if key in self._session_allows:
                return True
            self._counter += 1
            req_id = f"apr_{self._counter}"
            self._event.clear()
            self._decision = "deny"
            self._pending = {
                "id": req_id,
                "command": redact_text(command),
                "reason": redact_text(reason),
            }
        self._hub.publish("approval_needed", dict(self._pending))
        self._event.wait(timeout=180.0)
        with self._lock:
            decision = self._decision
            if decision == "session":
                self._session_allows.add(key)
            self._pending = None
        self._hub.publish("approval_resolved", {"id": req_id, "decision": decision})
        return decision in {"once", "session", "project"}

    def resolve(self, req_id: str, decision: str) -> bool:
        with self._lock:
            if self._pending is None or self._pending["id"] != req_id:
                return False
            self._decision = (
                decision if decision in {"once", "session", "project", "deny"} else "deny"
            )
            self._event.set()
            return True

    def cancel_pending(self) -> None:
        """Immediately unblock any waiting approval request with deny."""
        with self._lock:
            if self._pending is not None:
                self._decision = "deny"
                self._event.set()

    def current(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._pending) if self._pending is not None else None
