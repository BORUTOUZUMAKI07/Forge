"""Unit tests for release updater, expanded Git/GitHub ops, inline edit, outline, and safe redirection."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from forge.tools.shell import _parse_safe_redirection, run_subprocess_command
from forge.types import ModelResponse
from forge.web.git_ops import (
    _is_valid_clone_url,
    gh_list_items,
    git_clone_repo,
    git_conflicts,
    git_pull,
    git_resolve_conflict,
    git_stash,
)
from forge.web.ide_ops import ide_edit_selection, ide_file_outline
from forge.web.server import ForgeWebServer
from forge.web.updater import _select_platform_asset, check_for_updates


def _init_repo(path: Path) -> None:
    safe = path.resolve().as_posix()
    for cmd in (
        ["git", "-c", f"safe.directory={safe}", "init"],
        ["git", "-c", f"safe.directory={safe}", "config", "user.email", "t@example.com"],
        ["git", "-c", f"safe.directory={safe}", "config", "user.name", "Test"],
    ):
        subprocess.run(cmd, cwd=str(path), check=True, capture_output=True)
    (path / "app.py").write_text(
        "def greet(name: str) -> str:\n    return name\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe}", "add", "."],
        cwd=str(path),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", f"safe.directory={safe}", "commit", "-m", "init"],
        cwd=str(path),
        check=True,
        capture_output=True,
    )


def test_updater_selects_platform_asset_and_pep508_upgrade_cmd() -> None:
    assets = [
        {
            "name": "forge-windows-x64.exe.sha256",
            "browser_download_url": "https://github.com/o/r/releases/download/v1.0.0/forge-windows-x64.exe.sha256",
        },
        {
            "name": "forge-windows-x64.exe",
            "browser_download_url": "https://github.com/o/r/releases/download/v1.0.0/forge-windows-x64.exe",
        },
        {
            "name": "forge-linux-x64.tar.gz",
            "browser_download_url": "https://github.com/o/r/releases/download/v1.0.0/forge-linux-x64.tar.gz",
        },
        {
            "name": "forge-macos.tar.gz",
            "browser_download_url": "https://github.com/o/r/releases/download/v1.0.0/forge-macos.tar.gz",
        },
    ]
    picked = _select_platform_asset(assets)
    assert picked is not None
    assert not picked["name"].endswith(".sha256")
    if sys.platform == "win32":
        assert picked["name"] == "forge-windows-x64.exe"
    elif sys.platform == "darwin":
        assert picked["name"] == "forge-macos.tar.gz"
    else:
        assert picked["name"] == "forge-linux-x64.tar.gz"

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/o/r/releases/tag/v9.9.9",
                "assets": assets,
            }

    class _FakeClient:
        def get(self, *_a: Any, **_kw: Any) -> _FakeResp:
            return _FakeResp()

    info = check_for_updates(client=_FakeClient())  # type: ignore[arg-type]
    assert info["update_available"] is True
    assert "forge-agent[tui] @ git+https://" in info["upgrade_command"]
    assert info["asset_name"] == picked["name"]


def test_git_ops_validation_and_stash_roundtrip(tmp_path: Path) -> None:
    _init_repo(tmp_path)

    # Non-fast-forward pull requires explicit approval.
    assert git_pull(tmp_path, ff_only=False, approved=False)["ok"] is False

    # Conflict resolution enforces approval, strategy, and path safety.
    assert git_resolve_conflict(tmp_path, "app.py", strategy="ours", approved=False)["ok"] is False
    assert git_resolve_conflict(tmp_path, "app.py", strategy="bogus", approved=True)["ok"] is False
    assert git_resolve_conflict(tmp_path, ".env", strategy="ours", approved=True)["ok"] is False
    assert git_conflicts(tmp_path)["files"] == []

    # Clone URL validator rejects non-HTTPS/SSH, file://, and flag injection.
    assert _is_valid_clone_url("https://github.com/BORUTOUZUMAKI07/Forge.git")
    assert _is_valid_clone_url("git@github.com:BORUTOUZUMAKI07/Forge.git")
    assert not _is_valid_clone_url("file:///etc/passwd")
    assert not _is_valid_clone_url("--upload-pack=sh")
    assert not _is_valid_clone_url("https://github.com/a/b.git;rm -rf /")
    assert git_clone_repo("file:///tmp/x", parent_dir=tmp_path)["ok"] is False
    assert (
        git_clone_repo(
            "https://github.com/a/b.git",
            parent_dir=tmp_path,
            folder_name="../escape",
        )["ok"]
        is False
    )

    # Stash push/list/pop roundtrip works cleanly on a real repo.
    (tmp_path / "note.txt").write_text("wip\n", encoding="utf-8")
    assert git_stash(tmp_path, action="push", message="wip")["ok"] is True
    assert not (tmp_path / "note.txt").exists()
    assert len(git_stash(tmp_path, action="list")["entries"]) >= 1
    assert git_stash(tmp_path, action="pop")["ok"] is True
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "wip\n"


def test_gh_list_items_handles_missing_cli_and_bad_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert gh_list_items(tmp_path, kind="invalid")["ok"] is False
    monkeypatch.setattr("forge.web.git_ops.shutil.which", lambda _name: None)
    res = gh_list_items(tmp_path, kind="prs")
    assert res["ok"] is False
    assert "not installed" in res["error"].lower()


def test_ide_outline_and_inline_edit_selection(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text(
        "class Box:\n    def open(self) -> int:\n        return 1\n",
        encoding="utf-8",
    )
    outline = ide_file_outline(tmp_path, "sample.py")
    assert outline["ok"] is True
    names = {s["name"] for s in outline["symbols"]}
    assert "Box" in names and "open" in names
    assert ide_file_outline(tmp_path, ".env")["ok"] is False

    class _FakeGW:
        def configured_providers(self) -> list[str]:
            return ["mock"]

        def complete(self, *_a: Any, **_kw: Any) -> ModelResponse:
            return ModelResponse(
                text="return 2",
                provider="mock",
                model="mock-1",
                total_tokens=10,
                latency_ms=1,
            )

        def close(self) -> None:
            return

    assert (
        ide_edit_selection(
            tmp_path,
            rel_path=".env",
            selection="A=1",
            instruction="change",
            gateway=_FakeGW(),
        )["ok"]
        is False
    )
    assert (
        ide_edit_selection(
            tmp_path,
            rel_path="sample.py",
            selection="",
            instruction="change",
            gateway=_FakeGW(),
        )["ok"]
        is False
    )
    res = ide_edit_selection(
        tmp_path,
        rel_path="sample.py",
        selection="return 1",
        instruction="return 2 instead",
        gateway=_FakeGW(),
    )
    assert res["ok"] is True
    assert res["proposed"] == "return 2"
    assert "-return 1" in res["diff"] and "+return 2" in res["diff"]
    # Preview-only: disk file is untouched.
    assert "return 1" in (tmp_path / "sample.py").read_text(encoding="utf-8")


def test_shell_safe_redirection_runs_without_shell(tmp_path: Path) -> None:
    env = {"PATH": str(Path(sys.executable).parent)}
    assert _parse_safe_redirection("python --version > .env", cwd=str(tmp_path), env=env) is None
    assert (
        _parse_safe_redirection("python --version > ../escape.txt", cwd=str(tmp_path), env=env)
        is None
    )
    assert (
        _parse_safe_redirection("python --version 2> err.txt", cwd=str(tmp_path), env=env) is None
    )

    parsed = _parse_safe_redirection("python --version > out.txt 2>&1", cwd=str(tmp_path), env=env)
    assert parsed is not None
    assert parsed[1] == (tmp_path / "out.txt").resolve()
    assert parsed[2] == "w" and parsed[3] is True

    exec_res = run_subprocess_command(
        f'"{sys.executable}" --version > ver.txt 2>&1',
        cwd=str(tmp_path),
        timeout_seconds=10.0,
        max_output_chars=4000,
    )
    assert exec_res.exit_code == 0
    assert "Python" in (tmp_path / "ver.txt").read_text(encoding="utf-8")


def test_web_routes_for_new_git_and_ide_endpoints(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:

        def _req(
            path: str, *, method: str = "GET", payload: dict[str, Any] | None = None
        ) -> tuple[int, dict[str, Any]]:
            headers = {"X-Forge-Token": srv.token}
            data: bytes | None = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                f"{srv.base_url}{path}", data=data, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        code, out = _req("/api/ide/outline?path=app.py")
        assert code == 200 and any(s["name"] == "greet" for s in out["symbols"])

        code, out = _req("/api/git/conflicts")
        assert code == 200 and out["files"] == []

        code, out = _req("/api/git/stash")
        assert code == 200 and out["ok"] is True

        code, out = _req("/api/git/pull", method="POST", payload={"ff_only": False})
        assert code == 400 and out["ok"] is False

        code, out = _req("/api/git/clone", method="POST", payload={"url": "file:///etc/passwd"})
        assert code == 400 and out["ok"] is False

        code, out = _req(
            "/api/ide/edit-selection",
            method="POST",
            payload={"path": ".env", "selection": "X=1", "instruction": "noop"},
        )
        assert code == 400 and out["ok"] is False
    finally:
        srv.shutdown()
        t.join(timeout=3.0)
