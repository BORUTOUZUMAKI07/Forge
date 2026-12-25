"""Deterministic offline scripted gateway for CI verification of the eval harness.

This module exercises Forge's REAL agent loop (context assembly, state machine,
patch application, verification runner, verdict persistence) with ZERO network
calls or API keys. Its reports are explicitly tagged `mode="offline_scripted"`
and must NEVER be cited as live LLM benchmark pass rates.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from forge.config import ForgeConfig
from forge.eval.runner import EvalTask
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway
from forge.types import Message, ModelResponse

_TOY_FAIL_FIX_PATCH = "\n".join(
    [
        "--- a/calculator.py",
        "+++ b/calculator.py",
        "@@ -3,7 +3,7 @@",
        " ",
        " def add(a: int, b: int) -> int:",
        "     # Intentional bug: subtracts instead of adding.",
        "-    return a - b",
        "+    return a + b",
        " ",
        " ",
        " def multiply(a: int, b: int) -> int:",
        "",
    ]
)


class _OfflineScriptedProvider(ModelProvider):
    name = "offline_scripted"
    default_model = "scripted-replay"
    fast_model = "scripted-replay"

    def __init__(self, task: EvalTask) -> None:
        super().__init__()
        self._task = task
        self._calls = 0

    def is_configured(self) -> bool:
        return True

    def _next_payload(self) -> str:
        self._calls += 1
        if self._calls == 1:
            return json.dumps(
                {
                    "plan": [
                        "Inspect repository",
                        "Apply minimal fix if needed",
                        "Run verification",
                    ],
                    "summary": f"Offline scripted replay for {self._task.id}",
                }
            )
        if (
            self._task.repo_fixture.replace("\\", "/").endswith("toy_repo_fail")
            and self._task.expected_verdict == "VERIFIED_PASS"
            and self._calls == 2
        ):
            return json.dumps(
                {
                    "action": "apply_patch",
                    "unified_diff": _TOY_FAIL_FIX_PATCH,
                    "summary": "Apply known offline fix to calculator.py",
                }
            )
        return json.dumps(
            {
                "action": "verify",
                "summary": "Run deterministic verification checks",
            }
        )

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        del messages, model, temperature, max_tokens, timeout_seconds
        text = self._next_payload()
        return ModelResponse(
            text=text,
            provider=self.name,
            model=self.default_model,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost_usd=None,
            latency_ms=0,
            tokens_estimated=True,
        )


def build_offline_gateway(task: EvalTask, config: ForgeConfig) -> ModelGateway:
    """Create a deterministic offline `ModelGateway` for CI evaluation of one task."""
    del config
    return ModelGateway(
        {"offline_scripted": _OfflineScriptedProvider(task)},
        provider_order=("offline_scripted",),
        max_retries=0,
        sleep_fn=lambda _: None,
    )
