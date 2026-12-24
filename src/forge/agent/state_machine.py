"""Explicit, validated state machine for Forge agent execution."""

from __future__ import annotations

from dataclasses import dataclass, field

from forge.errors import StateTransitionError
from forge.types import AgentState

ALLOWED_TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.INTAKE: frozenset(
        {AgentState.CONTEXT, AgentState.FAILED, AgentState.BUDGET_HIT, AgentState.CANCELLED}
    ),
    AgentState.CONTEXT: frozenset(
        {AgentState.PLAN, AgentState.FAILED, AgentState.BUDGET_HIT, AgentState.CANCELLED}
    ),
    AgentState.PLAN: frozenset(
        {
            AgentState.EDIT,
            AgentState.DONE,
            AgentState.FAILED,
            AgentState.BUDGET_HIT,
            AgentState.CANCELLED,
        }
    ),
    AgentState.EDIT: frozenset(
        {AgentState.VERIFY, AgentState.FAILED, AgentState.BUDGET_HIT, AgentState.CANCELLED}
    ),
    AgentState.VERIFY: frozenset(
        {
            AgentState.DONE,
            AgentState.REPAIR,
            AgentState.FAILED,
            AgentState.BUDGET_HIT,
            AgentState.CANCELLED,
        }
    ),
    AgentState.REPAIR: frozenset(
        {AgentState.EDIT, AgentState.FAILED, AgentState.BUDGET_HIT, AgentState.CANCELLED}
    ),
    AgentState.DONE: frozenset(),
    AgentState.FAILED: frozenset(),
    AgentState.BUDGET_HIT: frozenset(),
    AgentState.CANCELLED: frozenset(),
}

TERMINAL_STATES: frozenset[AgentState] = frozenset(
    {AgentState.DONE, AgentState.FAILED, AgentState.BUDGET_HIT, AgentState.CANCELLED}
)


@dataclass
class StateMachine:
    """Tracks current AgentState and enforces allowed transitions strictly."""

    state: AgentState = AgentState.INTAKE
    plan_only: bool = False
    history: list[tuple[AgentState, AgentState, str]] = field(default_factory=list)

    def can_transition(self, target: AgentState) -> bool:
        if target == AgentState.CANCELLED and self.state not in TERMINAL_STATES:
            return True
        if self.state == AgentState.PLAN and target == AgentState.DONE and not self.plan_only:
            return False
        return target in ALLOWED_TRANSITIONS.get(self.state, frozenset())

    def transition(self, target: AgentState, *, reason: str = "") -> AgentState:
        if target == AgentState.CANCELLED and self.state not in TERMINAL_STATES:
            prev = self.state
            self.state = target
            self.history.append((prev, target, reason))
            return self.state
        if not self.can_transition(target):
            raise StateTransitionError(
                f"Invalid state transition: {self.state.value} -> {target.value}"
                + (f" ({reason})" if reason else "")
            )
        prev = self.state
        self.state = target
        self.history.append((prev, target, reason))
        return self.state

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES
