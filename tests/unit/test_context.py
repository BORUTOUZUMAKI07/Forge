"""Unit tests for context compaction and evidence ranking invariants."""

from __future__ import annotations

from forge.context.compaction import ConversationState, compact_history
from forge.context.ranking import (
    PRIORITY_ERROR,
    PRIORITY_SEARCH,
    PRIORITY_TASK,
    EvidenceItem,
    rank_evidence,
)


def test_compaction_preserves_invariants() -> None:
    state = ConversationState(
        task="Fix add() in calculator.py",
        constraints=["minimal diff", "workspace jail"],
        chosen_plan=["Inspect calculator.py", "Patch add()"],
        files_changed=["calculator.py"],
        commands_run=["pytest -q"],
        latest_error="AssertionError: -1 != 5",
        verification_status="FAILED",
    )
    entries = [f"OLD EVENT {i}: " + ("x" * 200) for i in range(15)]
    entries.append("RECENT EVENT: inspected test_calculator.py")

    out = compact_history(state, entries, max_chars=2500, keep_recent=2)
    assert "Fix add() in calculator.py" in out
    assert "minimal diff" in out
    assert "Patch add()" in out
    assert "calculator.py" in out
    assert "pytest -q" in out
    assert "AssertionError: -1 != 5" in out
    assert "FAILED" in out
    assert "older events compacted" in out
    assert "RECENT EVENT" in out


def test_rank_evidence_respects_priority_tier() -> None:
    items = [
        EvidenceItem(kind="search", source="s", content="a", priority=PRIORITY_SEARCH, recency=999),
        EvidenceItem(kind="error", source="e", content="b", priority=PRIORITY_ERROR, recency=50),
        EvidenceItem(kind="task", source="t", content="c", priority=PRIORITY_TASK, recency=1),
    ]
    ranked = rank_evidence(items)
    assert [i.kind for i in ranked] == ["task", "error", "search"]


def test_context_assembler_enforces_max_prompt_tokens(tmp_path: object) -> None:
    from pathlib import Path

    from forge.context.assembler import ContextAssembler

    root = Path(str(tmp_path))
    (root / "big.py").write_text("x = 1\n" * 4000, encoding="utf-8")
    assembler = ContextAssembler(max_context_chars=200_000, max_prompt_tokens=600)
    bundle = assembler.assemble(root, "Inspect big.py")
    assert bundle.truncated is True
    assert bundle.chars_used <= 600 * 4
