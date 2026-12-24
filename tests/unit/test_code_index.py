"""Unit tests for Phase 2 (store/permissions hardening) and Phase 3 (CodeIndex + tools)."""

from __future__ import annotations

from pathlib import Path

import pytest

from forge.config import ForgeConfig
from forge.context.assembler import ContextAssembler
from forge.context.index import CodeIndex
from forge.errors import ConfigError
from forge.safety.permissions import PermissionEngine
from forge.safety.workspace import WorkspaceJail
from forge.store.db import ForgeStore
from forge.store.models import BudgetRecord
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.types import RunMode


def test_forgestore_validates_session_id_on_every_method(tmp_path: Path) -> None:
    bad_ids = ["../escape", "a/b", "a\\b", "", "bad id with spaces"]
    with ForgeStore(tmp_path / "state.db") as store:
        for bad in bad_ids:
            with pytest.raises(ConfigError):
                store.get_session(bad)
            with pytest.raises(ConfigError):
                store.update_session_status(bad, "FAILED")
            with pytest.raises(ConfigError):
                store.record_step(session_id=bad, idx=0, state="INTAKE")
            with pytest.raises(ConfigError):
                store.get_steps(bad)
            with pytest.raises(ConfigError):
                store.get_latest_step(bad)
            with pytest.raises(ConfigError):
                store.record_tool_call(
                    session_id=bad, step_id="s", tool_name="t", args={}, result={}, ok=True
                )
            with pytest.raises(ConfigError):
                store.get_tool_calls(bad)
            with pytest.raises(ConfigError):
                store.record_model_call(
                    session_id=bad,
                    step_id="s",
                    provider="p",
                    model="m",
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    cost_usd=None,
                    latency_ms=10,
                )
            with pytest.raises(ConfigError):
                store.get_model_calls(bad)
            with pytest.raises(ConfigError):
                store.get_budget(bad)
            with pytest.raises(ConfigError):
                store.upsert_budget(
                    BudgetRecord(
                        session_id=bad,
                        steps_used=0,
                        repairs_used=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                        total_tokens=0,
                        wall_time_seconds=0.0,
                        cost_usd=0.0,
                    )
                )
            with pytest.raises(ConfigError):
                store.save_artifact(session_id=bad, kind="cp", content={})
            with pytest.raises(ConfigError):
                store.get_latest_artifact(bad, "cp")
            with pytest.raises(ConfigError):
                store.get_artifacts(bad)
            with pytest.raises(ConfigError):
                store.save_verdict(session_id=bad, status="FAILED", reason="x")
            with pytest.raises(ConfigError):
                store.get_verdict(bad)
            if bad:
                with pytest.raises(ConfigError):
                    store.mark_orphan_sessions_interrupted(exclude_session_id=bad)


def test_permission_engine_respects_custom_forge_dir(tmp_path: Path) -> None:
    engine = PermissionEngine(forge_dir=".myforge")
    assert engine.evaluate("write", ".myforge/state.db").effect == "deny"
    assert engine.evaluate("edit", ".myforge/index.db").effect == "deny"
    assert engine.evaluate("write", ".myforge/todos.json").effect == "allow"
    assert engine.evaluate("read", ".myforge/todos.json").effect == "allow"
    assert engine.evaluate("write", ".forge/state.db").effect == "deny"


def test_code_index_incremental_sync_queries_and_secret_exclusion(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "math_ops.py").write_text(
        '"""Arithmetic helpers."""\n\n'
        "def compute_tax(amount: float, rate: float) -> float:\n"
        '    """Compute sales tax amount."""\n'
        "    return amount * rate\n\n"
        "class Invoice:\n"
        "    def total(self, amount: float) -> float:\n"
        "        return amount + compute_tax(amount, 0.1)\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "caller.py").write_text(
        "from pkg.math_ops import compute_tax\n\n"
        "def checkout(price: float) -> float:\n"
        "    return compute_tax(price, 0.08)\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("SECRET_TOKEN=should_never_be_indexed\n", encoding="utf-8")

    with CodeIndex(tmp_path) as idx:
        first = idx.sync()
        assert first["indexed"] == 2
        assert first["removed"] == 0

        second = idx.sync()
        assert second["indexed"] == 0
        assert second["skipped"] == 2

        defs = idx.find_definition("compute_tax")
        assert len(defs) == 1
        assert defs[0]["path"] == "pkg/math_ops.py"
        assert defs[0]["kind"] == "function"

        callers = idx.find_callers("compute_tax")
        caller_names = {(c["path"], c["caller"]) for c in callers}
        assert ("pkg/math_ops.py", "Invoice.total") in caller_names
        assert ("pkg/caller.py", "checkout") in caller_names

        refs = idx.find_references("compute_tax")
        assert len(refs) >= 2

        hits = idx.semantic_search("sales tax amount")
        assert any(h["path"] == "pkg/math_ops.py" for h in hits)

        # Malformed FTS5 operator syntax must never crash.
        safe_hits = idx.semantic_search('compute_tax AND OR "unclosed')
        assert isinstance(safe_hits, list)

        # Secrets must never enter index.
        secret_hits = idx.semantic_search("should_never_be_indexed")
        assert secret_hits == []

        # Deleting a file cleans stale index rows.
        (tmp_path / "pkg" / "caller.py").unlink()
        third = idx.sync()
        assert third["removed"] == 1
        assert not any(c["path"] == "pkg/caller.py" for c in idx.find_callers("compute_tax"))


def test_index_tools_and_assembler_integration(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        "def calculate_discount(total: float) -> float:\n"
        '    """Apply loyalty discount."""\n'
        "    return total * 0.9\n\n"
        "def apply_billing(total: float) -> float:\n"
        "    return calculate_discount(total)\n",
        encoding="utf-8",
    )
    cfg = ForgeConfig(forge_dir=".custom_forge")
    ctx = ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=cfg,
        mode=RunMode.EDIT,
    )
    reg = build_default_registry(include_web=False)
    for name, args in [
        ("find_definition", {"name": "calculate_discount"}),
        ("find_references", {"name": "calculate_discount"}),
        ("find_callers", {"name": "calculate_discount"}),
        ("semantic_search", {"query": "loyalty discount"}),
    ]:
        res = reg.invoke(name, ctx, args)
        assert res.ok, f"{name} failed: {res.error}"
        assert res.data and res.data["count"] >= 1

    assembler = ContextAssembler(forge_dir=".custom_forge")
    bundle = assembler.assemble(tmp_path, "fix calculate_discount loyalty calculation")
    assert any(item.kind == "index" for item in bundle.items)
