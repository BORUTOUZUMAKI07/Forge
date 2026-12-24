"""Interactive approval prompt with safe non-interactive default deny."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Literal

from forge.safety.redact import redact_text

ApprovalChoice = Literal["allow_once", "allow_session", "allow_project", "deny"]


class ApprovalManager:
    """Requests explicit user confirmation for ASK commands.

    In non-interactive environments (no TTY and no custom prompt_fn), defaults to deny.
    """

    def __init__(
        self,
        *,
        interactive: bool | None = None,
        prompt_fn: Callable[[str], bool] | None = None,
        action_prompt_fn: Callable[[str, str, str, str], ApprovalChoice] | None = None,
    ) -> None:
        if interactive is None:
            interactive = sys.stdin.isatty() and sys.stdout.isatty()
        self.interactive = interactive
        self._prompt_fn = prompt_fn
        self._action_prompt_fn = action_prompt_fn

    def approve_action(
        self, action: str, resource: str, *, rule_source: str, reason: str
    ) -> ApprovalChoice:
        """Request a scoped permission approval: allow_once | allow_session | allow_project | deny."""
        safe_res = redact_text(resource)
        safe_reason = redact_text(reason)
        if self._action_prompt_fn is not None:
            return self._action_prompt_fn(action, safe_res, rule_source, safe_reason)
        if self._prompt_fn is not None:
            msg = f"Approve {action} '{safe_res}' [{rule_source}: {safe_reason}]? [y/N]: "
            return "allow_once" if self._prompt_fn(msg) else "deny"
        if not self.interactive:
            return "deny"
        prompt = (
            f"Permission request [{rule_source}: {safe_reason}]\n"
            f"  {action}: {safe_res}\n"
            "Choice [y=once / s=session / p=project / N=deny]: "
        )
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "deny"
        if answer in {"y", "yes", "once"}:
            return "allow_once"
        if answer in {"s", "session"}:
            return "allow_session"
        if answer in {"p", "project"}:
            return "allow_project"
        return "deny"

    def approve_command(self, command: str, reason: str) -> bool:
        """Ask the user whether to execute the exact command shown (redacted)."""
        safe_cmd = redact_text(command)
        safe_reason = redact_text(reason)
        message = f"Approve command [{safe_reason}]?\n  $ {safe_cmd}\nProceed? [y/N]: "

        if self._prompt_fn is not None:
            return bool(self._prompt_fn(message))

        if not self.interactive:
            return False

        try:
            answer = input(message).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in {"y", "yes"}
