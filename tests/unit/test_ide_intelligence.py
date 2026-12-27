"""Tests for local IDE intelligence: Go-to-Def, Find References, Rename Symbol, Provider Status."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

from forge.web.server import ForgeWebServer


def _req(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {"X-Forge-Token": token}
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_ide_definition_references_and_rename_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_bytes(
        b"def compute_tax(amount: int) -> int:\r\n    return amount * 2\r\n"
    )
    (tmp_path / "app.py").write_text(
        "from calc import compute_tax\n\ndef run() -> int:\n    return compute_tax(5)\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("SECRET=compute_tax\n", encoding="utf-8")

    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        code, def_res = _req(
            f"{srv.base_url}/api/ide/definition?name=compute_tax&path=app.py",
            token=srv.token,
        )
        assert code == 200 and def_res["ok"] is True
        assert def_res["definitions"][0]["path"] == "calc.py"
        assert def_res["definitions"][0]["line"] == 1

        code, ref_res = _req(
            f"{srv.base_url}/api/ide/references?name=compute_tax",
            token=srv.token,
        )
        assert code == 200 and ref_res["ok"] is True
        ref_paths = {r["path"] for r in ref_res["references"]}
        assert {"calc.py", "app.py"} <= ref_paths
        assert ".env" not in ref_paths

        # Unapproved write rename must be rejected.
        code, blocked = _req(
            f"{srv.base_url}/api/ide/rename",
            token=srv.token,
            method="POST",
            payload={
                "old_name": "compute_tax",
                "new_name": "calc_vat",
                "dry_run": False,
                "approved": False,
            },
        )
        assert code == 400 and blocked["ok"] is False

        # Dry-run preview does not mutate files.
        code, prev = _req(
            f"{srv.base_url}/api/ide/rename",
            token=srv.token,
            method="POST",
            payload={"old_name": "compute_tax", "new_name": "calc_vat", "dry_run": True},
        )
        assert code == 200 and prev["total_edits"] >= 2
        assert "compute_tax" in (tmp_path / "calc.py").read_text(encoding="utf-8")

        # Approved apply renames cleanly, preserves CRLF, and leaves .env untouched.
        code, applied = _req(
            f"{srv.base_url}/api/ide/rename",
            token=srv.token,
            method="POST",
            payload={
                "old_name": "compute_tax",
                "new_name": "calc_vat",
                "dry_run": False,
                "approved": True,
            },
        )
        assert code == 200 and applied["ok"] is True
        raw_calc = (tmp_path / "calc.py").read_bytes()
        assert b"def calc_vat(" in raw_calc and b"\r\n" in raw_calc
        assert "calc_vat" in (tmp_path / "app.py").read_text(encoding="utf-8")
        assert (tmp_path / ".env").read_text(encoding="utf-8") == "SECRET=compute_tax\n"

        # Provider status never leaks secrets.
        code, pstat = _req(f"{srv.base_url}/api/providers/status", token=srv.token)
        assert code == 200
        assert "provider_order" in pstat
        assert "ollama_reachable" in pstat
        assert "compute_tax" not in json.dumps(pstat)
    finally:
        srv.shutdown()
        t.join(timeout=3.0)


def test_ide_definition_rejects_invalid_identifier(tmp_path: Path) -> None:
    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        code, res = _req(
            f"{srv.base_url}/api/ide/definition?name=../../etc/passwd",
            token=srv.token,
        )
        assert code == 200 and res["ok"] is False
    finally:
        srv.shutdown()
        t.join(timeout=3.0)
