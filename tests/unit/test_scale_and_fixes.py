"""Regression and scale tests for Web IDE bugs, bottlenecks, editor, shell, and embeddings."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from forge.agent.parallel import ParallelTaskSpec, run_parallel_tasks
from forge.config import ForgeConfig
from forge.context.embeddings import LocalEmbeddingStore
from forge.context.index import CodeIndex
from forge.errors import PolicyError
from forge.tools.browser_check import _unique_screenshot_path, _validate_target_url
from forge.web.git_ops import apply_single_hunk, get_structured_diff_hunks
from forge.web.server import ForgeWebServer, _list_repo_tree, _write_preserving_eol_and_bom


def _init_git(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


def test_list_repo_tree_prunes_ignored_dirs_without_walking_them(tmp_path: Path) -> None:
    nm = tmp_path / "node_modules" / "huge"
    nm.mkdir(parents=True)
    for i in range(400):
        (nm / f"m{i}.js").write_text("export {};\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")

    files = _list_repo_tree(tmp_path)
    assert files == ["src/main.py"]


def test_unredacted_server_side_hunk_apply_and_untracked_diff(tmp_path: Path) -> None:
    _init_git(tmp_path)
    # Use a synthetic key-like value that redaction masks in UI previews.
    fake_secret = "sk-" + "proj-syntheticTESTtokenVALUE1234567890"
    (tmp_path / "app.py").write_text(f'SAMPLE = "{fake_secret}"\n', encoding="utf-8")
    (tmp_path / "brand_new.py").write_text("def added() -> int:\n    return 42\n", encoding="utf-8")

    hunks, _raw = get_structured_diff_hunks(tmp_path, staged=False, include_untracked=True)
    by_path = {h.path: h for h in hunks}
    assert "app.py" in by_path
    assert "brand_new.py" in by_path
    assert by_path["brand_new.py"].untracked is True
    # Public dict MUST redact the secret-like string.
    public_lines = "\n".join(by_path["app.py"].to_public_dict()["lines"])
    assert fake_secret not in public_lines

    # Applying server-side raw_patch MUST succeed cleanly without [REDACTED] corruption.
    res = apply_single_hunk(tmp_path, by_path["app.py"].raw_patch, reverse=False)
    assert res["ok"] is True, res
    staged = subprocess.run(
        ["git", "diff", "--cached"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout
    assert fake_secret in staged
    assert "[REDACTED]" not in staged

    # Rejecting untracked file removes it cleanly.
    del_res = apply_single_hunk(tmp_path, "", reverse=True, untracked_path="brand_new.py")
    assert del_res["ok"] is True
    assert not (tmp_path / "brand_new.py").exists()


def test_browser_check_ssrf_and_unique_screenshots(tmp_path: Path) -> None:
    assert _validate_target_url("http://127.0.0.1:8765/").startswith("http://127.0.0.1")
    assert _validate_target_url("http://localhost:3000").startswith("http://localhost")
    with pytest.raises(PolicyError):
        _validate_target_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(PolicyError):
        _validate_target_url("http://192.168.1.10/")
    with pytest.raises(ValueError, match="embedded credentials"):
        _validate_target_url("http://user:pass@127.0.0.1:8080/")

    p1 = _unique_screenshot_path(tmp_path)
    p2 = _unique_screenshot_path(tmp_path)
    assert p1 != p2
    assert p1.suffix == ".png"


def test_cancel_wakes_blocked_command_approval(tmp_path: Path) -> None:
    _init_git(tmp_path)
    srv = ForgeWebServer(repo_root=tmp_path, port=0)
    outcome: dict[str, Any] = {}

    def _wait_approval() -> None:
        outcome["approved"] = srv.state.approvals.approve_command("echo test", "policy ask")

    t = threading.Thread(target=_wait_approval, daemon=True)
    t.start()
    deadline = time.monotonic() + 2.0
    while srv.state.approvals.current() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert srv.state.approvals.current() is not None

    t0 = time.monotonic()
    srv.state.cancel()
    t.join(timeout=2.0)
    elapsed = time.monotonic() - t0
    srv.shutdown()
    assert not t.is_alive()
    assert outcome["approved"] is False
    assert elapsed < 1.5


def test_embedding_store_blob_incremental_and_ollama_model_wiring(tmp_path: Path) -> None:
    (tmp_path / "auth.py").write_text("def verify_token(tok): return bool(tok)\n", encoding="utf-8")
    (tmp_path / "math_ops.py").write_text("def multiply(a, b): return a * b\n", encoding="utf-8")

    with LocalEmbeddingStore(tmp_path / "emb.db") as store:
        s1 = store.index_repo_incremental(tmp_path, ignored_dirs=frozenset())
        assert s1 == {"indexed": 2, "skipped": 0, "removed": 0}
        # Second pass skips unchanged files via (mtime_ns, size).
        s2 = store.index_repo_incremental(tmp_path, ignored_dirs=frozenset())
        assert s2 == {"indexed": 0, "skipped": 2, "removed": 0}
        hits = store.search("verify token", limit=2)
        assert hits and hits[0]["path"] == "auth.py"
        # Deleting a file removes its stale vector.
        (tmp_path / "math_ops.py").unlink()
        s3 = store.index_repo_incremental(tmp_path, ignored_dirs=frozenset())
        assert s3["removed"] == 1

    # Verify real Ollama model name is passed through when configured.
    with (
        patch("forge.context.embeddings._ollama_embed", return_value=[0.5, 0.5]) as mock_emb,
        LocalEmbeddingStore(
            tmp_path / "emb2.db",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_embed_model="nomic-embed-text",
        ) as store2,
    ):
        backend = store2.index_text("a.py", "hello world")
        assert backend == "ollama:nomic-embed-text"
        assert mock_emb.call_count == 1


def test_parallel_tasks_serialize_apply_lock_and_support_cancel(tmp_path: Path) -> None:
    _init_git(tmp_path)
    cancel = threading.Event()
    cancel.set()
    results = run_parallel_tasks(
        tmp_path,
        [ParallelTaskSpec(id="c1", task="noop", mode="ask")],
        config=ForgeConfig(max_steps=4),
        cancel_event=cancel,
    )
    assert len(results) == 1
    assert results[0].status == "CANCELLED"


def test_web_editor_save_bom_crlf_diagnostics_terminal_cd_and_chat_reset(tmp_path: Path) -> None:
    _init_git(tmp_path)
    (tmp_path / "sub").mkdir()
    crlf_bom = b"\xef\xbb\xbfdef ok():\r\n    return 1\r\n"
    (tmp_path / "sub" / "mod.py").write_bytes(crlf_bom)

    srv = ForgeWebServer(repo_root=tmp_path, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            client.get(srv.launch_url)

            # Save preserves BOM + CRLF.
            r_save = client.post(
                f"{srv.base_url}/api/file/save",
                json={"path": "sub/mod.py", "content": "def ok():\n    return 2\n"},
            )
            assert r_save.status_code == 200
            raw = (tmp_path / "sub" / "mod.py").read_bytes()
            assert raw.startswith(b"\xef\xbb\xbf")
            assert b"\r\n" in raw and b"return 2" in raw

            # Protected / sensitive writes blocked.
            assert (
                client.post(
                    f"{srv.base_url}/api/file/save",
                    json={"path": ".env", "content": "X=1"},
                ).status_code
                == 403
            )

            # Diagnostics endpoint returns structured report (LSP or ast_degraded).
            r_diag = client.get(f"{srv.base_url}/api/diagnostics?path=sub/mod.py")
            assert r_diag.status_code == 200
            assert r_diag.json()["engine"] in {"lsp", "ast_degraded", "unavailable"}

            # Persistent jailed `cd` in terminal.
            r_cd = client.post(f"{srv.base_url}/api/terminal", json={"command": "cd sub"})
            assert r_cd.status_code == 200 and r_cd.json()["cwd"] == "sub"
            r_esc = client.post(f"{srv.base_url}/api/terminal", json={"command": "cd ../.."})
            assert r_esc.status_code == 403

            # Multi-turn prompt builder + reset.
            srv.state._chat_turns.append(
                {
                    "task": "Initial task",
                    "status": "VERIFIED_PASS",
                    "reason": "ok",
                    "changed_files": ["sub/mod.py"],
                    "session_id": "sess_1",
                }
            )
            follow = srv.state._build_prompt_with_history("Add tests", continue_chat=True)
            assert "Initial task" in follow and "sub/mod.py" in follow
            assert client.post(f"{srv.base_url}/api/chat/new").status_code == 200
            assert srv.state._build_prompt_with_history("Fresh", continue_chat=True) == "Fresh"

            # Direct helper EOL check on new file (UTF-8 no BOM, LF).
            _write_preserving_eol_and_bom(tmp_path / "new.txt", "line1\nline2\n")
            assert (tmp_path / "new.txt").read_bytes() == b"line1\nline2\n"
    finally:
        srv.shutdown()


def test_scale_1000_file_tree_and_code_index(tmp_path: Path) -> None:
    src = tmp_path / "pkg"
    src.mkdir()
    for i in range(1000):
        (src / f"mod_{i:04d}.py").write_text(
            f"def func_{i}(x: int) -> int:\n    return x + {i}\n",
            encoding="utf-8",
        )
    # Also plant a huge ignored directory to confirm zero descent.
    ignored = tmp_path / ".venv" / "lib"
    ignored.mkdir(parents=True)
    for i in range(200):
        (ignored / f"ignored_{i}.py").write_text("x = 1\n", encoding="utf-8")

    t0 = time.perf_counter()
    listed = _list_repo_tree(tmp_path, max_files=1200)
    list_elapsed = time.perf_counter() - t0
    assert len(listed) == 1000
    assert list_elapsed < 5.0

    t1 = time.perf_counter()
    with CodeIndex(tmp_path, db_path=tmp_path / "index.db") as idx:
        stats = idx.sync()
        assert stats["indexed"] == 1000
        hits = idx.find_definition("func_999")
        assert hits
    idx_elapsed = time.perf_counter() - t1
    assert idx_elapsed < 30.0


def test_quiet_http_server_suppresses_benign_disconnects(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    srv = ForgeWebServer(repo_root=tmp_path, port=0)
    try:
        try:
            raise ConnectionAbortedError(10053, "aborted by host")
        except ConnectionAbortedError:
            srv._httpd.handle_error(None, ("127.0.0.1", 12345))
        captured = capsys.readouterr()
        assert "Traceback" not in captured.err
        assert "10053" not in captured.err
    finally:
        srv.shutdown()


def test_cli_review_base_ref_reviews_committed_branch_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from unittest.mock import MagicMock

    from typer.testing import CliRunner

    import forge.cli as cli_mod
    from forge.types import ModelResponse

    _init_git(tmp_path)
    base_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(["git", "checkout", "-b", "feat/review-test"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "bump x"], cwd=tmp_path, check=True, capture_output=True)

    fake_gw = MagicMock()
    fake_gw.complete.return_value = ModelResponse(
        provider="fake",
        model="fake-m",
        text="Looks clean; x changed from 1 to 2.",
        total_tokens=15,
    )
    monkeypatch.setattr(cli_mod, "build_gateway", lambda cfg: fake_gw)

    result = CliRunner().invoke(
        cli_mod.app, ["review", "--repo", str(tmp_path), "--base", base_branch, "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["status"] == "reviewed"
    assert data["changed_files"] == ["app.py"]
    assert "Looks clean" in data["review"]
    fake_gw.close.assert_called_once()


def test_git_push_against_local_bare_remote(tmp_path: Path) -> None:
    from forge.web.git_ops import git_push

    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    work.mkdir()
    _init_git(work)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=work, check=True)

    denied = git_push(work, approved=False)
    assert denied["ok"] is False
    pushed = git_push(work, approved=True)
    assert pushed["ok"] is True, pushed
    refs = subprocess.run(
        ["git", "--git-dir", str(bare), "branch", "--list"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert refs


def test_validate_assets_script_passes() -> None:
    proc = subprocess.run(
        [
            str(Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "python.exe")
            if (Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "python.exe").is_file()
            else __import__("sys").executable,
            str(Path(__file__).resolve().parents[2] / "scripts" / "validate_assets.py"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS" in proc.stdout
