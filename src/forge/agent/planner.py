"""Planning step builder using FAST_MODEL."""

from __future__ import annotations

from collections.abc import Callable

from forge.agent.prompts import PLAN_INSTRUCTIONS, SYSTEM_PROMPT, parse_agent_action
from forge.context.assembler import ContextBundle
from forge.gateway.router import ModelGateway
from forge.types import AgentAction, Message, ModelResponse


def generate_plan(
    gateway: ModelGateway,
    *,
    task: str,
    context: ContextBundle,
    max_tokens: int = 2000,
    on_delta: Callable[[str], None] | None = None,
) -> tuple[AgentAction, ModelResponse]:
    """Ask FAST_MODEL for a concise, minimal change plan and verification strategy."""
    messages = [
        Message(role="system", content=SYSTEM_PROMPT),
        Message(
            role="user",
            content=(
                f"{PLAN_INSTRUCTIONS}\n\n"
                f"TASK:\n{task}\n\n"
                f"REPOSITORY EVIDENCE:\n{context.rendered_text}"
            ),
        ),
    ]
    if on_delta is not None:
        response = gateway.complete_stream(
            messages, on_delta=on_delta, fast=True, max_tokens=max_tokens
        )
    else:
        response = gateway.complete(messages, fast=True, max_tokens=max_tokens)
    try:
        action = parse_agent_action(
            response.text,
            allowed_actions=frozenset({"plan"}),
        )
    except ValueError:
        # Preserve raw text as a single-line plan summary rather than crashing plan-only runs.
        lines = [ln.strip("-* ").strip() for ln in response.text.splitlines() if ln.strip()][:8]
        action = AgentAction(action="plan", summary=response.text[:300], plan=lines)
    return action, response
