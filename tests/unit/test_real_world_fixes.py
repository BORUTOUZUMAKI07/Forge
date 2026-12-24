"""Regression tests for bugs uncovered by real public repo probes and live OSS runs."""

from __future__ import annotations

import os
from pathlib import Path

import httpx

from forge.context.assembler import ContextAssembler
from forge.context.polyglot import extract_polyglot_facts
from forge.gateway.cooldown import ProviderCooldown
from forge.gateway.groq import GroqProvider
from forge.gateway.router import ModelGateway
from forge.tools.shell import build_sanitized_env
from forge.types import Message
from forge.verify.detectors import detect_verification_commands
from forge.verify.runner import _executable_exists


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


def test_build_sanitized_env_and_verifier_prefer_target_repo_venv(tmp_path: Path) -> None:
    bin_name = "Scripts" if os.name == "nt" else "bin"
    venv_dir = tmp_path / ".venv"
    bin_dir = venv_dir / bin_name
    bin_dir.mkdir(parents=True)
    exe_name = "fake_tool.exe" if os.name == "nt" else "fake_tool"
    fake_exe = bin_dir / exe_name
    fake_exe.write_text("", encoding="utf-8")
    if os.name != "nt":
        fake_exe.chmod(0o755)

    env = build_sanitized_env(cwd=tmp_path)
    parts = env["PATH"].split(os.pathsep)
    assert parts[0] == str(bin_dir)
    assert env["VIRTUAL_ENV"] == str(venv_dir)
    assert _executable_exists("fake_tool --version", cwd=tmp_path)


def test_router_skips_retry_on_long_retry_after_and_compacts_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        long_json = '{\n  "error": {\n    "message": "' + ("quota exhausted " * 30) + '"\n  }\n}'
        return httpx.Response(
            429,
            headers={"Retry-After": "59076"},
            text=long_json,
            request=request,
        )

    groq = GroqProvider(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    cooldown = ProviderCooldown()
    gw = ModelGateway(
        {"groq": groq},
        provider_order=("groq",),
        max_retries=2,
        sleep_fn=lambda _: None,
        cooldown=cooldown,
    )
    try:
        gw.complete([Message(role="user", content="hi")])
    except Exception as exc:
        msg = str(exc)
        assert "\n" not in msg
        assert len(msg) < 420
    else:
        raise AssertionError("Expected ProviderError")
    assert calls == 1  # skipped retry immediately on >60s Retry-After / quota
    assert cooldown.remaining("groq") > 120.0


def test_python_ast_helpers_suppress_syntax_warnings(tmp_path: Path) -> None:
    import warnings

    from forge.agent.refactor_guard import check_python_syntax
    from forge.context.index import CodeIndex
    from forge.context.symbols import extract_python_symbols

    # Mirrors psf/black invalid-escape test fixtures that previously spammed stderr.
    src = 'def demo():\n    return "\\ "\n'
    (tmp_path / "fixture.py").write_text(src, encoding="utf-8")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        parsed = extract_python_symbols(src, rel_path="fixture.py")
        assert parsed.symbols[0].name == "demo"
        assert check_python_syntax(tmp_path, ["fixture.py"]) == []
        with CodeIndex(tmp_path) as idx:
            idx.sync()

    assert not [w for w in caught if issubclass(w.category, SyntaxWarning)]
