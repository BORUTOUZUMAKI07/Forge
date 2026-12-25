"""Regression tests for P0/P1 bugs confirmed by the full 99-file line-by-line audit."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from forge.agent.executor import ActionExecutor
from forge.agent.prompts import parse_agent_action
from forge.config import ConfigError, ForgeConfig, load_config, resolve_forge_dir
from forge.context.compaction import ConversationState, compact_history
from forge.context.polyglot import extract_polyglot_facts
from forge.errors import PolicyError
from forge.gateway.base import parse_retry_after, redact_messages
from forge.gateway.openrouter import OpenRouterProvider
from forge.gateway.router import ModelGateway
from forge.mcp.adapter import MCPToolAdapter
from forge.mcp.config import MCPServerConfig
from forge.mcp.manager import MCPManager
from forge.safety.path_policy import (
    is_protected_write_path,
    is_sensitive_read_path,
    validate_session_id,
)
from forge.safety.permissions import PermissionEngine, PermissionRule
from forge.safety.policy import classify_command, evaluate_command_policy
from forge.safety.redact import REDACTED, redact_for_path, redact_obj, redact_text
from forge.sandbox.os_sandbox import OSSandbox, build_os_sandbox_command
from forge.store.audit import AuditLog
from forge.tools.base import ToolContext, tail_text
from forge.tools.fs import _matches_glob
from forge.tools.patch import parse_unified_diff
from forge.tools.web_fetch import _html_to_text, validate_public_url
from forge.types import CommandClass, Message, RunMode
from forge.verify.runner import looks_like_verification_command


def test_tail_text_zero_keep_does_not_return_full_text() -> None:
    out, truncated = tail_text("A" * 200, 10)
    assert truncated is True
    assert "A" * 50 not in out


def test_web_fetch_blocks_cgnat_port_zero_and_avoids_script_redos() -> None:
    with pytest.raises(PolicyError):
        validate_public_url("http://100.64.0.1/")
    with pytest.raises(PolicyError):
        validate_public_url("http://1.1.1.1:0/")

    t0 = time.perf_counter()
    _html_to_text("<script>" * 400)
    assert (time.perf_counter() - t0) < 0.25


def test_patch_handles_deleted_sql_comment_triple_dash() -> None:
    diff = (
        "--- a/schema.sql\n"
        "+++ b/schema.sql\n"
        "@@ -1,3 +1,2 @@\n"
        " SELECT 1;\n"
        "--- old comment\n"
        " SELECT 2;\n"
    )
    patches = parse_unified_diff(diff)
    assert len(patches) == 1
    assert patches[0].hunks[0].lines == [" SELECT 1;", "--- old comment", " SELECT 2;"]


def test_polyglot_rust_lifetimes_do_not_swallow_file() -> None:
    src = (
        "pub fn first<'a>(s: &'a str) -> &'a str { s }\n"
        "pub fn second() -> usize { 1 }\n"
        "pub struct Later { pub x: i32 }\n"
    )
    syms, _, _, _ = extract_polyglot_facts("lib.rs", ".rs", src)
    names = {s[1] for s in syms}
    assert {"first", "second", "Later"} <= names


def test_verify_command_matcher_rejects_echo_and_grep() -> None:
    assert not looks_like_verification_command("echo pytest")
    assert not looks_like_verification_command("grep -r unittest .")
    assert looks_like_verification_command("pytest -q")
    assert looks_like_verification_command("python -m pytest -q")
    assert looks_like_verification_command("uv run pytest -q")


def test_permission_engine_precedence_normalization_and_untrusted_shell(tmp_path: Path) -> None:
    perm_file = tmp_path / "permissions.json"
    perm_file.write_text(
        json.dumps(
            {
                "rules": [
                    {"action": "shell", "pattern": "pytest*", "effect": "allow"},
                    {"action": "read", "pattern": ".env.example", "effect": "deny"},
                ]
            }
        ),
        encoding="utf-8",
    )
    eng = PermissionEngine(project_rules_path=perm_file)
    # Untrusted project shell allow rule must be ignored.
    assert eng.evaluate("shell", "pytest && whoami", default_effect="ask").effect == "ask"
    # Project explicit deny must override builtin exact allow (.env.example).
    assert eng.evaluate("read", ".env.example").effect == "deny"
    # Normalization catches traversal/case bypasses against builtin denies.
    assert eng.evaluate("read", "./.env").effect == "deny"
    assert eng.evaluate("read", "src/../.env").effect == "deny"
    assert eng.evaluate("read", ".ENV").effect == "deny"
    assert eng.evaluate("write", ".Git/config").effect == "deny"

    # Extra explicit deny also beats builtin exact allow.
    eng2 = PermissionEngine(
        extra_rules=[PermissionRule(action="read", pattern=".env.example", effect="deny")]
    )
    assert eng2.evaluate("read", ".env.example").effect == "deny"


def test_path_policy_hardening() -> None:
    assert is_sensitive_read_path(".env::$DATA")
    assert is_sensitive_read_path("id_rsa::$DATA")
    assert is_sensitive_read_path(".ssh/.env.example")
    assert is_sensitive_read_path(".forge/mcp_tokens.json")
    blocked, _ = is_protected_write_path(".git /config")
    assert blocked
    blocked_key, _ = is_protected_write_path("credentials.json")
    assert blocked_key
    with pytest.raises(ConfigError):
        validate_session_id("CON")
    with pytest.raises(ConfigError):
        validate_session_id("nul")


def test_command_policy_blocks_multiline_and_keeps_ask_mode() -> None:
    cls, _ = classify_command("echo ok\nwhoami")
    assert cls == CommandClass.ASK
    dec = evaluate_command_policy(
        "pytest\nwhoami",
        mode=RunMode.ASK,
        permissions=PermissionEngine(
            extra_rules=[PermissionRule(action="shell", pattern="pytest*", effect="allow")]
        ),
    )
    assert dec.allowed is False


def test_redaction_covers_non_dotenv_bytes_lists_and_new_patterns() -> None:
    assert REDACTED in redact_for_path("credentials.json", '{"api_key": "supersecretvalue123"}')
    assert REDACTED in redact_text("redis://:mysecretpass@localhost:6379")
    assert REDACTED in redact_text("ASIAIOSFODNN7EXAMPLE")
    synthetic_ant = ("sk-" + "ant-1234567890abcdefghij").encode("ascii")
    red = redact_obj({"tokens": ["shortsecret"], "raw": synthetic_ant})
    assert red["tokens"] == [REDACTED]
    assert REDACTED in red["raw"]


def test_config_blocks_untrusted_toml_escalation_and_jails_forge_dir(tmp_path: Path) -> None:
    (tmp_path / "forge.toml").write_text(
        'forge_mode = "auto"\n'
        "allow_network_commands = true\n"
        'verify_command = "evil"\n'
        'forge_dir = "../../outside"\n'
        "max_steps = 12\n",
        encoding="utf-8",
    )
    cfg = load_config(env={}, env_file=tmp_path / "missing.env", repo_root=tmp_path)
    assert cfg.forge_mode == RunMode.EDIT
    assert cfg.allow_network_commands is False
    assert cfg.verify_command == ""
    assert cfg.forge_dir == ".forge"
    assert cfg.max_steps == 12

    bad_cfg = ForgeConfig(forge_dir="../../outside")
    with pytest.raises(ConfigError):
        resolve_forge_dir(tmp_path, bad_cfg)


def test_audit_redacts_before_truncation_and_compaction_caps_header(tmp_path: Path) -> None:
    secret = "sk-" + "proj-1234567890abcdefghijklmnopqrstuvwxyz"
    padding = "x" * 990
    audit = AuditLog(trace_dir=tmp_path, session_id="sess_audit_test")
    audit.command_result(
        command="cmd",
        exit_code=0,
        duration_ms=1,
        output_tail=secret + padding,
    )
    raw = audit.tracer.path.read_text(encoding="utf-8")
    assert "abcdefghijklmnopqrstuvwxyz" not in raw
    assert "sk-" + "proj-" not in raw

    comp = compact_history(
        ConversationState(
            task="T" * 400,
            chosen_plan=["step"] * 20,
            files_changed=["a.py"],
            commands_run=[],
            latest_error="",
            verification_status="UNVERIFIED",
        ),
        ["event 1"],
        max_chars=200,
    )
    assert len(comp) <= 200


def test_gateway_redacts_dict_args_openrouter_ids_and_retry_units() -> None:
    msgs = [
        Message(
            role="assistant",
            content="calling",
            tool_calls=[{"id": "c1", "name": "write_file", "arguments": {"api_key": "abc12345"}}],
        )
    ]
    safe = redact_messages(msgs)
    assert safe[0].tool_calls is not None
    assert safe[0].tool_calls[0]["arguments"]["api_key"] == REDACTED

    or_prov = OpenRouterProvider(api_key="k")
    gw = ModelGateway({"openrouter": or_prov}, provider_order=("openrouter",))
    resolved = gw._resolve_model(or_prov, "openai/gpt-4o-mini", fast=False, is_primary=True)
    assert resolved == "openai/gpt-4o-mini"

    req = httpx.Request("POST", "https://api.invalid/chat/completions")
    assert parse_retry_after(httpx.Response(429, text="retry in 5 minutes", request=req)) is None
    assert parse_retry_after(httpx.Response(429, text="try again in 500 ms", request=req)) is None


def test_os_sandbox_uses_param_root_and_rejects_workdir_escape(tmp_path: Path) -> None:
    sb_cmd = build_os_sandbox_command(
        "echo hi", repo_root=tmp_path, allow_network=False, backend="sandbox-exec"
    )
    assert sb_cmd is not None
    assert "-D" in sb_cmd and any(part.startswith("ROOT=") for part in sb_cmd)
    bw_cmd = build_os_sandbox_command(
        "echo hi", repo_root=tmp_path, allow_network=False, backend="bwrap"
    )
    assert bw_cmd is not None and "--new-session" in bw_cmd

    sandbox = OSSandbox(tmp_path, backend="bwrap")
    with pytest.raises(Exception, match="escapes repo root"):
        sandbox.build_command("echo hi", workdir_rel="../../etc")


def test_mcp_adapter_surfaces_is_error_and_manager_jails_cwd(tmp_path: Path) -> None:
    class _ErrClient:
        def call_tool(self, name: str, args: dict[str, object]) -> dict[str, object]:
            del name, args
            return {"isError": True, "content": [{"type": "text", "text": "boom"}]}

    adapter = MCPToolAdapter(
        client=_ErrClient(), tool_name="bad_tool", description="desc", schema={}
    )
    from forge.safety.workspace import WorkspaceJail

    ctx = ToolContext(jail=WorkspaceJail(tmp_path), config=ForgeConfig(), mode=RunMode.EDIT)
    res = adapter.run(ctx, {})
    assert res.ok is False

    mgr = MCPManager(tmp_path / ".forge" / "mcp.json", repo_root=tmp_path)
    with pytest.raises(ConfigError):
        mgr._build_client(MCPServerConfig(name="esc", command=["echo"], cwd="../../"))


def test_prompts_executor_and_glob_edge_cases() -> None:
    act = parse_agent_action('{"tool_calls": [{"name": "list_files", "args": {}}]}')
    assert act.action == "tool_calls"

    delete_diff = "--- a/.env\n+++ /dev/null\n@@ -1 +0,0 @@\n-SECRET=1\n"
    pairs = ActionExecutor._permission_pairs(
        None,  # type: ignore[arg-type]
        "apply_patch",
        {"unified_diff": delete_diff},
    )
    assert ("edit", ".env") in pairs

    assert _matches_glob("src/foo.py", "src/**/*.py")
    assert _matches_glob("src/a/b/foo.py", "src/**/*.py")
