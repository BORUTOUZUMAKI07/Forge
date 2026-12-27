"""Tests for optional compiled/native extras: tree-sitter, NumPy, PTY, CM6 vendor, Playwright."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from forge.context.embeddings import _batch_score_vectors, _dot, _normalize
from forge.context.polyglot import extract_polyglot_facts
from forge.context.treesitter import extract_treesitter_facts, has_treesitter_for
from forge.web.pty_session import InteractivePTYSession, is_pty_available
from forge.web.server import ForgeWebServer


def _http_json(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    if token:
        headers["X-Forge-Token"] = token
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


_SAMPLES: list[tuple[str, str, str, str]] = [
    (
        "app.ts",
        ".ts",
        "import { foo } from './foo';\nexport class Service<T extends Record<string, unknown>> {\n  run(x: T): void { helper(x); }\n}\nfunction helper(v: unknown) { return foo(v); }\n",
        "Service",
    ),
    (
        "comp.tsx",
        ".tsx",
        "import React from 'react';\nexport function Widget() { return <div>{makeLabel()}</div>; }\nfunction makeLabel() { return 'ok'; }\n",
        "Widget",
    ),
    (
        "util.js",
        ".js",
        "import fs from 'node:fs';\nexport class Loader { read() { return parse(); } }\nfunction parse() { return 1; }\n",
        "Loader",
    ),
    (
        "main.go",
        ".go",
        'package main\nimport "fmt"\ntype Server struct{}\nfunc (s *Server) Start() { fmt.Println("hi") }\n',
        "Start",
    ),
    (
        "lib.rs",
        ".rs",
        "use std::fmt;\npub struct Engine {}\nimpl Engine { pub fn tick(&self) { step(); } }\npub fn step() {}\n",
        "Engine",
    ),
    (
        "Main.java",
        ".java",
        "import java.util.List;\npublic class Main { public void run() { work(); } void work() {} }\n",
        "Main",
    ),
    (
        "core.c",
        ".c",
        "#include <stdio.h>\nstruct Node { int x; };\nint compute(int a) { return helper(a); }\nint helper(int b) { return b + 1; }\n",
        "compute",
    ),
    (
        "core.cpp",
        ".cpp",
        "#include <vector>\nclass Worker { public: void exec() { compute(); } };\nint compute() { return 42; }\n",
        "Worker",
    ),
    (
        "app.rb",
        ".rb",
        "class Greeter\n  def hello(name)\n    puts(name)\n  end\nend\n",
        "Greeter",
    ),
    (
        "index.php",
        ".php",
        "<?php\nclass Controller { public function handle() { return run(); } }\nfunction run() { return 1; }\n",
        "Controller",
    ),
    (
        "App.cs",
        ".cs",
        "using System;\npublic class App { public void Run() { Helper(); } void Helper() {} }\n",
        "App",
    ),
]


def test_treesitter_parses_all_10_languages() -> None:
    pytest.importorskip("tree_sitter")
    for fname, ext, code, expected_sym in _SAMPLES:
        assert has_treesitter_for(ext), f"Missing tree-sitter grammar for {ext}"
        res = extract_treesitter_facts(fname, ext, code)
        assert res is not None, f"tree-sitter returned None for {fname}"
        symbols, imports, edges, refs = res
        names = {s[1] for s in symbols}
        assert expected_sym in names, f"{expected_sym!r} not in {names} for {fname}"
        assert refs, f"expected identifier refs for {fname}"
        assert isinstance(imports, list)
        assert isinstance(edges, list)


def test_polyglot_falls_back_when_treesitter_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "forge.context.treesitter.extract_treesitter_facts",
        lambda *_a, **_kw: None,
    )
    symbols, _imports, _edges, _refs = extract_polyglot_facts(
        "demo.ts",
        ".ts",
        "export class FallbackBox {\n  open() { return 1; }\n}\n",
    )
    assert any(s[1] == "FallbackBox" for s in symbols)


def test_numpy_batch_score_matches_pure_python() -> None:
    q = _normalize([1.0, 2.0, 3.0, 0.5])
    cands = [
        ("a.py", "local-hash-tf", _normalize([1.0, 2.0, 3.0, 0.5])),
        ("b.py", "local-hash-tf", _normalize([0.0, 1.0, 0.0, 0.0])),
        ("c.py", "local-hash-tf", _normalize([-1.0, -2.0, -3.0, -0.5])),
        ("d.py", "local-hash-tf", _normalize([0.2, 0.8, 0.1, 0.9])),
    ]
    got = _batch_score_vectors(q, cands)
    expected = [(s, p, b) for p, b, v in cands if (s := _dot(q, v)) > 0.0]
    got_map = {p: s for s, p, _ in got}
    exp_map = {p: s for s, p, _ in expected}
    assert set(got_map.keys()) == set(exp_map.keys())
    for path, exp_score in exp_map.items():
        assert abs(got_map[path] - exp_score) < 1e-5


def test_pty_session_echo_roundtrip(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.importorskip("winpty")
    assert is_pty_available()
    session = InteractivePTYSession(tmp_path)
    ok, msg = session.start()
    assert ok, msg
    try:
        marker = "FORGE_PTY_ECHO_OK_77"
        newline = "\r" if sys.platform == "win32" else "\n"
        assert session.write(f"echo {marker}{newline}")
        collected = ""
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and marker not in collected:
            collected += session.read_output()
            time.sleep(0.1)
        assert marker in collected, f"PTY did not echo marker; got: {collected!r}"
    finally:
        session.close()


def test_web_server_serves_vendor_cm6_and_blocks_traversal(tmp_path: Path) -> None:
    import threading

    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"{srv.base_url}/static/vendor/cm6.js"
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.status == 200
            assert "javascript" in resp.headers.get("Content-Type", "")
            body = resp.read()
            assert len(body) > 50_000
            assert b"ForgeCM6" in body

        with urllib.request.urlopen(f"{srv.base_url}/static/vendor/xterm.js", timeout=5) as resp:
            assert resp.status == 200
            assert "javascript" in resp.headers.get("Content-Type", "")
            xbody = resp.read()
            assert len(xbody) > 50_000
            assert b"ForgeXterm" in xbody

        with urllib.request.urlopen(f"{srv.base_url}/static/vendor/xterm.css", timeout=5) as resp:
            assert resp.status == 200
            assert "css" in resp.headers.get("Content-Type", "")
            assert len(resp.read()) > 1_000

        for bad in ("/static/vendor/../server.py", "/static/a/b/c.js", "/static/..%2fserver.py"):
            req = urllib.request.Request(f"{srv.base_url}{bad}")
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=5)
            assert exc_info.value.code in {403, 404}

        status_code, pty_st = _http_json(f"{srv.base_url}/api/pty/status", token=srv.token)
        assert status_code == 200
        assert "available" in pty_st and "running" in pty_st
    finally:
        srv.shutdown()
        t.join(timeout=3.0)


def test_web_server_pty_api_roundtrip(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.importorskip("winpty")
    import threading

    srv = ForgeWebServer(repo_root=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        code, res = _http_json(
            f"{srv.base_url}/api/pty/start",
            token=srv.token,
            method="POST",
            payload={"cols": 100, "rows": 24},
        )
        assert code == 200 and res.get("ok") is True
        marker = "FORGE_API_PTY_OK"
        nl = "\r" if sys.platform == "win32" else "\n"
        code, wres = _http_json(
            f"{srv.base_url}/api/pty/write",
            token=srv.token,
            method="POST",
            payload={"data": f"echo {marker}{nl}"},
        )
        assert code == 200 and wres.get("ok") is True
        out = ""
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and marker not in out:
            _, rres = _http_json(f"{srv.base_url}/api/pty/read?raw=1", token=srv.token)
            out += str(rres.get("output") or "")
            time.sleep(0.1)
        assert marker in out
        code, sres = _http_json(
            f"{srv.base_url}/api/pty/stop", token=srv.token, method="POST", payload={}
        )
        assert code == 200 and sres.get("running") is False
    finally:
        srv.shutdown()
        t.join(timeout=3.0)
