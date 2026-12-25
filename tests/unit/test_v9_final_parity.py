"""Tests for v9 final parity additions: streaming native tool loop, OS sandbox, MCP OAuth PKCE, expanded tasks."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from forge.eval.runner import load_eval_tasks
from forge.gateway.openai import OpenAIProvider
from forge.gateway.router import ModelGateway
from forge.mcp.oauth import (
    build_authorization_url,
    exchange_authorization_code,
    generate_pkce_pair,
)
from forge.sandbox.os_sandbox import build_os_sandbox_command
from forge.types import Message


def test_openai_complete_stream_with_tools_routes_via_gateway() -> None:
    sse_lines = [
        'data: {"id":"st1","model":"gpt-4o-mini","choices":[{"delta":{"content":"Checking "}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c_9","function":{"name":"glob_","arguments":"{\\"pattern\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"files","arguments":" \\"*.py\\"}"}}]}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":7,"total_tokens":15}}',
        "data: [DONE]",
    ]
    raw = ("\n".join(sse_lines) + "\n").encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw)

    prov = OpenAIProvider(
        api_key="test-openai-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    gw = ModelGateway({"openai": prov}, provider_order=("openai",))
    deltas: list[str] = []
    resp, calls = gw.complete_with_tools(
        [Message(role="user", content="Find py files")],
        [{"name": "glob_files", "description": "glob", "parameters": {"type": "object"}}],
        on_delta=deltas.append,
    )
    assert "".join(deltas) == "Checking "
    assert resp.total_tokens == 15
    assert len(calls) == 1
    assert calls[0].id == "c_9"
    assert calls[0].name == "glob_files"
    assert calls[0].arguments == {"pattern": "*.py"}


def test_os_sandbox_command_builders(tmp_path: Path) -> None:
    bwrap = build_os_sandbox_command("pytest -q", repo_root=tmp_path, backend="bwrap")
    assert bwrap is not None
    assert bwrap[0] == "bwrap"
    assert "--unshare-net" in bwrap

    bwrap_net = build_os_sandbox_command(
        "pytest -q", repo_root=tmp_path, allow_network=True, backend="bwrap"
    )
    assert bwrap_net is not None and "--unshare-net" not in bwrap_net

    seatbelt = build_os_sandbox_command("pytest -q", repo_root=tmp_path, backend="sandbox-exec")
    assert seatbelt is not None
    assert seatbelt[0] == "sandbox-exec"
    assert "-D" in seatbelt and any(p.startswith("ROOT=") for p in seatbelt)
    assert "(deny network*)" in seatbelt[seatbelt.index("-p") + 1]

    assert build_os_sandbox_command("pytest -q", repo_root=tmp_path, backend="none") is None


def test_mcp_oauth_pkce_and_token_exchange() -> None:
    pkce = generate_pkce_pair()
    assert 43 <= len(pkce.verifier) <= 128
    assert pkce.challenge != pkce.verifier
    assert pkce.method == "S256"

    url, state = build_authorization_url(
        authorize_endpoint="https://auth.example.com/authorize",
        client_id="forge-cli",
        redirect_uri="http://127.0.0.1:8765/callback",
        scope="mcp:read mcp:tools",
        pkce=pkce,
    )
    assert "code_challenge=" in url
    assert "code_challenge_method=S256" in url
    assert f"state={state}" in url

    def token_handler(request: httpx.Request) -> httpx.Response:
        assert b"code_verifier=" in request.content
        return httpx.Response(
            200,
            content=json.dumps({"access_token": "tok_demo_123", "token_type": "Bearer"}),
        )

    tok = exchange_authorization_code(
        token_endpoint="https://auth.example.com/token",
        client_id="forge-cli",
        code="auth_code_1",
        redirect_uri="http://127.0.0.1:8765/callback",
        code_verifier=pkce.verifier,
        client=httpx.Client(transport=httpx.MockTransport(token_handler)),
    )
    assert tok["access_token"] == "tok_demo_123"


def test_expanded_task_suite_loads_ten_tasks() -> None:
    tasks = load_eval_tasks(Path("tasks"))
    assert len(tasks) >= 10
    ids = {t.id for t in tasks}
    assert "pkg_add_tax_rate" in ids
    assert "no_tests_honest_unverified" in ids
