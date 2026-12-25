"""Regression tests for Wave 2 hardening (gateway/SSE, UI, shell pipes, MCP SSRF, worktree, FTS5)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

from forge.config import ForgeConfig
from forge.context.index import CodeIndex
from forge.errors import ConfigError, ForgeError, ProviderError, ToolError
from forge.gateway.anthropic import AnthropicProvider
from forge.gateway.gemini import GeminiProvider
from forge.gateway.native_tools import complete_openai_with_tools, serialize_anthropic_messages
from forge.gateway.sse import stream_openai_compatible, stream_openai_with_tools
from forge.gateway.tools import parse_ollama_tool_calls, parse_openai_tool_calls
from forge.mcp.http_client import MCPHttpClient, validate_mcp_url
from forge.mcp.oauth import build_authorization_url, exchange_authorization_code, generate_pkce_pair
from forge.sandbox.worktree import WorktreeSandbox
from forge.tools.shell import _exec_safe_pipeline, build_sanitized_env
from forge.types import Message
from forge.ui.app import ApprovalRequest, TUISessionController
from forge.ui.dashboard import LiveDashboard


def _noop_http_error(resp: httpx.Response) -> None:
    raise ProviderError(f"HTTP {resp.status_code}", provider="test", retryable=False)


# --- Gateway / SSE ---


def test_stream_openai_catches_transport_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed connection", request=req)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderError) as exc_info:
            stream_openai_compatible(
                provider_name="openai",
                url="https://api.example.com/v1/chat/completions",
                headers={"Authorization": "Bearer test"},
                payload={"model": "m", "messages": []},
                messages=[Message(role="user", content="hi")],
                chosen_model="m",
                timeout_seconds=5.0,
                on_delta=None,
                client=client,
                raise_http_error=_noop_http_error,
            )
        assert exc_info.value.retryable is True
    finally:
        client.close()


def test_stream_openai_extracts_openrouter_cost_and_midstream_error() -> None:
    body = (
        'data: {"id":"1","model":"m","choices":[{"delta":{"content":"ok"}}]}\n\n'
        'data: {"id":"1","model":"m","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":0.0025}}\n\n'
        "data: [DONE]\n\n"
    )
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        )
    )
    try:
        resp = stream_openai_compatible(
            provider_name="openrouter",
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={},
            payload={"model": "m", "messages": []},
            messages=[Message(role="user", content="hi")],
            chosen_model="m",
            timeout_seconds=5.0,
            on_delta=None,
            client=client,
            raise_http_error=_noop_http_error,
        )
        assert resp.cost_usd == pytest.approx(0.0025)
        assert resp.total_tokens == 15
    finally:
        client.close()

    err_body = 'data: {"error":{"message":"overloaded"}}\n\n'
    err_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=err_body
            )
        )
    )
    try:
        with pytest.raises(ProviderError, match="overloaded"):
            stream_openai_compatible(
                provider_name="openrouter",
                url="https://openrouter.ai/api/v1/chat/completions",
                headers={},
                payload={"model": "m", "messages": []},
                messages=[Message(role="user", content="hi")],
                chosen_model="m",
                timeout_seconds=5.0,
                on_delta=None,
                client=err_client,
                raise_http_error=_noop_http_error,
            )
    finally:
        err_client.close()


def test_stream_openai_with_tools_cost_and_complete_cost() -> None:
    sse_body = (
        'data: {"id":"1","model":"m","choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"read_file","arguments":"{\\"path\\":"}}]}}]}\n\n'
        'data: {"id":"1","model":"m","choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"a.py\\"}"}}]}}]}\n\n'
        'data: {"id":"1","model":"m","choices":[],"usage":{"prompt_tokens":4,"completion_tokens":6,"total_tokens":10,"cost":0.0012}}\n\n'
        "data: [DONE]\n\n"
    )
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=sse_body
            )
        )
    )
    try:
        resp, tcs = stream_openai_with_tools(
            provider_name="openrouter",
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={},
            payload={"model": "m", "messages": []},
            messages=[Message(role="user", content="hi")],
            chosen_model="m",
            timeout_seconds=5.0,
            on_delta=None,
            client=client,
            raise_http_error=_noop_http_error,
        )
        assert resp.cost_usd == pytest.approx(0.0012)
        assert tcs[0]["id"] == "c1"
        assert tcs[0]["name"] == "read_file"
        assert tcs[0]["arguments"] == {"path": "a.py"}
    finally:
        client.close()

    comp_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "id": "x",
                    "model": "m",
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 2,
                        "completion_tokens": 3,
                        "total_tokens": 5,
                        "cost": 0.0005,
                    },
                },
            )
        )
    )
    try:
        resp2, _ = complete_openai_with_tools(
            provider_name="openrouter",
            api_key="dummy",
            base_url="https://openrouter.ai/api/v1",
            messages=[Message(role="user", content="hi")],
            tool_specs=[],
            model="m",
            temperature=0.0,
            max_tokens=100,
            timeout_seconds=5.0,
            client=comp_client,
            raise_http_error=_noop_http_error,
        )
        assert resp2.cost_usd == pytest.approx(0.0005)
    finally:
        comp_client.close()


def test_anthropic_role_merging_and_cache_tokens() -> None:
    system, convo = serialize_anthropic_messages(
        [
            Message(role="system", content="sys"),
            Message(role="assistant", content="first"),
            Message(role="assistant", content="second"),
            Message(role="user", content="u1"),
            Message(role="user", content="u2"),
        ]
    )
    assert system == "sys"
    assert convo[0]["role"] == "user"
    assert convo[1]["role"] == "assistant"
    assert "first" in convo[1]["content"] and "second" in convo[1]["content"]
    assert convo[2]["role"] == "user"
    assert "u1" in convo[2]["content"] and "u2" in convo[2]["content"]

    def handler(req: httpx.Request) -> httpx.Response:
        sent = json.loads(req.content.decode("utf-8"))
        assert sent["messages"][0]["role"] == "user"
        assert "u1" in sent["messages"][0]["content"] and "u2" in sent["messages"][0]["content"]
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "model": "claude-3-5-sonnet-latest",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 5,
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        provider = AnthropicProvider(api_key="dummy", client=client)
        resp = provider.complete(
            [Message(role="user", content="u1"), Message(role="user", content="u2")]
        )
        assert resp.prompt_tokens == 60
        assert resp.completion_tokens == 5
        assert resp.total_tokens == 65
    finally:
        client.close()


def test_gemini_uses_header_key_and_groups_function_responses() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["header_key"] = req.headers.get("x-goog-api-key")
        captured["body"] = json.loads(req.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "done"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        provider = GeminiProvider(api_key="gem-test-token", client=client)
        provider.complete_with_tools(
            [
                Message(role="user", content="inspect"),
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        {"id": "1", "name": "a", "arguments": '{"x": 1}'},
                        {"id": "2", "name": "b", "arguments": {"y": 2}},
                    ],
                ),
                Message(role="tool", name="a", tool_call_id="1", content="ra"),
                Message(role="tool", name="b", tool_call_id="2", content="rb"),
            ],
            [],
        )
        assert "key=" not in captured["url"]
        assert captured["header_key"] == "gem-test-token"
        user_fr_turns = [
            c
            for c in captured["body"]["contents"]
            if c["role"] == "user" and any("functionResponse" in p for p in c["parts"])
        ]
        assert len(user_fr_turns) == 1
        assert len(user_fr_turns[0]["parts"]) == 2
    finally:
        client.close()


def test_malformed_tool_call_json_raises_provider_error() -> None:
    with pytest.raises(ProviderError) as exc_oai:
        parse_openai_tool_calls(
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"id": "1", "function": {"name": "read_file", "arguments": "{bad"}}
                            ]
                        }
                    }
                ]
            }
        )
    assert exc_oai.value.error_kind == "malformed_tool_call"

    with pytest.raises(ProviderError) as exc_arr:
        parse_openai_tool_calls(
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"id": "1", "function": {"name": "read_file", "arguments": "[1,2]"}}
                            ]
                        }
                    }
                ]
            }
        )
    assert exc_arr.value.error_kind == "malformed_tool_call"

    with pytest.raises(ProviderError) as exc_oll:
        parse_ollama_tool_calls(
            {"message": {"tool_calls": [{"function": {"name": "read_file", "arguments": "{bad"}}]}}
        )
    assert exc_oll.value.error_kind == "malformed_tool_call"


# --- UI ---


def test_tui_controller_approval_lock_and_cancel(tmp_path: Path) -> None:
    ctrl = TUISessionController(config=ForgeConfig(), repo_root=tmp_path)
    ctrl.cancel_event = threading.Event()
    req = ApprovalRequest(
        action="run_command", resource="echo hi", rule_source="policy", reason="ask"
    )
    result: list[str] = []

    def waiter() -> None:
        result.append(ctrl.request_approval(req, timeout=5.0))

    t = threading.Thread(target=waiter)
    t.start()
    while not ctrl.pending_approvals:
        pass
    msg = ctrl.request_cancel()
    t.join(timeout=5.0)
    assert "Cancellation requested" in msg
    assert ctrl.cancel_event.is_set()
    assert result == ["deny"]
    assert not ctrl.pending_approvals


def test_live_dashboard_caches_diff_and_escapes_markup(tmp_path: Path) -> None:
    dash = LiveDashboard(
        console=Console(force_terminal=False),
        repo_root=tmp_path,
        task="test [bold]markup[/bold]",
        mode=ForgeConfig().forge_mode,
        max_tokens=1000,
    )
    dash.last_diff = "diff --git a/x.py b/x.py\n+print(1)\n"
    p1 = dash._build_diff_panel(last_diff=dash.last_diff)
    p2 = dash._build_diff_panel(last_diff=dash.last_diff)
    assert p1 is p2
    cbs = dash.callbacks()
    cbs.on_info("[not-a-tag] hello")
    assert "[not-a-tag]" in dash.timeline[-1][2] or "\\[not-a-tag]" in dash.timeline[-1][2]
    dash.render()


# --- Shell pipeline concurrent drain ---


def test_shell_pipeline_drains_large_stderr_without_deadlock(tmp_path: Path) -> None:
    py = sys.executable
    # Stage 1 emits >100KB to stderr (larger than OS 64KB pipe buffer) and a line to stdout.
    stages = [
        [py, "-c", "import sys; sys.stderr.write('E'*120000); print('ok')"],
        [py, "-c", "import sys; print(sys.stdin.read().strip().upper())"],
    ]
    exit_code, stdout, stderr, timed_out = _exec_safe_pipeline(
        stages,
        cwd=str(tmp_path),
        sub_env=build_sanitized_env(cwd=tmp_path),
        timeout_seconds=15.0,
    )
    assert not timed_out
    assert exit_code == 0
    assert "OK" in stdout
    assert len(stderr) >= 120_000


# --- MCP SSRF ---


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/mcp",
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/mcp",
        "https://10.0.0.1/mcp",
        "https://user:pass@example.com/mcp",
        "ftp://example.com/mcp",
        "http://metadata.google.internal/mcp",
    ],
)
def test_mcp_rejects_insecure_and_ssrf_urls(bad_url: str) -> None:
    with pytest.raises(ToolError):
        validate_mcp_url(bad_url, resolve_dns=False)
    with pytest.raises(ToolError):
        MCPHttpClient(bad_url)


def test_mcp_allows_loopback_http_and_oauth_validates_urls() -> None:
    validate_mcp_url("http://127.0.0.1:8080/mcp", resolve_dns=False)
    validate_mcp_url("http://localhost:3000/mcp", resolve_dns=False)
    validate_mcp_url("https://mcp.example.com/mcp", resolve_dns=False)
    pkce = generate_pkce_pair()
    with pytest.raises(ConfigError):
        build_authorization_url(
            authorize_endpoint="http://example.com/auth",
            client_id="cid",
            redirect_uri="http://127.0.0.1/cb",
            scope="read",
            pkce=pkce,
        )
    with pytest.raises(ConfigError):
        exchange_authorization_code(
            token_endpoint="http://169.254.169.254/token",
            client_id="cid",
            code="abc",
            redirect_uri="http://127.0.0.1/cb",
            code_verifier=pkce.verifier,
        )


# --- Worktree ---


def test_worktree_rejects_dash_ref_and_protected_diff_target(tmp_path: Path) -> None:
    with pytest.raises(ForgeError, match="cannot start with '-'"):
        WorktreeSandbox(tmp_path, ref="--upload-pack=evil")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True
    )
    (repo / ".env.example").write_text("KEY=\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    wt = WorktreeSandbox(repo)
    try:
        wt_path = wt.create()
        (wt_path / "uv.lock").write_text("locked\n", encoding="utf-8")
        subprocess.run(["git", "add", "uv.lock"], cwd=wt_path, check=True, capture_output=True)
        with pytest.raises(ForgeError, match="protected path"):
            wt.apply_to_main()
    finally:
        wt.cleanup()


# --- External-content FTS5 ---


def test_code_index_external_content_fts5_update_and_delete(tmp_path: Path) -> None:
    src = tmp_path / "alpha.py"
    src.write_text("def unique_alpha_token():\n    return 1\n", encoding="utf-8")
    with CodeIndex(tmp_path) as idx:
        if not idx.fts_enabled:
            pytest.skip("FTS5 unavailable in this SQLite build")
        idx.sync()
        schema_row = idx._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='fts_chunks'"
        ).fetchone()
        assert schema_row is not None
        assert "content='chunks'" in str(schema_row["sql"])
        assert idx.semantic_search("unique_alpha_token")

        src.write_text("def unique_beta_token():\n    return 2\n", encoding="utf-8")
        idx.sync()
        assert not idx.semantic_search("unique_alpha_token")
        assert idx.semantic_search("unique_beta_token")

        src.unlink()
        idx.sync()
        assert not idx.semantic_search("unique_beta_token")
        assert idx._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0

    # Verify schema migration from version 1 cleanly rebuilds fts_chunks.
    db_path = tmp_path / ".forge" / "index.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE index_meta SET value = '1' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    src.write_text("def unique_gamma_token():\n    return 3\n", encoding="utf-8")
    with CodeIndex(tmp_path) as idx:
        idx.sync()
        assert idx.semantic_search("unique_gamma_token")
