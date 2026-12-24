"""Tests for v8 parity additions: Gemini/Ollama tools, SSE tool deltas, MCP HTTP, unified policy, secret scan."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx

from forge.gateway.capabilities import get_capabilities
from forge.gateway.gemini import GeminiProvider
from forge.gateway.ollama import OllamaProvider
from forge.gateway.sse import stream_openai_with_tools
from forge.mcp.http_client import MCPHttpClient
from forge.safety.permissions import PermissionEngine, PermissionRule
from forge.safety.policy import evaluate_command_policy
from forge.types import CommandClass, Message, RunMode


def test_gemini_and_ollama_native_tool_calling() -> None:
    assert get_capabilities("gemini").supports_tools is True
    assert get_capabilities("ollama").supports_tools is True

    spec = [
        {
            "name": "read_file",
            "description": "Read file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]

    def gem_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert "tools" in body and "functionDeclarations" in body["tools"][0]
        return httpx.Response(
            200,
            json={
                "responseId": "g-1",
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Reading"},
                                {"functionCall": {"name": "read_file", "args": {"path": "x.py"}}},
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 8,
                    "totalTokenCount": 20,
                },
            },
        )

    gem = GeminiProvider(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(gem_handler)),
    )
    gresp, gcalls = gem.complete_with_tools([Message(role="user", content="Read x.py")], spec)
    assert gresp.total_tokens == 20
    assert len(gcalls) == 1 and gcalls[0].name == "read_file"
    assert gcalls[0].arguments == {"path": "x.py"}

    def oll_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert "tools" in body
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5-coder:7b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "y.py"}}}
                    ],
                },
                "prompt_eval_count": 10,
                "eval_count": 5,
            },
        )

    oll = OllamaProvider(
        model="qwen2.5-coder:7b",
        client=httpx.Client(transport=httpx.MockTransport(oll_handler)),
    )
    oresp, ocalls = oll.complete_with_tools([Message(role="user", content="Read y.py")], spec)
    assert oresp.total_tokens == 15
    assert oresp.cost_usd == 0.0
    assert len(ocalls) == 1 and ocalls[0].arguments == {"path": "y.py"}


def test_stream_openai_assembles_tool_call_deltas() -> None:
    sse_lines = [
        'data: {"id":"s1","model":"gpt-4o-mini","choices":[{"delta":{"content":"Hi "}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_7","function":{"name":"read_","arguments":"{\\"path\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"file","arguments":" \\"a.py\\"}"}}]}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":6,"total_tokens":16}}',
        "data: [DONE]",
    ]
    body = ("\n".join(sse_lines) + "\n").encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    deltas: list[str] = []
    resp, calls = stream_openai_with_tools(
        provider_name="openai",
        url="https://api.openai.com/v1/chat/completions",
        headers={"Authorization": "Bearer test"},
        payload={"model": "gpt-4o-mini", "messages": []},
        messages=[Message(role="user", content="hi")],
        chosen_model="gpt-4o-mini",
        timeout_seconds=10.0,
        on_delta=deltas.append,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        raise_http_error=lambda r: (_ for _ in ()).throw(RuntimeError(str(r.status_code))),
    )
    assert "".join(deltas) == "Hi "
    assert resp.total_tokens == 16
    assert len(calls) == 1
    assert calls[0] == {"id": "call_7", "name": "read_file", "arguments": {"path": "a.py"}}


def test_mcp_http_client_resources_prompts_and_auth() -> None:
    seen_auth: list[str] = []
    seen_notifications: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        req = json.loads(request.content.decode("utf-8"))
        method = req["method"]
        if "id" not in req:
            seen_notifications.append(method)
            return httpx.Response(202)
        result_map: dict[str, Any] = {
            "initialize": {"capabilities": {}},
            "tools/list": {"tools": [{"name": "ping"}]},
            "resources/list": {"resources": [{"uri": "file:///README.md"}]},
            "resources/read": {"contents": [{"text": "hello"}]},
            "prompts/list": {"prompts": [{"name": "review"}]},
            "prompts/get": {"messages": [{"role": "user", "content": "Review diff"}]},
        }
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": req["id"], "result": result_map[method]}
        )

    client = MCPHttpClient(
        "https://mcp.example.com/rpc",
        bearer_token="tok-demo",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert client.initialize() == {"capabilities": {}}
    assert client.list_tools() == [{"name": "ping"}]
    assert client.list_resources() == [{"uri": "file:///README.md"}]
    assert client.read_resource("file:///README.md")["contents"][0]["text"] == "hello"
    assert client.list_prompts() == [{"name": "review"}]
    assert client.get_prompt("review")["messages"][0]["content"] == "Review diff"
    assert seen_notifications == ["notifications/initialized"]
    assert all(a == "Bearer tok-demo" for a in seen_auth)


def test_unified_shell_policy_honors_permission_engine() -> None:
    perms = PermissionEngine(
        extra_rules=[
            PermissionRule(
                action="shell",
                pattern="pytest*",
                effect="deny",
                source="project:deny-pytest",
                reason="disabled in test",
            ),
            PermissionRule(
                action="shell",
                pattern="echo ok",
                effect="allow",
                source="project:allow-echo",
                reason="trusted command",
            ),
        ]
    )
    denied = evaluate_command_policy("pytest -q", mode=RunMode.EDIT, permissions=perms)
    assert denied.allowed is False
    assert denied.command_class == CommandClass.BLOCKED
    assert "project:deny-pytest" in denied.reason

    allowed = evaluate_command_policy("echo ok", mode=RunMode.AUTO, permissions=perms)
    assert allowed.allowed is True
    assert "project:allow-echo" in allowed.reason


def test_secret_scanner_detects_env_and_key_patterns(tmp_path: Path) -> None:
    scanner_path = Path(".github/scripts/check_secrets.py").resolve()
    spec = importlib.util.spec_from_file_location("check_secrets", scanner_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    clean = tmp_path / "app.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("FOO=bar\n", encoding="utf-8")
    fake_pem = tmp_path / "key.txt"
    fake_pem.write_text("-----BEGIN " + "RSA PRIVATE KEY-----\n", encoding="utf-8")

    assert mod.scan_paths([clean], check_filenames=True) == []
    findings = mod.scan_paths([env_file, fake_pem], check_filenames=True)
    assert any("blocked sensitive env file" in f for f in findings)
    assert any("private-key-header" in f for f in findings)
