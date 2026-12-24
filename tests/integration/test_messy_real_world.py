"""Integration tests simulating messy real-world polyglot monorepos and refactor guards."""

from __future__ import annotations

from pathlib import Path

from forge.agent.executor import ActionExecutor
from forge.agent.refactor_guard import check_python_syntax, find_signature_impact
from forge.agent.rollback import RollbackManager
from forge.config import ForgeConfig
from forge.context.index import CodeIndex
from forge.context.polyglot import extract_polyglot_facts, strip_comments_and_strings
from forge.safety.workspace import WorkspaceJail
from forge.store.audit import AuditLog
from forge.store.db import ForgeStore
from forge.tools.base import ToolContext
from forge.tools.registry import build_default_registry
from forge.types import AgentAction, RunMode


def test_polyglot_strip_comments_and_extract_scoped_calls() -> None:
    ts_src = (
        "import { calcTax } from './tax';\n"
        "// fakeCommentCall()\n"
        'const label = "fakeStringCall()";\n'
        "export class Checkout {\n"
        "  async submit(amount: number) {\n"
        "    return calcTax(amount);\n"
        "  }\n"
        "}\n"
    )
    stripped = strip_comments_and_strings(ts_src)
    assert "fakeCommentCall" not in stripped
    assert "fakeStringCall" not in stripped

    syms, imps, edges, refs = extract_polyglot_facts("web/checkout.ts", ".ts", ts_src)
    assert any(s[2] == "Checkout" and s[5] > s[4] for s in syms)
    assert any(s[2] == "Checkout.submit" and s[3] == "method" for s in syms)
    assert any(i[1] == "./tax" for i in imps)
    callees = {e[2] for e in edges}
    assert "calcTax" in callees
    assert "fakeCommentCall" not in callees
    assert "fakeStringCall" not in callees
    assert any(e[1] == "Checkout.submit" and e[2] == "calcTax" for e in edges)
    assert any(r[1] == "calcTax" for r in refs)


def test_messy_polyglot_monorepo_index_and_secret_hygiene(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("dist_gen/\n*.tmp\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOP_SECRET=never_index_this\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "dep.js").write_text(
        "function ignoredDep() {}\n", encoding="utf-8"
    )
    (tmp_path / "dist_gen").mkdir()
    (tmp_path / "dist_gen" / "gen.ts").write_text(
        "export function ignoredGen() {}\n", encoding="utf-8"
    )
    (tmp_path / "logo.bin").write_bytes(b"\x00\x01\x02binary")

    (tmp_path / "svc.go").write_text(
        'package main\n\nimport (\n    "fmt"\n)\n\n'
        "type Handler struct{}\n\n"
        "func (h *Handler) Serve() {\n"
        '    fmt.Println("hi 🚀")\n'
        "    computeFee()\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "engine.rs").write_text(
        "use std::collections::HashMap;\n\n"
        "pub struct Engine {}\n\n"
        "pub fn run_engine() {\n"
        "    computeFee();\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "pricing.py").write_text(
        "def compute_discount(amount: float) -> float:\n    return amount * 0.1\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from pricing import compute_discount\n\n"
        "def checkout(total: float) -> float:\n"
        "    return total - compute_discount(total)\n",
        encoding="utf-8",
    )

    with CodeIndex(tmp_path) as idx:
        stats = idx.sync()
        assert stats["indexed"] == 4
        # Cross-language call graph works across Go and Rust in pure Python!
        callers = idx.find_callers("computeFee")
        caller_files = {c["path"] for c in callers}
        assert caller_files == {"svc.go", "engine.rs"}
        # Python AST call graph works too.
        py_callers = idx.find_callers("compute_discount")
        assert any(c["path"] == "api.py" and c["caller"] == "checkout" for c in py_callers)
        # Ignored/secret/binary files never appear.
        assert idx.find_definition("ignoredDep") == []
        assert idx.find_definition("ignoredGen") == []
        assert idx.semantic_search("never_index_this") == []
        # Weird FTS5 operators + unicode never crash.
        assert isinstance(idx.semantic_search('Serve AND OR "unterminated 🚀'), list)


def test_refactor_guard_catches_syntax_error_and_reports_caller_impact(tmp_path: Path) -> None:
    (tmp_path / "pricing.py").write_text(
        "def compute_discount(amount: float) -> float:\n    return amount * 0.1\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from pricing import compute_discount\n\n"
        "def checkout(total: float) -> float:\n"
        "    return total - compute_discount(total)\n",
        encoding="utf-8",
    )

    sig_diff = (
        "--- a/pricing.py\n+++ b/pricing.py\n@@ -1,2 +1,2 @@\n"
        "-def compute_discount(amount: float) -> float:\n"
        "+def compute_discount(amount: float, rate: float = 0.1) -> float:\n"
        "     return amount * 0.1\n"
    )
    warnings = find_signature_impact(tmp_path, sig_diff)
    assert warnings
    assert "api.py:4" in warnings[0]
    assert "checkout" in warnings[0]

    # ActionExecutor catches broken Python syntax immediately BEFORE invoking pytest.
    bad_diff = (
        "--- a/pricing.py\n+++ b/pricing.py\n@@ -1,2 +1,2 @@\n"
        " def compute_discount(amount: float) -> float:\n"
        "-    return amount * 0.1\n"
        "+    return (amount * 0.1\n"
    )
    forge_dir = tmp_path / ".forge"
    with ForgeStore(forge_dir / "state.db") as store:
        sess = store.create_session(repo_root=str(tmp_path), task="t", mode="auto")
        audit = AuditLog(trace_dir=forge_dir / "traces", session_id=sess.id, store=store)
        jail = WorkspaceJail(tmp_path)
        rb = RollbackManager(jail, backup_root=forge_dir / "snapshots")
        executor = ActionExecutor(
            registry=build_default_registry(include_web=False),
            rollback=rb,
            audit=audit,
            on_tool=lambda *_: None,
            on_checkpoint=lambda: None,
        )
        history: list[str] = []
        outcome = executor.execute(
            step_id="s1",
            action=AgentAction(action="apply_patch", summary="broken", unified_diff=bad_diff),
            tool_ctx=ToolContext(jail=jail, config=ForgeConfig(), mode=RunMode.AUTO),
            mode=RunMode.AUTO,
            touched_files=[],
            commands_run=[],
            history_entries=history,
        )
        assert outcome.proceed_to_verify is False
        assert outcome.kind == "ERROR"
        assert "SYNTAX CHECK FAILED" in outcome.error
        assert check_python_syntax(tmp_path, ["pricing.py"])
        # Byte-exact rollback restores valid original file.
        restored = rb.rollback()
        assert restored == ["pricing.py"]
        assert check_python_syntax(tmp_path, ["pricing.py"]) == []
        rb.cleanup()
