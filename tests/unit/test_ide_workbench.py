"""Unit & integration tests for Plan gate, Walkthrough, steering, parallel worktrees, embeddings, browser tool, and secure Forge Web IDE."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from forge.agent.loop import AgentCallbacks, AgentRunner
from forge.agent.parallel import ParallelTaskSpec, run_parallel_tasks
from forge.agent.walkthrough import load_walkthrough, write_walkthrough
from forge.config import ForgeConfig
from forge.context.embeddings import LocalEmbeddingStore
from forge.tools.browser_check import _validate_target_url, run_browser_check
from forge.types import (
    CommandExecution,
    FinalVerdict,
    Message,
    ModelResponse,
    RunMode,
    VerdictStatus,
    VerificationCheck,
    VerificationResult,
)
from forge.verify.runner import Verifier
from forge.web.git_ops import parse_diff_hunks
from forge.web.security import is_valid_host, is_valid_origin, verify_token
from forge.web.server import ForgeWebServer
from forge.web.updater import check_for_updates


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
    (root / "hello.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (root / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


class _ScriptedGW:
    def __init__(self, *, edit_text: str = '{"action":"verify","summary":"check"}') -> None:
        self.budget_guard: Any = None
        self.edit_text = edit_text
        self.seen_edit_msgs: list[list[Message]] = []

    def has_tool_capable_provider(self) -> bool:
        return True

    def configured_providers(self) -> list[str]:
        return ["fake"]

    def count_tokens(self, text: str, model: str = "") -> int:
        return len(text) // 4

    def complete(self, messages: Any, **kwargs: Any) -> ModelResponse:
        return ModelResponse(
            provider="fake",
            model="fake-m",
            text='{"action":"plan","summary":"Verify demo","plan":["Step A","Step B"]}',
            total_tokens=10,
        )

    def complete_stream(self, messages: Any, **kwargs: Any) -> ModelResponse:
        return self.complete(messages, **kwargs)

    def complete_with_tools(
        self, messages: list[Message], tool_specs: Any, **kwargs: Any
    ) -> tuple[ModelResponse, list[Any]]:
        self.seen_edit_msgs.append(list(messages))
        return (
            ModelResponse(provider="fake", model="fake-m", text=self.edit_text, total_tokens=10),
            [],
        )

    def close(self) -> None:
        pass


class _PassVerifier(Verifier):
    def run(self, repo_root: Path, **kwargs: Any) -> VerificationResult:
        return VerificationResult(
            status=VerdictStatus.VERIFIED_PASS,
            reason="ok",
            checks=[
                VerificationCheck(
                    command="pytest -q",
                    passed=True,
                    exit_code=0,
                    duration_ms=5,
                    output_tail="1 passed",
                    execution=CommandExecution(
                        command="pytest -q",
                        cwd=str(repo_root),
                        exit_code=0,
                        stdout_tail="1 passed",
                        stderr_tail="",
                        combined_tail="1 passed",
                        duration_ms=5,
                    ),
                )
            ],
        )


def test_walkthrough_writes_redacted_markdown(tmp_path: Path) -> None:
    forge_dir = tmp_path / ".forge"
    verdict = FinalVerdict(
        session_id="sess_wt_01",
        status=VerdictStatus.VERIFIED_PASS,
        reason="All checks passed",
        diff_summary="diff --git a/a.py b/a.py\n+token=secret_value_123456\n",
        changed_files=["a.py"],
        steps_used=3,
        repairs_used=0,
        total_tokens=42,
        wall_time_seconds=1.5,
    )
    out = write_walkthrough(
        forge_dir,
        task="Fix bug",
        plan=["Edit a.py", "Run pytest"],
        plan_summary="Minimal fix",
        verdict=verdict,
        verification=None,
        commands_run=["pytest -q"],
        notes=["Keep change minimal"],
    )
    assert out.is_file()
    loaded = load_walkthrough(forge_dir, "sess_wt_01")
    assert loaded is not None
    assert "VERIFIED_PASS" in loaded
    assert "secret_value_123456" not in loaded
    assert "Keep change minimal" in loaded


def test_plan_approval_gate_rejects_and_accepts_edited_plan(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    # Reject cancels before editing.
    gw1 = _ScriptedGW()
    r1 = AgentRunner(
        config=ForgeConfig(max_steps=10),
        repo_root=tmp_path,
        gateway=gw1,  # type: ignore[arg-type]
        verifier=_PassVerifier(),
        callbacks=AgentCallbacks(on_approve_plan=lambda steps, s: (False, None)),
    )
    try:
        v1 = r1.run("demo task", mode=RunMode.EDIT, verify_command="pytest -q")
    finally:
        r1.close()
    assert v1.status == VerdictStatus.CANCELLED
    assert len(gw1.seen_edit_msgs) == 0

    # Approve with edited plan + live steering injects instruction & writes Walkthrough.
    gw2 = _ScriptedGW()
    r2 = AgentRunner(
        config=ForgeConfig(max_steps=10),
        repo_root=tmp_path,
        gateway=gw2,  # type: ignore[arg-type]
        verifier=_PassVerifier(),
        callbacks=AgentCallbacks(on_approve_plan=lambda steps, s: (True, ["Edited step 1"])),
    )
    r2.steer("Focus strictly on greet()")
    try:
        v2 = r2.run("demo task", mode=RunMode.EDIT, verify_command="pytest -q")
    finally:
        r2.close()
    assert v2.status == VerdictStatus.VERIFIED_PASS
    assert any("Focus strictly on greet()" in m.content for m in gw2.seen_edit_msgs[0])
    wt = load_walkthrough(tmp_path / ".forge", v2.session_id)
    assert wt is not None and "Edited step 1" in wt


def test_parallel_worktree_tasks_isolated(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    results = run_parallel_tasks(
        tmp_path,
        [
            ParallelTaskSpec(id="p1", task="Check repo 1", mode="ask"),
            ParallelTaskSpec(id="p2", task="Check repo 2", mode="ask"),
        ],
        config=ForgeConfig(max_steps=6),
        max_workers=2,
        gateway=_ScriptedGW(),
    )
    assert len(results) == 2
    assert {r.id for r in results} == {"p1", "p2"}


def test_local_embedding_store_offline_cosine_ranking(tmp_path: Path) -> None:
    with LocalEmbeddingStore(tmp_path / "emb.db") as store:
        b1 = store.index_text("auth.py", "def verify_password(user, password): check hash token")
        store.index_text("math.py", "def add(a, b): return a + b")
        assert b1 == "local-hash-tf"
        hits = store.search("password hash authentication", limit=2)
        assert hits
        assert hits[0]["path"] == "auth.py"


def test_browser_check_validates_url_and_handles_missing_dep() -> None:
    with pytest.raises(ValueError, match="Unsupported URL"):
        _validate_target_url("file:///etc/passwd")
    assert _validate_target_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    res = run_browser_check("http://127.0.0.1:9")
    assert isinstance(res, dict) and "ok" in res


def test_web_security_guards() -> None:
    assert is_valid_host("127.0.0.1:8080", 8080) is True
    assert is_valid_host("evil.com:8080", 8080) is False
    assert is_valid_origin(None, 8080) is True
    assert is_valid_origin("http://127.0.0.1:8080", 8080) is True
    assert is_valid_origin("https://evil.example", 8080) is False
    assert verify_token("abc", "abc") is True
    assert verify_token("abc", "xyz") is False


def test_parse_diff_hunks() -> None:
    sample = (
        "diff --git a/hello.py b/hello.py\n"
        "index 111..222 100644\n"
        "--- a/hello.py\n"
        "+++ b/hello.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def greet() -> str:\n"
        "-    return 'hi'\n"
        "+    return 'hello'\n"
    )
    hunks = parse_diff_hunks(sample)
    assert len(hunks) == 1
    assert hunks[0]["path"] == "hello.py"
    assert "+    return 'hello'" in hunks[0]["patch"]


def test_updater_checks_github_releases() -> None:
    def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/BORUTOUZUMAKI07/Forge/releases/tag/v9.9.9",
            },
        )

    c = httpx.Client(transport=httpx.MockTransport(_ok))
    res = check_for_updates(current_version="0.1.0", client=c)
    c.close()
    assert res["ok"] is True
    assert res["update_available"] is True
    assert res["latest_version"] == "9.9.9"


def test_forge_web_server_auth_csrf_files_git_and_terminal(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / ".env").write_text("GROQ_API_KEY=do_not_expose_123456\n", encoding="utf-8")
    srv = ForgeWebServer(repo_root=tmp_path, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            # Missing token rejected.
            assert client.get(f"{srv.base_url}/").status_code == 401
            assert client.get(f"{srv.base_url}/api/status").status_code == 401

            # Valid launch token sets HttpOnly SameSite=Strict cookie even if a stale cookie is present.
            home = client.get(
                srv.launch_url,
                headers={"Cookie": "forge_web_token=stale_token_from_prior_run"},
            )
            assert home.status_code == 200
            sc = home.headers.get("set-cookie", "").lower()
            assert "httponly" in sc and "samesite=strict" in sc

            # Cross-origin blocked (CSRF).
            bad_orig = client.get(
                f"{srv.base_url}/api/status",
                headers={"Origin": "https://attacker.example"},
            )
            assert bad_orig.status_code == 403

            # File listing and reading obey sensitive-read denylist.
            files = client.get(f"{srv.base_url}/api/files").json()["files"]
            assert "hello.py" in files
            assert ".env" not in files
            assert client.get(f"{srv.base_url}/api/file?path=.env").status_code == 403
            ok_file = client.get(f"{srv.base_url}/api/file?path=hello.py").json()
            assert "def greet" in ok_file["content"]

            # Settings never return raw secret values.
            settings_raw = client.get(f"{srv.base_url}/api/settings").text
            assert "do_not_expose_123456" not in settings_raw
            assert json.loads(settings_raw)["providers"]["groq"] is True

            # Git push requires explicit approved=True.
            push_denied = client.post(
                f"{srv.base_url}/api/git/push", json={"approved": False}
            ).json()
            assert push_denied["ok"] is False

            # Safe terminal command executes; blocked command rejected.
            term_ok = client.post(f"{srv.base_url}/api/terminal", json={"command": "git status"})
            assert term_ok.status_code == 200
            assert term_ok.json()["ok"] is True
            term_blk = client.post(f"{srv.base_url}/api/terminal", json={"command": "rm -rf /"})
            assert term_blk.status_code == 403
    finally:
        srv.shutdown()
