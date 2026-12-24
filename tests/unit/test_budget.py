"""Unit tests for the hard budget choke point."""

from __future__ import annotations

import pytest

from forge.errors import BudgetExceededError
from forge.gateway.budget import BudgetGuard, BudgetLimits
from forge.types import ModelResponse


def _limits(**overrides: int | float) -> BudgetLimits:
    defaults: dict[str, int | float] = {
        "max_steps": 5,
        "max_repairs": 2,
        "max_wall_time_seconds": 60,
        "max_tokens_per_run": 1000,
        "max_prompt_tokens": 600,
        "max_completion_tokens": 400,
        "max_cost_usd": 0.0,
    }
    defaults.update(overrides)
    return BudgetLimits(**defaults)  # type: ignore[arg-type]


def test_step_budget_enforced() -> None:
    guard = BudgetGuard("s1", _limits(max_steps=2))
    guard.consume_step()
    guard.consume_step()
    with pytest.raises(BudgetExceededError):
        guard.consume_step()


def test_repair_budget_enforced() -> None:
    guard = BudgetGuard("s1", _limits(max_repairs=1))
    guard.consume_repair()
    with pytest.raises(BudgetExceededError):
        guard.consume_repair()


def test_token_and_prompt_budget_enforced() -> None:
    guard = BudgetGuard("s1", _limits(max_tokens_per_run=500, max_prompt_tokens=300))
    with pytest.raises(BudgetExceededError):
        guard.check_before_model_call(estimated_prompt_tokens=350)

    guard.record_model_response(
        ModelResponse(
            text="ok",
            provider="groq",
            model="m",
            prompt_tokens=200,
            completion_tokens=250,
            total_tokens=450,
        )
    )
    with pytest.raises(BudgetExceededError):
        guard.check_before_model_call(estimated_prompt_tokens=100)


def test_cost_budget_enforced_only_when_nonzero() -> None:
    guard = BudgetGuard("s1", _limits(max_cost_usd=0.01))
    guard.record_model_response(
        ModelResponse(text="ok", provider="openrouter", model="m", total_tokens=10, cost_usd=0.015)
    )
    with pytest.raises(BudgetExceededError):
        guard.check_before_model_call(estimated_prompt_tokens=5)


def test_wall_time_budget_enforced() -> None:
    guard = BudgetGuard("s1", _limits(max_wall_time_seconds=0))
    with pytest.raises(BudgetExceededError):
        guard.check_before_model_call(estimated_prompt_tokens=1)
