"""v11 MCP HTTP/config/manager/CLI runtime wiring and capability gating tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from forge.agent.loop import AgentRunner
from forge.cli import app
from forge.config import ForgeConfig
from forge.errors import ConfigError
from forge.mcp.adapter import mount_mcp_capabilities, mount_mcp_tools
from forge.mcp.config import MCPServerConfig, load_mcp_config
from forge.mcp.http_client import MCPHttpClient
from forge.mcp.manager import MCPManager, save_mcp_server
from forge.mcp.oauth import save_mcp_token
from forge.safety.workspace import WorkspaceJail
from forge.tools.base import ToolContext
from forge.tools.registry import ToolRegistry
from forge.types import FinalVerdict, RunMode, VerdictStatus

runner = CliRunner()


def _http_transport(
    calls: list[dict[str, Any]], *, capabilities: dict[str, Any] | None = None, sse: bool = False
) -> httpx.MockTransport:
    caps = (
        capabilities
        if capabilities is not None
        else {
            "tools": {},
            "resources": {},
            "prompts": {},
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        req = json.loads(request.content.decode("utf-8"))
        calls.append(
            {
                "method": req["method"],
                "headers": dict(request.headers),
            }
        )
        if "id" not in req:
            return httpx.Response(202)
        result_map: dict[str, Any] = {
            "initialize": {"protocolVersion": "2025-11-25", "capabilities": caps},
            "tools/list": {
                "tools": [{"name": "ping", "inputSchema": {"type": "object", "properties": {}}}]
            },
            "tools/call": {"content": [{"type": "text", "text": "pong"}]},
            "resources/list": {"resources": [{"uri": "file:///README.md"}]},
            "resources/read": {"contents": [{"text": "hello"}]},
            "prompts/list": {"prompts": [{"name": "review"}]},
            "prompts/get": {"messages": [{"role": "user", "content": "Review diff"}]},
        }
        body = {"jsonrpc": "2.0", "id": req["id"], "result": result_map[req["method"]]}
        if sse:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: message\ndata: {json.dumps(body)}\n\n",
            )
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


def _tool_ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(
        jail=WorkspaceJail(tmp_path),
        config=ForgeConfig(),
        mode=RunMode.ASK,
    )


def test_mcp_config_stdio_and_http_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / ".forge" / "mcp.json"
    save_mcp_server(
        path,
        MCPServerConfig(name="local", command=[sys.executable, "-m", "srv"], cwd="."),
    )
    save_mcp_server(
        path,
        MCPServerConfig(
            name="remote",
            url="https://mcp.example.com/mcp",
            headers={"X-Team": "forge"},
            timeout_seconds=8.0,
        ),
    )
    loaded = {s.name: s for s in load_mcp_config(path)}
    assert loaded["local"].command == [sys.executable, "-m", "srv"]
    assert loaded["local"].url == ""
    assert loaded["remote"].url == "https://mcp.example.com/mcp"
    assert loaded["remote"].headers == {"X-Team": "forge"}
    assert loaded["remote"].command == []

    with pytest.raises(ValueError, match="exactly one"):
        MCPServerConfig(name="bad", command=["x"], url="https://example.com")
    with pytest.raises(ValueError, match="exactly one"):
        MCPServerConfig(name="bad")
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_mcp_config(broken)


def test_http_client_handshake_sse_headers_and_protocol_version() -> None:
    calls: list[dict[str, Any]] = []
    client = MCPHttpClient(
        "https://mcp.example.com/mcp",
        headers={"X-Trace": "v11"},
        bearer_token="tok-demo",
        client=httpx.Client(transport=_http_transport(calls, sse=True)),
    )
    init = client.start()
    assert init["capabilities"]["tools"] == {}
    assert calls[0]["method"] == "initialize"
    assert calls[0]["headers"]["accept"] == "application/json, text/event-stream"
    assert calls[0]["headers"]["x-trace"] == "v11"
    assert calls[1]["method"] == "notifications/initialized"
    assert client.list_tools()[0]["name"] == "ping"
    assert calls[2]["headers"]["mcp-protocol-version"] == "2025-11-25"
    assert client.call_tool("ping")["content"][0]["text"] == "pong"
    client.close()


def test_capability_gating_mounts_only_advertised_features() -> None:
    calls: list[dict[str, Any]] = []
    client = MCPHttpClient(
        "https://mcp.example.com/mcp",
        client=httpx.Client(
            transport=_http_transport(
                calls, capabilities={"tools": {}, "resources": False, "prompts": {}}
            )
        ),
    )
    client.start()
    registry = ToolRegistry()
    mounted = mount_mcp_capabilities(
        registry, client, namespace="mcp_remote", capabilities=client.capabilities
    )
    assert mounted == [
        "mcp_remote_ping",
        "mcp_remote_list_prompts",
        "mcp_remote_get_prompt",
    ]
    assert registry.get("mcp_remote_read_resource") is None
    assert registry.invoke("mcp_remote_ping", _tool_ctx(Path("."))).ok is True
    assert registry.invoke("mcp_remote_get_prompt", _tool_ctx(Path(".")), {"name": "review"}).ok
    client.close()

    # Explicitly-disabled capability is blocked; empty/unknown capabilities probe best-effort.
    calls.clear()
    client2 = MCPHttpClient(
        "https://mcp.example.com/mcp",
        client=httpx.Client(transport=_http_transport(calls, capabilities={})),
    )
    client2.start()
    reg2 = ToolRegistry()
    assert mount_mcp_tools(reg2, client2, capabilities={"tools": False}) == []
    # Empty capabilities object => unknown/minimal server; probing is allowed.
    mounted2 = mount_mcp_tools(reg2, client2, capabilities={})
    assert mounted2 == ["mcp_ping"]
    client2.close()


def test_manager_loads_oauth_token_and_mounts_remote_capabilities(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    path = tmp_path / ".forge" / "mcp.json"
    save_mcp_server(
        path,
        MCPServerConfig(
            name="remote", url="https://mcp.example.com/mcp", headers={"X-App": "forge"}
        ),
    )
    token_path = tmp_path / ".forge" / "mcp_tokens.json"
    save_mcp_token(token_path, "remote", {"access_token": "tok-storage", "token_type": "Bearer"})

    manager = MCPManager(path, repo_root=tmp_path, token_path=token_path)
    manager._build_client = lambda cfg: MCPHttpClient(  # type: ignore[method-assign]
        cfg.url,
        headers=cfg.headers or None,
        bearer_token="tok-storage",
        client=httpx.Client(transport=_http_transport(calls)),
    )
    registry = ToolRegistry()
    try:
        mounted = manager.start_and_mount(registry)
        assert "mcp_remote_ping" in mounted["remote"]
        assert "mcp_remote_list_resources" in mounted["remote"]
        assert "mcp_remote_get_prompt" in mounted["remote"]
        assert calls[0]["headers"]["authorization"] == "Bearer tok-storage"
        assert calls[0]["headers"]["x-app"] == "forge"
        health = manager.health_check()
        assert health == [
            {
                "name": "remote",
                "transport": "http",
                "status": "OK",
                "tools_count": 1,
                "capabilities": ["prompts", "resources", "tools"],
                "error": None,
            }
        ]
    finally:
        manager.close()


def test_cli_mcp_add_url_and_list(tmp_path: Path) -> None:
    res = runner.invoke(
        app,
        [
            "mcp",
            "add",
            "remote",
            "--url",
            "https://mcp.example.com/mcp",
            "--header",
            "X-Team: forge",
            "--repo",
            str(tmp_path),
        ],
    )
    assert res.exit_code == 0, res.stdout
    listed = runner.invoke(app, ["mcp", "list", "--repo", str(tmp_path), "--json"])
    assert listed.exit_code == 0, listed.stdout
    servers = json.loads(listed.stdout)["servers"]
    assert len(servers) == 1
    assert servers[0]["url"] == "https://mcp.example.com/mcp"
    assert servers[0]["headers"] == {"X-Team": "forge"}

    bad = runner.invoke(
        app,
        [
            "mcp",
            "add",
            "bad",
            "python",
            "--url",
            "https://x.test",
            "--repo",
            str(tmp_path),
        ],
    )
    assert bad.exit_code == 5


def test_runtime_auto_mounts_configured_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    path = tmp_path / ".forge" / "mcp.json"
    save_mcp_server(
        path,
        MCPServerConfig(name="remote", url="https://mcp.example.com/mcp"),
    )
    monkeypatch.setattr(
        "forge.mcp.manager.MCPManager._build_client",
        lambda self, cfg: MCPHttpClient(
            cfg.url, client=httpx.Client(transport=_http_transport(calls))
        ),
    )
    seen_names: list[str] = []

    def fake_run(self: AgentRunner, *args: Any, **kwargs: Any) -> FinalVerdict:
        seen_names.extend(self.registry.names())
        return FinalVerdict(
            session_id="fake-session",
            status=VerdictStatus.VERIFIED_PASS,
            reason="fake",
        )

    monkeypatch.setattr(AgentRunner, "run", fake_run)
    res = runner.invoke(app, ["exec", "noop", "--repo", str(tmp_path), "--quiet"])
    assert res.exit_code == 0, res.stdout
    assert "mcp_remote_ping" in seen_names
    assert "mcp_remote_get_prompt" in seen_names
    assert calls[0]["method"] == "initialize"
