"""Regression tests for bugs uncovered by real public repo probes and live OSS runs."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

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


def test_detector_polyglot_ecosystems_and_no_false_pytest_on_cpp(tmp_path: Path) -> None:
    # C++ repo (like nlohmann/json) with CMakeLists.txt and helper .py under tests/ must NOT detect pytest.
    cpp_repo = tmp_path / "cpp_app"
    (cpp_repo / "tests" / "abi").mkdir(parents=True)
    (cpp_repo / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n", encoding="utf-8"
    )
    (cpp_repo / "tests" / "abi" / "check.py").write_text("print('helper')\n", encoding="utf-8")
    cpp_cmds = [c.command for c in detect_verification_commands(cpp_repo)]
    assert "ctest --output-on-failure" in cpp_cmds
    assert not any("pytest" in c for c in cpp_cmds)

    # Java (Gradle wrapper), Maven, Ruby, PHP, .NET, Swift, Elixir.
    gradle_repo = tmp_path / "java_gradle"
    gradle_repo.mkdir()
    (gradle_repo / "build.gradle.kts").write_text("", encoding="utf-8")
    (gradle_repo / "gradlew").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(gradle_repo)] == ["./gradlew test"]

    mvn_repo = tmp_path / "java_mvn"
    mvn_repo.mkdir()
    (mvn_repo / "pom.xml").write_text("<project/>", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(mvn_repo)] == ["mvn test"]

    ruby_repo = tmp_path / "ruby_app"
    (ruby_repo / "spec").mkdir(parents=True)
    (ruby_repo / "Gemfile").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(ruby_repo)] == ["bundle exec rspec"]

    php_repo = tmp_path / "php_app"
    php_repo.mkdir()
    (php_repo / "composer.json").write_text("{}", encoding="utf-8")
    (php_repo / "phpunit.xml.dist").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(php_repo)] == ["vendor/bin/phpunit"]

    dotnet_repo = tmp_path / "dotnet_app"
    dotnet_repo.mkdir()
    (dotnet_repo / "App.sln").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(dotnet_repo)] == ["dotnet test"]

    swift_repo = tmp_path / "swift_app"
    swift_repo.mkdir()
    (swift_repo / "Package.swift").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(swift_repo)] == ["swift test"]

    elixir_repo = tmp_path / "elixir_app"
    elixir_repo.mkdir()
    (elixir_repo / "mix.exs").write_text("", encoding="utf-8")
    assert [c.command for c in detect_verification_commands(elixir_repo)] == ["mix test"]


def test_index_covers_multi_language_sources_and_skips_cold_delete(tmp_path: Path) -> None:
    from forge.context.index import CodeIndex

    (tmp_path / "Demo.java").write_text("public class DemoService {\n}\n", encoding="utf-8")
    (tmp_path / "widget.rb").write_text(
        "class Widget\n  def render\n  end\nend\n", encoding="utf-8"
    )
    (tmp_path / "Mod.ex").write_text(
        "defmodule MyApp.Router do\n  def call(x), do: x\nend\n", encoding="utf-8"
    )
    (tmp_path / "Prog.cs").write_text("public class Runner {}\n", encoding="utf-8")
    (tmp_path / "Cli.swift").write_text("public struct Parser {}\n", encoding="utf-8")
    (tmp_path / "Client.php").write_text("class HttpClient {}\n", encoding="utf-8")

    with CodeIndex(tmp_path) as idx:
        sync = idx.sync()
        assert sync["indexed"] == 6
        names = {str(r[0]) for r in idx._conn.execute("SELECT name FROM symbols").fetchall()}
        assert {
            "DemoService",
            "Widget",
            "render",
            "MyApp.Router",
            "call",
            "Runner",
            "Parser",
            "HttpClient",
        } <= names
        # Incremental update + delete still works cleanly after cold-sync delete skip.
        (tmp_path / "Demo.java").unlink()
        sync2 = idx.sync()
        assert sync2["removed"] == 1
        assert idx.find_definition("DemoService") == []


def test_polyglot_13_languages_imports_edges_scopes_and_comment_stripping() -> None:
    java_src = (
        "import java.util.List;\n"
        "// class FakeComment {}\n"
        "public class OrderService {\n"
        "  public int processOrder(int id) {\n"
        "    return helperCall(id);\n"
        "  }\n"
        "}\n"
    )
    syms, imps, edges, refs = extract_polyglot_facts("OrderService.java", ".java", java_src)
    sym_names = {s[1] for s in syms}
    assert "OrderService" in sym_names
    assert "processOrder" in sym_names
    assert "FakeComment" not in sym_names
    assert any(i[1] == "java.util.List" for i in imps)
    assert any(e[1] == "OrderService.processOrder" and e[2] == "helperCall" for e in edges)
    assert any(r[1] == "helperCall" for r in refs)

    rb_src = (
        "require 'json'\n"
        "# def fake_comment\n"
        "class Worker\n"
        "  def run_job(item)\n"
        "    dispatch_item(item)\n"
        "  end\n"
        "end\n"
    )
    rsyms, rimps, redges, _ = extract_polyglot_facts("worker.rb", ".rb", rb_src)
    assert {s[1] for s in rsyms} == {"Worker", "run_job"}
    run_sym = next(s for s in rsyms if s[1] == "run_job")
    assert run_sym[5] == 6  # end_line closed on `end`
    assert any(i[1] == "json" for i in rimps)
    assert any(e[1] == "Worker.run_job" and e[2] == "dispatch_item" for e in redges)

    ex_src = (
        "alias MyApp.Repo\n"
        "# def fake_ex\n"
        "defmodule MyApp.Handler do\n"
        "  def handle(req) do\n"
        "    process_req(req)\n"
        "  end\n"
        "end\n"
    )
    esyms, eimps, eedges, _ = extract_polyglot_facts("handler.ex", ".ex", ex_src)
    assert "MyApp.Handler" in {s[1] for s in esyms}
    assert "handle" in {s[1] for s in esyms}
    assert "fake_ex" not in {s[1] for s in esyms}
    assert any(i[1] == "MyApp.Repo" for i in eimps)
    assert any(e[2] == "process_req" for e in eedges)

    cpp_src = (
        '#include "widget.hpp"\n'
        "/* class FakeCpp {} */\n"
        "class Widget {\n"
        "  void draw(int x) {\n"
        "    renderFrame(x);\n"
        "  }\n"
        "};\n"
    )
    csyms, cimps, cedges, _ = extract_polyglot_facts("widget.cpp", ".cpp", cpp_src)
    assert "Widget" in {s[1] for s in csyms}
    assert "FakeCpp" not in {s[1] for s in csyms}
    assert any(i[1] == "widget.hpp" for i in cimps)
    assert any(e[2] == "renderFrame" for e in cedges)


def test_code_index_filters_python_noise_and_caps_refs_per_file(tmp_path: Path) -> None:
    from forge.context.index import CodeIndex

    lines = ["class Svc:", "    def run(self, cls, x, target_fn):"]
    # Same-line repeated calls + noise builtins + >30 distinct real refs.
    lines.append("        y = str(int(len(x))) + target_fn(self) + target_fn(cls)")
    for i in range(40):
        lines.append(f"        res_{i} = worker_{i}(target_fn)")
    (tmp_path / "heavy.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with CodeIndex(tmp_path, max_refs_per_file=20) as idx:
        idx.sync()
        ref_rows = idx._conn.execute("SELECT name, line FROM refs").fetchall()
        ref_names = {str(r[0]) for r in ref_rows}
        # Noise builtins and single-char identifiers excluded.
        assert not (ref_names & {"self", "cls", "str", "int", "len", "x", "y"})
        # Per-file ref cap strictly respected.
        assert len(ref_rows) == 20
        # Real same-line duplicate deduplicated.
        line3 = [str(r[0]) for r in ref_rows if int(r[1]) == 3]
        assert line3.count("target_fn") == 1


def test_hybrid_lsp_registry_covers_all_13_languages_and_pools_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge.lsp.client import DEFAULT_LSP_SERVERS, LANGUAGE_IDS
    from forge.lsp.manager import LSPManager

    expected_suffixes = {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".php",
        ".swift",
        ".rb",
        ".ex",
        ".exs",
    }
    assert expected_suffixes <= set(LANGUAGE_IDS)
    assert expected_suffixes <= set(DEFAULT_LSP_SERVERS)

    # Verify LSPManager pools one client per server binary across .ts and .js.
    started: list[list[str]] = []

    class _FakeClient:
        def __init__(self, cmd: list[str], *, root_path: Path) -> None:
            del root_path
            self.command = cmd
            self.diagnostics: dict[str, list[dict[str, object]]] = {}

        @staticmethod
        def detect_server_for_suffix(
            suffix: str, *, repo_root: Path | None = None
        ) -> list[str] | None:
            del repo_root
            return ["ts-ls", "--stdio"] if suffix in {".ts", ".js"} else None

        def start(self) -> dict[str, object]:
            started.append(self.command)
            return {}

        def close(self) -> None:
            return

    monkeypatch.setattr("forge.lsp.manager.LSPClient", _FakeClient)

    mgr = LSPManager(tmp_path)
    try:
        c_ts = mgr._get_or_start(".ts")
        c_js = mgr._get_or_start(".js")
        assert c_ts is not None and c_ts is c_js
        assert len(started) == 1
        assert mgr._get_or_start(".java") is None
        assert ".java" in mgr._unavailable_suffixes
    finally:
        mgr.close()


def test_hybrid_symbols_and_outline_work_for_non_python_without_lsp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge.context.repo_map import build_repo_map
    from forge.context.symbols import build_symbol_outline
    from forge.lsp.client import LSPClient, get_symbols_with_fallback
    from forge.lsp.manager import LSPManager

    monkeypatch.setattr(LSPClient, "detect_server_for_suffix", staticmethod(lambda *_a, **_k: None))

    (tmp_path / "Order.java").write_text(
        "import java.util.List;\npublic class Order {\n  public void save() { persist(); }\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    (tmp_path / "app.ex").write_text(
        "defmodule App do\n  def run(), do: :ok\nend\n", encoding="utf-8"
    )
    (tmp_path / "mix.exs").write_text("", encoding="utf-8")
    (tmp_path / "main.swift").write_text("public struct Cli {}\n", encoding="utf-8")
    (tmp_path / "Package.swift").write_text("", encoding="utf-8")

    fb = get_symbols_with_fallback(tmp_path, "Order.java")
    assert fb["engine"] == "lexical_degraded"
    assert fb["language"] == "java"
    assert "java.util.List" in fb["imports"]
    assert fb["call_count"] >= 1
    assert {"Order", "save"} <= {s["name"] for s in fb["symbols"]}

    mgr = LSPManager(tmp_path)
    try:
        sym = mgr.get_symbols("app.ex")
        assert sym["engine"] == "lexical_degraded"
        assert {"App", "run"} <= {s["name"] for s in sym["symbols"]}
    finally:
        mgr.close()

    outline = build_symbol_outline(tmp_path, ["Order.java", "app.ex", "main.swift"])
    assert "Order.java" in outline
    assert "app.ex" in outline
    assert "main.swift" in outline

    rmap = build_repo_map(tmp_path)
    assert {"Java", "Elixir", "Swift"} <= set(rmap.languages)
    assert {"pom.xml", "mix.exs", "Package.swift"} <= set(rmap.key_configs)
