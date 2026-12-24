"""Regression tests for repair JSON parsing robustness discovered in live eval."""

from __future__ import annotations

import pytest

from forge.agent.prompts import parse_agent_action
from forge.agent.repair import generate_repair
from forge.context.compaction import ConversationState
from forge.types import ModelResponse


def _response(text: str) -> ModelResponse:
    return ModelResponse(text=text, provider="fake", model="fake-model")


class _SequenceGateway:
    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.calls = 0

    def complete_stream(self, messages, *, on_delta=None, **kwargs) -> ModelResponse:
        self.calls += 1
        return _response(self.texts.pop(0))

    def complete(self, messages, **kwargs) -> ModelResponse:
        self.calls += 1
        return _response(self.texts.pop(0))


def test_parse_agent_action_recovers_raw_newlines_inside_json_string() -> None:
    # Models frequently emit literal newlines inside "unified_diff" instead of \n escapes.
    raw = """{
  "action": "apply_patch",
  "summary": "Fix clamp",
  "unified_diff": "--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,3 @@
 def add(a, b):
+    return a + b
"
}"""
    action = parse_agent_action(raw)
    assert action.action == "apply_patch"
    assert action.unified_diff is not None
    assert "+++ b/calculator.py" in action.unified_diff
    assert "+    return a + b" in action.unified_diff


def test_parse_agent_action_keeps_strict_validation() -> None:
    with pytest.raises(ValueError, match="Disallowed or unknown action"):
        parse_agent_action('{"action": "verify"}', allowed_actions=frozenset({"apply_patch"}))
    with pytest.raises(ValueError, match="Ambiguous action payload"):
        parse_agent_action('{"unified_diff": "x", "plan": ["y"]}')


def test_generate_repair_accepts_verify_action() -> None:
    gw = _SequenceGateway(['{"action": "verify", "summary": "already fixed"}'])
    state = ConversationState(task="fix", latest_error="FAILED")
    action, _ = generate_repair(
        gw,
        state=state,
        diff_summary="",
        context_text="",
        history_entries=[],
        on_delta=lambda _: None,
    )
    assert action.action == "verify"
    assert gw.calls == 1


def test_generate_repair_recovers_once_after_invalid_json() -> None:
    broken = (
        '{"action": "apply_patch", "unified_diff": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n'
    )
    valid = '{"action": "apply_patch", "summary": "retry", "unified_diff": "--- a/x.py\\n+++ b/x.py\\n@@ -1 +1 @@\\n-a\\n+b\\n"}'
    gw = _SequenceGateway([broken, valid])
    state = ConversationState(task="fix", latest_error="FAILED")
    action, _ = generate_repair(
        gw,
        state=state,
        diff_summary="",
        context_text="",
        history_entries=[],
        on_delta=lambda _: None,
    )
    assert action.action == "apply_patch"
    assert gw.calls == 2


def test_generate_repair_honestly_fails_when_retry_also_invalid() -> None:
    gw = _SequenceGateway(["not json at all", "still not json"])
    state = ConversationState(task="fix", latest_error="FAILED")
    action, _ = generate_repair(
        gw,
        state=state,
        diff_summary="",
        context_text="",
        history_entries=[],
        on_delta=lambda _: None,
    )
    assert action.action == "fail"
    assert "Repair response parse failed" in action.summary
    assert gw.calls == 2
