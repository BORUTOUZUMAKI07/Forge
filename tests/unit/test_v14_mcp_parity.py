"""P1 MCP parity tests: HTTP session/resumability, OAuth refresh, enable/disable, resources/prompts."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.errors import ConfigError
from forge.mcp.config import MCPServerConfig, load_mcp_config
from forge.mcp.http_client import MCPHttpClient
from forge.mcp.manager import MCPManager, save_mcp_server, set_mcp_server_enabled
from forge.mcp.oauth import load_mcp_token_entry, refresh_access_token, save_mcp_token

runner = CliRunner()


def test_mcp_http_session_id_sse_resume_delete_and_reconnect() -> None:
    seen_headers: list[dict[str, str]] = []
    deleted = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deleted
        seen_headers.append(dict(request.headers))
        if request.method == "DELETE":
            assert request.headers.get("mcp-session-id") == "sess-abc-1"
            deleted = True
            return httpx.Response(204)
        if request.method == "GET":
            assert request.headers.get("last-event-id") == "ev-1"
            stream = 'id: ev-2\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":50}}\n\n'
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=stream.encode("utf-8"),
            )
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-abc-1"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    },
                },
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}}
        )

    client = MCPHttpClient(
        "https://mcp.example.com/mcp",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    client.start()
    assert client.session_id == "sess-abc-1"
    assert client.list_tools() == []
    assert seen_headers[-1].get("mcp-session-id") == "sess-abc-1"

    events = client.open_event_stream(last_event_id="ev-1")
    assert len(events) == 1
    assert client.last_event_id == "ev-2"
    assert events[0]["method"] == "notifications/progress"

    client.reconnect()
    assert client.session_id == "sess-abc-1"
    assert client.terminate_session() is True
    assert deleted is True


def test_oauth_refresh_token_preserves_non_rotated_refresh_token(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert b"grant_type=refresh_token" in request.content
        assert b"refresh_token=ref_old" in request.content
        return httpx.Response(
            200,
            json={"access_token": "tok_new_456", "token_type": "Bearer", "expires_in": 3600},
        )

    refreshed = refresh_access_token(
        token_endpoint="https://auth.example.com/token",
        client_id="forge-cli",
        refresh_token="ref_old",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert refreshed["access_token"] == "tok_new_456"
    assert refreshed["refresh_token"] == "ref_old"

    token_file = tmp_path / ".forge" / "mcp_tokens.json"
    save_mcp_token(token_file, "demo", refreshed)
    loaded = load_mcp_token_entry(token_file, "demo")
    assert loaded is not None
    assert loaded["access_token"] == "tok_new_456"
    assert loaded["refresh_token"] == "ref_old"

    with pytest.raises(ConfigError):
        refresh_access_token(
            token_endpoint="https://auth.example.com/token",
            client_id="forge-cli",
            refresh_token="  ",
        )


def test_mcp_enable_disable_health_resources_and_prompts(tmp_path: Path) -> None:
    server_script = tmp_path / "full_mcp.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        res = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}, 'resources': {}, 'prompts': {}}}\n"
        "    elif m == 'tools/list':\n"
        "        res = {'tools': [{'name': 'ping', 'description': 'Ping'}]}\n"
        "    elif m == 'resources/list':\n"
        "        res = {'resources': [{'uri': 'mem://note', 'name': 'Note', 'description': 'Sample'}]}\n"
        "    elif m == 'resources/read':\n"
        "        res = {'contents': [{'uri': 'mem://note', 'text': 'hello resource'}]}\n"
        "    elif m == 'prompts/list':\n"
        "        res = {'prompts': [{'name': 'review', 'description': 'Code review'}]}\n"
        "    elif m == 'prompts/get':\n"
        "        res = {'messages': [{'role': 'user', 'content': {'type': 'text', 'text': 'Review code'}}]}\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    mcp_path = tmp_path / ".forge" / "mcp.json"
    save_mcp_server(
        mcp_path,
        MCPServerConfig(name="full", command=[sys.executable, str(server_script)]),
    )

    # Disable and re-enable via CLI
    dis = runner.invoke(app, ["mcp", "disable", "full", "--repo", str(tmp_path)])
    assert dis.exit_code == 0, dis.stdout
    assert load_mcp_config(mcp_path) == []
    assert len(load_mcp_config(mcp_path, include_disabled=True)) == 1

    health_dis = runner.invoke(app, ["mcp", "health", "--repo", str(tmp_path), "--json"])
    assert health_dis.exit_code == 0
    assert json.loads(health_dis.stdout)["servers"][0]["status"] == "DISABLED"

    ena = runner.invoke(app, ["mcp", "enable", "full", "--repo", str(tmp_path)])
    assert ena.exit_code == 0, ena.stdout
    assert len(load_mcp_config(mcp_path)) == 1

    # Health shows transport + capabilities
    health = runner.invoke(app, ["mcp", "health", "--repo", str(tmp_path), "--json"])
    assert health.exit_code == 0
    srv = json.loads(health.stdout)["servers"][0]
    assert srv["status"] == "OK"
    assert srv["transport"] == "stdio"
    assert sorted(srv["capabilities"]) == ["prompts", "resources", "tools"]

    # Resource & prompt UX commands
    res_list = runner.invoke(app, ["mcp", "resources", "full", "--repo", str(tmp_path), "--json"])
    assert res_list.exit_code == 0
    assert json.loads(res_list.stdout)["resources"][0]["uri"] == "mem://note"

    res_read = runner.invoke(
        app, ["mcp", "resource-read", "full", "mem://note", "--repo", str(tmp_path), "--json"]
    )
    assert res_read.exit_code == 0
    assert json.loads(res_read.stdout)["contents"][0]["text"] == "hello resource"

    pr_list = runner.invoke(app, ["mcp", "prompts", "full", "--repo", str(tmp_path), "--json"])
    assert pr_list.exit_code == 0
    assert json.loads(pr_list.stdout)["prompts"][0]["name"] == "review"

    pr_get = runner.invoke(
        app, ["mcp", "prompt-get", "full", "review", "--repo", str(tmp_path), "--json"]
    )
    assert pr_get.exit_code == 0
    data: dict[str, Any] = json.loads(pr_get.stdout)
    assert data["messages"][0]["role"] == "user"

    assert set_mcp_server_enabled(mcp_path, "missing", True) is False
    assert MCPManager(mcp_path, repo_root=tmp_path).configured_servers()[0].name == "full"
