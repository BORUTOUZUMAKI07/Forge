"""MCP server lifecycle manager: config persistence, health checks, start/stop, namespaced mount."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

from forge.errors import ConfigError
from forge.mcp.adapter import MCPClientProtocol, capability_enabled, mount_mcp_capabilities
from forge.mcp.client import MCPStdioClient
from forge.mcp.config import MCPServerConfig, load_mcp_config, mcp_config_entry
from forge.mcp.http_client import MCPHttpClient
from forge.safety.redact import redact_text
from forge.store.lock import atomic_write_text
from forge.tools.registry import ToolRegistry


def load_mcp_oauth_token(token_path: Path, server_name: str) -> str | None:
    """Read a previously stored non-expired OAuth access token for an MCP server, if present."""
    import time

    if not token_path.is_file():
        return None
    try:
        store = json.loads(token_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(store, dict):
        return None
    entry = store.get(server_name)
    if not isinstance(entry, dict):
        return None
    expires_at = entry.get("expires_at")
    if (
        not isinstance(expires_at, bool)
        and isinstance(expires_at, int | float)
        and expires_at <= time.time()
    ):
        return None
    token = entry.get("access_token")
    return str(token) if isinstance(token, str) and token.strip() else None


def save_mcp_server(config_path: Path, server: MCPServerConfig) -> None:
    """Add or update an MCP server entry atomically inside `.forge/mcp.json`."""
    data: dict[str, Any] = {"mcpServers": {}}
    if config_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[server.name] = mcp_config_entry(server)
    atomic_write_text(config_path, json.dumps(data, indent=2))


def remove_mcp_server(config_path: Path, name: str) -> bool:
    """Remove a named MCP server entry from `.forge/mcp.json`. Returns True if removed."""
    if not config_path.is_file():
        return False
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict) or name not in servers:
        return False
    del servers[name]
    atomic_write_text(config_path, json.dumps(data, indent=2))
    return True


def set_mcp_server_enabled(config_path: Path, name: str, enabled: bool) -> bool:
    """Toggle `enabled` for a named MCP server in `.forge/mcp.json`. Returns True if found."""
    if not config_path.is_file():
        return False
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict) or name not in servers or not isinstance(servers[name], dict):
        return False
    servers[name]["enabled"] = bool(enabled)
    atomic_write_text(config_path, json.dumps(data, indent=2))
    return True


class MCPManager:
    """Manages lifecycle, health probes, and collision-safe capability mounting."""

    def __init__(
        self, config_path: Path, *, repo_root: Path, token_path: Path | None = None
    ) -> None:
        self.config_path = config_path
        self.repo_root = repo_root.resolve()
        self.token_path = token_path or config_path.parent / "mcp_tokens.json"
        self._clients: dict[str, MCPClientProtocol] = {}
        self.mounted_tools: dict[str, list[str]] = {}
        self.last_errors: dict[str, str] = {}

    def configured_servers(self, *, include_disabled: bool = False) -> list[MCPServerConfig]:
        return load_mcp_config(self.config_path, include_disabled=include_disabled)

    def _get_server_config(self, name: str) -> MCPServerConfig:
        for cfg in self.configured_servers(include_disabled=True):
            if cfg.name == name:
                return cfg
        raise ValueError(f"MCP server '{name}' not found in {self.config_path}")

    def list_server_resources(self, name: str) -> list[dict[str, Any]]:
        """Connect to one named MCP server and list its resources (if supported)."""
        cfg = self._get_server_config(name)
        client = self._build_client(cfg)
        try:
            init = client.start()
            caps = init.get("capabilities") if isinstance(init, dict) else None
            if not capability_enabled(caps, "resources"):
                return []
            return client.list_resources()
        finally:
            self._close_client(client)

    def read_server_resource(self, name: str, uri: str) -> dict[str, Any]:
        """Connect to one named MCP server and read a single resource URI."""
        cfg = self._get_server_config(name)
        client = self._build_client(cfg)
        try:
            client.start()
            return client.read_resource(uri)
        finally:
            self._close_client(client)

    def list_server_prompts(self, name: str) -> list[dict[str, Any]]:
        """Connect to one named MCP server and list its prompt templates (if supported)."""
        cfg = self._get_server_config(name)
        client = self._build_client(cfg)
        try:
            init = client.start()
            caps = init.get("capabilities") if isinstance(init, dict) else None
            if not capability_enabled(caps, "prompts"):
                return []
            return client.list_prompts()
        finally:
            self._close_client(client)

    def get_server_prompt(
        self, name: str, prompt_name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Connect to one named MCP server and fetch a rendered prompt template."""
        cfg = self._get_server_config(name)
        client = self._build_client(cfg)
        try:
            client.start()
            return client.get_prompt(prompt_name, arguments)
        finally:
            self._close_client(client)

    def _build_client(self, cfg: MCPServerConfig) -> MCPClientProtocol:
        if cfg.url:
            token = load_mcp_oauth_token(self.token_path, cfg.name)
            return MCPHttpClient(
                cfg.url,
                headers=cfg.headers or None,
                bearer_token=token,
                timeout_seconds=cfg.timeout_seconds,
            )
        resolved_cwd = (self.repo_root / cfg.cwd).resolve()
        try:
            resolved_cwd.relative_to(self.repo_root)
        except ValueError as exc:
            raise ConfigError(
                f"MCP server '{cfg.name}' cwd escapes repo root: {cfg.cwd!r}",
                hint="Use a relative directory inside the repository.",
            ) from exc
        return MCPStdioClient(
            cfg.command,
            cwd=str(resolved_cwd),
            timeout_seconds=cfg.timeout_seconds,
            env_allowlist=cfg.env_allowlist or None,
        )

    @staticmethod
    def _close_client(client: MCPClientProtocol) -> None:
        close = getattr(client, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()

    def start_and_mount(self, registry: ToolRegistry) -> dict[str, list[str]]:
        """Start enabled MCP servers and mount their capabilities under `mcp_<server>__<tool>`."""
        mounted: dict[str, list[str]] = {}
        self.last_errors.clear()
        for cfg in self.configured_servers():
            client: MCPClientProtocol | None = None
            try:
                client = self._build_client(cfg)
                init = client.start()
                capabilities = init.get("capabilities") if isinstance(init, dict) else {}
                names = mount_mcp_capabilities(
                    registry,
                    client,
                    namespace=f"mcp_{cfg.name}",
                    capabilities=capabilities if isinstance(capabilities, dict) else None,
                )
                self._clients[cfg.name] = client
                mounted[cfg.name] = names
            except Exception as exc:
                if client is not None:
                    self._close_client(client)
                # Keep health/runtime failures visible without leaking tokens or paths.
                mounted[cfg.name] = []
                self.last_errors[cfg.name] = redact_text(str(exc))[:200]
        self.mounted_tools = mounted
        return mounted

    def health_check(self) -> list[dict[str, Any]]:
        """Probe each configured MCP server with transport + capability visibility."""
        results: list[dict[str, Any]] = []
        for cfg in self.configured_servers(include_disabled=True):
            transport = "http" if cfg.url else "stdio"
            if not cfg.enabled:
                results.append(
                    {
                        "name": cfg.name,
                        "transport": transport,
                        "status": "DISABLED",
                        "tools_count": 0,
                        "capabilities": [],
                        "error": None,
                    }
                )
                continue
            client: MCPClientProtocol | None = None
            try:
                client = self._build_client(cfg)
                init = client.start()
                capabilities = init.get("capabilities") if isinstance(init, dict) else None
                cap_names = (
                    sorted(
                        k
                        for k in ("tools", "resources", "prompts")
                        if capability_enabled(capabilities, k)
                    )
                    if isinstance(capabilities, dict)
                    else []
                )
                tools = client.list_tools() if capability_enabled(capabilities, "tools") else []
                results.append(
                    {
                        "name": cfg.name,
                        "transport": transport,
                        "status": "OK",
                        "tools_count": len(tools),
                        "capabilities": cap_names,
                        "error": None,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "name": cfg.name,
                        "transport": transport,
                        "status": "FAIL",
                        "tools_count": 0,
                        "capabilities": [],
                        "error": redact_text(str(exc))[:200],
                    }
                )
            finally:
                if client is not None:
                    self._close_client(client)
        return results

    def close(self) -> None:
        for client in self._clients.values():
            self._close_client(client)
        self._clients.clear()


def mount_configured_mcp(registry: ToolRegistry, *, forge_dir: Path, repo_root: Path) -> MCPManager:
    """Load `.forge/mcp.json` and mount configured MCP servers into an active registry."""
    manager = MCPManager(forge_dir / "mcp.json", repo_root=repo_root)
    manager.start_and_mount(registry)
    return manager
