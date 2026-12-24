"""Minimal Protocol interfaces for Dependency Inversion across Forge."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from forge.context.assembler import ContextBundle
from forge.types import Message, ModelResponse, ToolResult, VerificationResult


class ModelCompleter(Protocol):
    """Abstraction over a model gateway completion call."""

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int = 4000,
        timeout_seconds: float | None = None,
    ) -> ModelResponse: ...


class CheckVerifier(Protocol):
    """Abstraction over deterministic verification execution."""

    def run(
        self,
        repo_root: Path,
        *,
        explicit_command: str = "",
    ) -> VerificationResult: ...


class ContextProvider(Protocol):
    """Abstraction over repository context assembly."""

    def assemble(
        self,
        repo_root: Path,
        task: str,
        *,
        latest_error: str = "",
        touched_files: list[str] | None = None,
        extra_files: list[str] | None = None,
        max_source_files: int = 8,
    ) -> ContextBundle: ...


class ToolDispatcher(Protocol):
    """Abstraction over invoking a registered tool by name."""

    def invoke(
        self,
        name: str,
        ctx: Any,
        args: dict[str, Any] | None = None,
    ) -> ToolResult: ...
