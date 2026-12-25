"""Adapter mounting MCP server tools, resources, and prompts into Forge's ToolRegistry."""

from __future__ import annotations

from typing import Any, Protocol

from forge.tools.base import Tool, ToolContext
from forge.tools.registry import ToolRegistry
from forge.types import ToolResult


class MCPClientProtocol(Protocol):
    """Common surface implemented by both stdio and streamable-HTTP MCP clients."""

    def start(self) -> dict[str, Any]: ...

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def list_resources(self) -> list[dict[str, Any]]: ...

    def read_resource(self, uri: str) -> dict[str, Any]: ...

    def list_prompts(self) -> list[dict[str, Any]]: ...

    def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]: ...


class MCPToolAdapter(Tool):
    """Wraps one MCP server capability as a first-class Forge Tool."""

    def __init__(
        self,
        *,
        client: MCPClientProtocol,
        tool_name: str,
        description: str,
        schema: dict[str, Any] | None = None,
        namespace: str = "mcp",
        invoke: Any = None,
    ) -> None:
        self._client = client
        self._remote_name = tool_name
        self.name = f"{namespace}_{tool_name}" if namespace else tool_name
        self.description = description or f"MCP tool '{tool_name}'"
        self._schema = schema or {"type": "object", "properties": {}}
        self._invoke = invoke
        self.mutating = False

    def input_schema(self) -> dict[str, Any]:
        return self._schema

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del ctx
        if self._invoke is not None:
            result = self._invoke(self._client, args)
        else:
            result = self._client.call_tool(self._remote_name, args)
        if isinstance(result, dict) and result.get("isError") is True:
            content = result.get("content")
            err_msg = str(content)[:400] if content else "MCP tool reported isError=true"
            return ToolResult(ok=False, data=result, error=err_msg)
        return ToolResult(ok=True, data=result)


def capability_enabled(capabilities: dict[str, Any] | None, key: str) -> bool:
    """Gate an MCP feature on its advertised server capability.

    - None or empty dict: unknown/minimal server -> probe best-effort.
    - Non-empty capability object: only mount features explicitly advertised.
    - Explicit false/null value: disabled.
    """
    if capabilities is None or len(capabilities) == 0:
        return True
    if key not in capabilities:
        return False
    value = capabilities[key]
    return value is not False and value is not None


def _mount_adapter(registry: ToolRegistry, adapter: MCPToolAdapter) -> None:
    # Never overwrite a core Forge tool or a previously mounted adapter.
    if registry.get(adapter.name) is None:
        registry.register(adapter)


def mount_mcp_tools(
    registry: ToolRegistry,
    client: MCPClientProtocol,
    *,
    namespace: str = "mcp",
    capabilities: dict[str, Any] | None = None,
) -> list[str]:
    """Discover tools on a started MCP client and register them in `registry`."""
    if not capability_enabled(capabilities, "tools"):
        return []
    mounted: list[str] = []
    for spec in client.list_tools():
        remote_name = str(spec.get("name", "")).strip()
        if not remote_name:
            continue
        adapter = MCPToolAdapter(
            client=client,
            tool_name=remote_name,
            description=str(spec.get("description", "")),
            schema=spec.get("inputSchema") if isinstance(spec.get("inputSchema"), dict) else None,
            namespace=namespace,
        )
        _mount_adapter(registry, adapter)
        mounted.append(adapter.name)
    return mounted


def mount_mcp_capabilities(
    registry: ToolRegistry,
    client: MCPClientProtocol,
    *,
    namespace: str = "mcp",
    capabilities: dict[str, Any] | None = None,
) -> list[str]:
    """Mount tools plus read-only resources/prompts tools allowed by server capabilities."""
    mounted = mount_mcp_tools(registry, client, namespace=namespace, capabilities=capabilities)

    if capability_enabled(capabilities, "resources"):
        resource_specs: list[tuple[str, str, dict[str, Any], Any]] = [
            (
                "list_resources",
                "List MCP resources exposed by the server.",
                {"type": "object", "properties": {}},
                lambda c, _a: c.list_resources(),
            ),
            (
                "read_resource",
                "Read one MCP resource by URI.",
                {
                    "type": "object",
                    "properties": {"uri": {"type": "string"}},
                    "required": ["uri"],
                },
                lambda c, a: c.read_resource(str(a.get("uri", ""))),
            ),
        ]
        for tool_name, description, schema, invoke in resource_specs:
            adapter = MCPToolAdapter(
                client=client,
                tool_name=tool_name,
                description=description,
                schema=schema,
                namespace=namespace,
                invoke=invoke,
            )
            _mount_adapter(registry, adapter)
            mounted.append(adapter.name)

    if capability_enabled(capabilities, "prompts"):
        prompt_specs: list[tuple[str, str, dict[str, Any], Any]] = [
            (
                "list_prompts",
                "List MCP prompt templates exposed by the server.",
                {"type": "object", "properties": {}},
                lambda c, _a: c.list_prompts(),
            ),
            (
                "get_prompt",
                "Render an MCP prompt template by name.",
                {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "arguments": {"type": "object"},
                    },
                    "required": ["name"],
                },
                lambda c, a: c.get_prompt(
                    str(a.get("name", "")),
                    a.get("arguments") if isinstance(a.get("arguments"), dict) else None,
                ),
            ),
        ]
        for tool_name, description, schema, invoke in prompt_specs:
            adapter = MCPToolAdapter(
                client=client,
                tool_name=tool_name,
                description=description,
                schema=schema,
                namespace=namespace,
                invoke=invoke,
            )
            _mount_adapter(registry, adapter)
            mounted.append(adapter.name)

    return mounted


__all__ = [
    "MCPClientProtocol",
    "MCPToolAdapter",
    "capability_enabled",
    "mount_mcp_capabilities",
    "mount_mcp_tools",
]
