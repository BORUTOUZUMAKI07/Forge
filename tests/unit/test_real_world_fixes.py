"""Regression tests for bugs uncovered by probing 20 real public GitHub repos."""

from __future__ import annotations

from pathlib import Path

from forge.context.assembler import ContextAssembler
from forge.context.polyglot import extract_polyglot_facts
from forge.verify.detectors import detect_verification_commands


def test_detector_ignores_non_python_tests_dir_and_finds_testing_dir(tmp_path: Path) -> None:
    # Rust repo with tests/*.rs must NOT detect pytest.
    rust_repo = tmp_path / "rust_app"
    (rust_repo / "tests").mkdir(parents=True)
    (rust_repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    (rust_repo / "tests" / "integration.rs").write_text("#[test]\nfn ok() {}\n", encoding="utf-8")
    rust_cmds = [c.command for c in detect_verification_commands(rust_repo)]
    assert "cargo test" in rust_cmds
    assert not any("pytest" in c for c in rust_cmds)

    # Python repo using `testing/` (like pytest-dev/pluggy) MUST detect pytest.
    py_repo = tmp_path / "py_pluggy_style"
    (py_repo / "testing").mkdir(parents=True)
    (py_repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (py_repo / "testing" / "test_core.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    py_cmds = [c.command for c in detect_verification_commands(py_repo)]
    assert any("pytest" in c for c in py_cmds)


def test_polyglot_matches_dollar_prefixed_identifiers_and_skips_noise() -> None:
    ts_src = (
        "export type $Decode = (x: string, y: number) => boolean;\n"
        "export function run(fn: $Decode): boolean {\n"
        "  return $helper(fn);\n"
        "}\n"
    )
    _, _, edges, refs = extract_polyglot_facts("src/zod_like.ts", ".ts", ts_src)
    ref_names = {r[1] for r in refs}
    assert "$Decode" in ref_names
    assert "$helper" in ref_names
    # Builtin type noise skipped.
    assert "string" not in ref_names
    assert "number" not in ref_names
    assert "boolean" not in ref_names
    assert any(e[2] == "$helper" for e in edges)


def test_context_assembler_strictly_obeys_max_context_chars(tmp_path: Path) -> None:
    for i in range(12):
        (tmp_path / f"mod_{i}.py").write_text(
            f"VAL_{i} = '" + ("x" * 2000) + "'\n", encoding="utf-8"
        )
    bundle = ContextAssembler(max_context_chars=5000).assemble(tmp_path, "Inspect VAL_0 and VAL_1")
    assert bundle.chars_used <= 5000
    assert len(bundle.rendered_text) <= 5000
