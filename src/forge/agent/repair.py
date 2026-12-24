"""Repair step helper sending latest error, touched files, and diff summary to DEFAULT_MODEL."""

from __future__ import annotations

from collections.abc import Callable

from forge.agent.prompts import REPAIR_INSTRUCTIONS, SYSTEM_PROMPT, parse_agent_action
from forge.context.compaction import ConversationState, compact_history
from forge.gateway.router import ModelGateway
from forge.safety.redact import redact_text
from forge.types import AgentAction, Message, ModelResponse


def generate_repair(
    gateway: ModelGateway,
    *,
    state: ConversationState,
    diff_summary: str,
    context_text: str,
    history_entries: list[str],
    max_tokens: int = 4000,
    on_delta: Callable[[str], None] | None = None,
    on_model_response: Callable[[ModelResponse], None] | None = None,
) -> tuple[AgentAction, ModelResponse]:
    """Request a targeted minimal corrective patch based on latest verification failure."""
    compacted = compact_history(state, history_entries, max_chars=8000, keep_recent=6)
    safe_diff = redact_text(diff_summary[:6000])
    messages = [
        Message(role="system", content=SYSTEM_PROMPT),
        Message(
            role="user",
            content=(
                f"{REPAIR_INSTRUCTIONS}\n\n"
                f"{compacted}\n\n"
                f"CURRENT DIFF:\n{safe_diff or '(no diff yet)'}\n\n"
                f"RELEVANT CONTEXT:\n{context_text[:20000]}"
            ),
        ),
    ]
    if on_delta is not None:
        response = gateway.complete_stream(
            messages, on_delta=on_delta, fast=False, max_tokens=max_tokens
        )
    else:
        response = gateway.complete(messages, fast=False, max_tokens=max_tokens)
    repair_allowed = frozenset({"apply_patch", "write_file", "tool_calls", "verify", "fail"})
    try:
        action = parse_agent_action(response.text, allowed_actions=repair_allowed)
    except ValueError as first_exc:
        # One bounded recovery turn with an explicit compact-JSON instruction.
        # Never relax schema validation; only give the model a chance to resend
        # a complete, escaped patch instead of aborting the whole repair.
        recovery_messages = [
            *messages,
            Message(role="assistant", content=redact_text(response.text[-1500:])),
            Message(
                role="user",
                content=(
                    "Your previous JSON response was invalid or incomplete. "
                    "Return ONLY ONE compact, complete JSON object with action='apply_patch' "
                    "and a minimal unified_diff (escape newlines as \\n), or action='verify' "
                    "if no further edit is needed, or action='fail' with an honest reason."
                ),
            ),
        ]
        retry_resp = gateway.complete(recovery_messages, fast=False, max_tokens=max_tokens)
        if on_model_response is not None:
            on_model_response(retry_resp)
        try:
            action = parse_agent_action(retry_resp.text, allowed_actions=repair_allowed)
        except ValueError as exc:
            detail = f"{first_exc} | retry: {exc}"
            action = AgentAction(
                action="fail",
                summary=f"Repair response parse failed: {redact_text(detail)[:300]}",
            )
    return action, response
