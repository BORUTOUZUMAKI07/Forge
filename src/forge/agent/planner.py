"""Planning step builder using FAST_MODEL."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from forge.agent.prompts import PLAN_INSTRUCTIONS, SYSTEM_PROMPT, parse_agent_action
from forge.context.assembler import ContextBundle
from forge.gateway.router import ModelGateway
from forge.types import AgentAction, Message, ModelResponse

_SUMMARY_FIELD_RE = re.compile(r'"summary"\s*:\s*"([^"]{1,300})"')


def _extract_fallback_plan(raw_text: str) -> AgentAction:
    """Build a readable fallback plan when FAST_MODEL returns wrong-action or truncated JSON."""
    stripped = raw_text.strip()
    if stripped.startswith("{") or stripped.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE).strip()
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            summary = str(obj.get("summary") or "").strip()
            raw_plan = obj.get("plan")
            steps = (
                [str(s).strip() for s in raw_plan if str(s).strip()][:8]
                if isinstance(raw_plan, list)
                else []
            )
            if not steps and summary:
                steps = [summary]
            if summary or steps:
                return AgentAction(
                    action="plan",
                    summary=(summary or steps[0])[:300],
                    plan=steps or [summary[:300]],
                )
        m = _SUMMARY_FIELD_RE.search(cleaned)
        if m:
            summary = m.group(1).strip()
            return AgentAction(action="plan", summary=summary, plan=[summary])
        return AgentAction(
            action="plan",
            summary="Inspect repository and apply minimal verified fix.",
            plan=["Inspect repository and apply minimal verified fix."],
        )
    lines = [ln.strip("-* ").strip() for ln in stripped.splitlines() if ln.strip()][:8]
    summary = lines[0][:300] if lines else "Inspect repository and apply minimal verified fix."
    return AgentAction(action="plan", summary=summary, plan=lines or [summary])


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
        action = _extract_fallback_plan(response.text)
    return action, response
