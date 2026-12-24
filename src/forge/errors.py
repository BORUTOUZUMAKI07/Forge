"""Structured error hierarchy for Forge."""

from __future__ import annotations


class ForgeError(Exception):
    """Base error for all Forge exceptions."""

    exit_code: int = 2

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        self.message = message
        self.hint = hint
        super().__init__(message if not hint else f"{message} (hint: {hint})")


class ConfigError(ForgeError):
    """Configuration or environment validation error."""

    exit_code = 5


class PolicyError(ForgeError):
    """Safety policy or workspace boundary violation."""

    exit_code = 5


class WorkspaceEscapeError(PolicyError):
    """Attempted to access a path outside the workspace jail."""


class CommandBlockedError(PolicyError):
    """Command was blocked by command safety policy."""


class BudgetExceededError(ForgeError):
    """Execution budget limit reached."""

    exit_code = 4


class StateTransitionError(ForgeError):
    """Invalid agent state machine transition."""

    exit_code = 2


class ProviderError(ForgeError):
    """LLM provider error."""

    exit_code = 2

    def __init__(
        self,
        message: str,
        *,
        provider: str = "unknown",
        status_code: int | None = None,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
        error_kind: str = "unknown",
        hint: str | None = None,
    ) -> None:
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.error_kind = error_kind
        super().__init__(message, hint=hint)


def is_provider_unavailable(exc: BaseException | None) -> bool:
    """Classify infrastructure/provider outages distinctly from agent task failures."""
    if isinstance(exc, ProviderError):
        return True
    if exc is None:
        return False
    text = str(exc).lower()
    return (
        "all configured providers failed" in text
        or "all tool-capable providers failed" in text
        or "provider unavailable" in text
    )


class PatchError(ForgeError):
    """Failed to parse or apply a unified diff patch."""

    exit_code = 2


class ToolError(ForgeError):
    """Tool execution error."""

    exit_code = 2


class CancelledError(ForgeError):
    """Run was cancelled by user interrupt."""

    exit_code = 3
