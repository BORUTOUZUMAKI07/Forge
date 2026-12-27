"""Focused regression tests for the full line-by-line principal engineer audit fixes."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from forge.context.embeddings import LocalEmbeddingStore
from forge.context.treesitter import extract_treesitter_facts
from forge.errors import ProviderError, is_provider_unavailable
from forge.gateway.base import ModelProvider
from forge.gateway.router import ModelGateway, _aggregate_error_kind
from forge.safety.permissions import PermissionEngine
from forge.safety.policy import CommandClass, classify_command
from forge.store.db import SCHEMA_VERSION, ForgeStore
from forge.tools.git_tools import _filter_sensitive_diff, _unquote_git_path
from forge.types import Message, ModelResponse
from forge.web.fs_utils import update_local_env
from forge.web.git_ops import apply_single_hunk
from forge.web.ide_ops import _is_loopback_ollama_url
from forge.web.server import ForgeWebServer


def test_treesitter_concurrent_parsing_and_char_col() -> None:
    pytest.importorskip("tree_sitter")
    code = "const café = 1; const target = foo(café);\n"

    def _run(_i: int) -> list[tuple[str, str, int, int]]:
        res = extract_treesitter_facts("demo.ts", ".ts", code)
        assert res is not None
        return res[3]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run, range(24)))

    assert all(r for r in results)
    # In Python char offsets, `target` starts at index 22 (not UTF-8 byte offset 23).
    target_refs = [r for r in results[0] if r[1] == "target"]
    assert target_refs
    assert target_refs[0][3] == code.index("target")


def test_provider_unavailable_distinguishes_permanent_errors() -> None:
    assert not is_provider_unavailable(ProviderError("bad key", error_kind="auth", status_code=401))
    assert not is_provider_unavailable(
        ProviderError("All configured providers failed: 401", error_kind="auth", status_code=401)
    )
    assert not is_provider_unavailable(ProviderError("forbidden", status_code=403))
    assert not is_provider_unavailable(
        ProviderError("too big", error_kind="request_too_large", status_code=413)
    )
    assert not is_provider_unavailable(ProviderError("bad request", status_code=400))
    assert is_provider_unavailable(
        ProviderError("rate limited", error_kind="rate_limit", status_code=429)
    )
    assert is_provider_unavailable(ProviderError("server err", status_code=503))
    assert _aggregate_error_kind([("auth", 401, False), ("http_error", 400, False)]) == (
        "auth",
        401,
    )
    assert _aggregate_error_kind([("auth", 401, False), ("rate_limit", 429, True)]) == (
        "provider_unavailable",
        None,
    )


class _AuthFailProvider(ModelProvider):
    name = "openai"
    default_model = "gpt-test"

    def is_configured(self) -> bool:
        return True

    def complete(
        self,
        messages: Any,
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4000,
        timeout_seconds: float = 60.0,
    ) -> ModelResponse:
        del messages, model, temperature, max_tokens, timeout_seconds
        raise ProviderError(
            "invalid api key", provider=self.name, status_code=401, error_kind="auth"
        )


def test_gateway_preserves_non_availability_error_kind() -> None:
    gw = ModelGateway({"openai": _AuthFailProvider()}, provider_order=("openai",))
    with pytest.raises(ProviderError) as exc_info:
        gw.complete([Message(role="user", content="hi")])
    assert exc_info.value.error_kind == "auth"
    assert exc_info.value.status_code == 401
    assert not is_provider_unavailable(exc_info.value)


def test_embeddings_truncated_walk_does_not_delete_existing_rows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for i in range(6):
        (repo / f"m{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")

    db_path = tmp_path / "emb.db"
    store = LocalEmbeddingStore(db_path)
    try:
        r1 = store.index_repo_incremental(repo, ignored_dirs=frozenset(), max_files=20)
        assert r1["indexed"] == 6
        # Second pass with max_files=2 must NOT delete the other 4 valid files.
        r2 = store.index_repo_incremental(repo, ignored_dirs=frozenset(), max_files=2)
        assert r2["removed"] == 0
        row = store._conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
        assert int(row[0]) == 6
    finally:
        store.close()


def test_loopback_ollama_url_strict_hostname_check() -> None:
    assert _is_loopback_ollama_url("http://127.0.0.1:11434")
    assert _is_loopback_ollama_url("http://localhost:11434/api/tags")
    assert _is_loopback_ollama_url("http://[::1]:11434")
    assert not _is_loopback_ollama_url("http://127.0.0.1.attacker.com:11434")
    assert not _is_loopback_ollama_url("http://localhost.evil.test:11434")
    assert not _is_loopback_ollama_url("https://example.com:11434")
    assert not _is_loopback_ollama_url("file:///etc/passwd")


def test_apply_single_hunk_rejects_sensitive_and_protected_targets(tmp_path: Path) -> None:
    env_patch = "--- a/.env\n+++ b/.env\n@@ -1 +1 @@\n-A=1\n+A=2\n"
    res = apply_single_hunk(tmp_path, patch_text=env_patch, reverse=False)
    assert res["ok"] is False
    assert "sensitive" in res["error"].lower() or "protected" in res["error"].lower()

    git_patch = "--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a=1\n+a=2\n"
    res2 = apply_single_hunk(tmp_path, patch_text=git_patch, reverse=False)
    assert res2["ok"] is False


def test_policy_allows_git_diff_uppercase_C_and_subdir_env_example(tmp_path: Path) -> None:
    cls, _reason = classify_command("git diff -C HEAD~1")
    assert cls == CommandClass.SAFE

    cls_bad, _ = classify_command("git -c core.pager=sh status")
    assert cls_bad != CommandClass.SAFE

    perms = PermissionEngine()
    decision = perms.evaluate("read", "pkg/.env.example")
    assert decision.effect == "allow"


def test_update_local_env_validates_values(tmp_path: Path) -> None:
    r_bad_mode = update_local_env(tmp_path, {"FORGE_MODE": "yolo"})
    assert r_bad_mode["ok"] is False and "FORGE_MODE" in r_bad_mode["error"]

    r_bad_url = update_local_env(tmp_path, {"OLLAMA_BASE_URL": "file:///etc/passwd"})
    assert r_bad_url["ok"] is False and "OLLAMA_BASE_URL" in r_bad_url["error"]

    r_bad_prov = update_local_env(tmp_path, {"PROVIDER_ORDER": "groq,bogus"})
    assert r_bad_prov["ok"] is False and "PROVIDER_ORDER" in r_bad_prov["error"]

    res = update_local_env(
        tmp_path,
        {"FORGE_MODE": "edit", "OLLAMA_BASE_URL": "http://127.0.0.1:11434"},
    )
    assert res["ok"] is True
    assert set(res["updated_keys"]) == {"FORGE_MODE", "OLLAMA_BASE_URL"}


def test_web_routes_validate_input_types_and_parallel_cancel(tmp_path: Path) -> None:
    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:

        def _post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{srv.base_url}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Forge-Token": srv.token,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        code, data = _post("/api/run", {"task": "hi", "context_refs": "not-a-list"})
        assert code == 400 and "context_refs" in data.get("error", "")

        code, data = _post("/api/settings", {"values": ["bad"]})
        assert code == 400 and "values" in data.get("error", "")

        code, data = _post("/api/parallel/cancel", {})
        assert code == 200 and data.get("ok") is True
    finally:
        srv.shutdown()
        t.join(timeout=3.0)


def test_state_store_rejects_future_schema_version(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION + 5),),
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="newer than supported"):
        ForgeStore(db_path)


def test_git_tools_unquote_and_filter_sensitive_diff() -> None:
    assert _unquote_git_path('"dir name/file.py"') == "dir name/file.py"
    assert _unquote_git_path("plain/path.py") == "plain/path.py"

    raw_diff = (
        'diff --git "a/my dir/ok.py" "b/my dir/ok.py"\n'
        "+++ b/my dir/ok.py\n"
        "+x = 1\n"
        "diff --git a/.env b/.env\n"
        "+++ b/.env\n"
        "+SECRET=supersecret\n"
    )
    filtered = _filter_sensitive_diff(raw_diff)
    assert "ok.py" in filtered
    assert "supersecret" not in filtered
    assert ".env" not in filtered


def test_workbench_inline_complete_caches_and_invalidates_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge.web.state import WorkbenchState

    built: list[Any] = []

    class _DummyGW:
        def __init__(self) -> None:
            self.closed = False

        def configured_providers(self) -> list[str]:
            return []

        def close(self) -> None:
            self.closed = True

    def _fake_build(_cfg: Any) -> _DummyGW:
        gw = _DummyGW()
        built.append(gw)
        return gw

    monkeypatch.setattr("forge.web.state.build_gateway", _fake_build)
    ws = WorkbenchState(tmp_path)
    try:
        # Sensitive file short-circuits before building a gateway.
        res_sens = ws.ide_complete(rel_path=".env", prefix="A=", suffix="")
        assert res_sens["ok"] is False
        assert len(built) == 0

        # Repeated calls reuse the same gateway instance.
        ws.ide_complete(rel_path="app.py", prefix="x = ", suffix="")
        ws.ide_complete(rel_path="app.py", prefix="y = ", suffix="")
        assert len(built) == 1
        assert built[0].closed is False

        # Invalidation closes old gateway so the next call rebuilds.
        ws.invalidate_gateway()
        assert built[0].closed is True
        ws.ide_complete(rel_path="app.py", prefix="z = ", suffix="")
        assert len(built) == 2
    finally:
        ws.close()
    assert built[1].closed is True
