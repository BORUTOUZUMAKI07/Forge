"""Unit tests for the explicit agent state machine."""

from __future__ import annotations

import pytest

from forge.agent.state_machine import StateMachine
from forge.errors import StateTransitionError
from forge.types import AgentState


def test_happy_path_transitions() -> None:
    sm = StateMachine()
    assert sm.state == AgentState.INTAKE
    sm.transition(AgentState.CONTEXT)
    sm.transition(AgentState.PLAN)
    sm.transition(AgentState.EDIT)
    sm.transition(AgentState.VERIFY)
    sm.transition(AgentState.DONE)
    assert sm.is_terminal
    assert len(sm.history) == 5


def test_plan_to_done_only_allowed_in_plan_only_mode() -> None:
    sm_normal = StateMachine(plan_only=False)
    sm_normal.transition(AgentState.CONTEXT)
    sm_normal.transition(AgentState.PLAN)
    with pytest.raises(StateTransitionError):
        sm_normal.transition(AgentState.DONE)

    sm_plan = StateMachine(plan_only=True)
    sm_plan.transition(AgentState.CONTEXT)
    sm_plan.transition(AgentState.PLAN)
    sm_plan.transition(AgentState.DONE)
    assert sm_plan.state == AgentState.DONE


def test_invalid_transitions_rejected() -> None:
    sm = StateMachine()
    with pytest.raises(StateTransitionError):
        sm.transition(AgentState.DONE)
    with pytest.raises(StateTransitionError):
        sm.transition(AgentState.EDIT)
    with pytest.raises(StateTransitionError):
        sm.transition(AgentState.VERIFY)


def test_repair_cycle_and_cancel() -> None:
    sm = StateMachine()
    sm.transition(AgentState.CONTEXT)
    sm.transition(AgentState.PLAN)
    sm.transition(AgentState.EDIT)
    sm.transition(AgentState.VERIFY)
    sm.transition(AgentState.REPAIR)
    sm.transition(AgentState.EDIT)
    sm.transition(AgentState.CANCELLED, reason="ctrl-c")
    assert sm.is_terminal
    with pytest.raises(StateTransitionError):
        sm.transition(AgentState.VERIFY)
