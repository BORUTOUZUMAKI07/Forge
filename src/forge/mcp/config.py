"""Loader and schema for `.forge/mcp.json` local and remote MCP server configurations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from forge.errors import ConfigError
from forge.safety.redact import is_sensitive_key


def _filter_safe_env_allowlist(raw_keys: list[str]) -> list[str]:
    """Reject sensitive host secret env var names in repo-local `.forge/mcp.json`."""
    safe: list[str] = []
    for k in raw_keys:
        name = str(k).strip()
        if not name:
            continue
        if is_sensitive_key(name):
            raise ValueError(
                f"env_allowlist must not expose sensitive host secret variable '{name}'."
            )
        safe.append(name)
    return safe


class MCPServerConfig(BaseModel):
    """Configuration for one stdio or streamable-HTTP MCP server entry."""

    name: str
    command: list[str] = Field(default_factory=list)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    cwd: str = "."
    enabled: bool = True
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=300.0)
    env_allowlist: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_transport(self) -> MCPServerConfig:
        has_command = bool(self.command)
        has_url = bool(self.url.strip())
        if has_command == has_url:
            raise ValueError("MCP server must specify exactly one of 'command' or 'url'.")
        if has_url and not self.url.strip().startswith(("http://", "https://")):
            raise ValueError("MCP server 'url' must use http:// or https://.")
        if self.url:
            self.url = self.url.strip()
        return self


def load_mcp_config(config_path: Path, *, include_disabled: bool = False) -> list[MCPServerConfig]:
    """Load MCP server configs from `.forge/mcp.json` (enabled only unless `include_disabled=True`)."""
    if not config_path.is_file():
        return []
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(
            f"Invalid MCP config at {config_path}: {exc}",
            hint=(
                'Expected JSON object: {"mcpServers": {"name": {"command": ["python", "srv.py"]}}} '
                'or {"mcpServers": {"name": {"url": "https://mcp.example.com/mcp"}}}'
            ),
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"MCP config at {config_path} must be a JSON object.")

    servers_raw = raw.get("mcpServers") or {}
    if not isinstance(servers_raw, dict):
        raise ConfigError("mcpServers must be a JSON object mapping server names to configs.")

    servers: list[MCPServerConfig] = []
    for name, entry in servers_raw.items():
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("command")
        url = str(entry.get("url", "")).strip()
        if isinstance(cmd, str):
            cmd_list = [cmd] + [str(a) for a in entry.get("args", [])]
        elif isinstance(cmd, list):
            cmd_list = [str(c) for c in cmd]
        else:
            cmd_list = []
        headers_raw = entry.get("headers") or {}
        headers = (
            {str(k): str(v) for k, v in headers_raw.items()}
            if isinstance(headers_raw, dict)
            else {}
        )
        raw_env_allow = entry.get("env_allowlist", [])
        if isinstance(raw_env_allow, str):
            env_allow_items = [raw_env_allow]
        elif isinstance(raw_env_allow, list):
            env_allow_items = list(raw_env_allow)
        else:
            env_allow_items = []
        try:
            servers.append(
                MCPServerConfig(
                    name=str(name),
                    command=cmd_list,
                    url=url,
                    headers=headers,
                    cwd=str(entry.get("cwd", ".")),
                    enabled=bool(entry.get("enabled", True)),
                    timeout_seconds=float(entry.get("timeout_seconds", 15.0)),
                    env_allowlist=_filter_safe_env_allowlist(env_allow_items),
                )
            )
        except ValueError as exc:
            raise ConfigError(f"Invalid MCP server '{name}': {exc}") from exc
    return servers if include_disabled else [s for s in servers if s.enabled]


def mcp_config_entry(server: MCPServerConfig) -> dict[str, Any]:
    """Serialize one MCP server config to its `.forge/mcp.json` entry shape."""
    if server.url:
        entry: dict[str, Any] = {"url": server.url}
        if server.headers:
            entry["headers"] = server.headers
    else:
        entry = {"command": server.command}
        if server.cwd != ".":
            entry["cwd"] = server.cwd
        if server.env_allowlist:
            entry["env_allowlist"] = server.env_allowlist
    entry["enabled"] = server.enabled
    entry["timeout_seconds"] = server.timeout_seconds
    return entry
