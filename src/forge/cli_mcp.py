"""MCP subcommand group (`forge mcp ...`) extracted from `forge.cli` for modularity."""

from __future__ import annotations

import json
import webbrowser
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from forge.config import ForgeConfig, load_config, resolve_forge_dir
from forge.errors import ConfigError
from forge.mcp.config import MCPServerConfig, load_mcp_config
from forge.mcp.manager import (
    MCPManager,
    remove_mcp_server,
    save_mcp_server,
    set_mcp_server_enabled,
)
from forge.mcp.oauth import (
    build_authorization_url,
    exchange_authorization_code,
    extract_code_and_state,
    generate_pkce_pair,
    load_mcp_token_entry,
    refresh_access_token,
    save_mcp_token,
    verify_oauth_state,
)
from forge.safety.redact import redact_obj, redact_text

mcp_app = typer.Typer(
    name="mcp",
    help="Inspect local MCP server configuration (.forge/mcp.json).",
    no_args_is_help=True,
)
_console = Console()


def _load_or_exit(*, repo_root: Path) -> ForgeConfig:
    try:
        return load_config(repo_root=repo_root)
    except ConfigError as exc:
        _console.print(f"[bold red]Configuration error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc


def _parse_mcp_headers(raw_headers: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in raw_headers or []:
        if ":" not in item:
            raise ConfigError(f"Invalid --header {item!r}; expected 'Name: Value'.")
        key, value = item.split(":", 1)
        if not key.strip():
            raise ConfigError(f"Invalid --header {item!r}; header name must not be empty.")
        headers[key.strip()] = value.strip()
    return headers


@mcp_app.command(name="list")
def mcp_list(
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    show_all: bool = typer.Option(False, "--all", help="Include disabled MCP servers."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List MCP servers configured in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    try:
        servers = load_mcp_config(mcp_path, include_disabled=show_all)
    except (ConfigError, ValueError) as exc:
        _console.print(f"[bold red]MCP config error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc

    if as_json:
        safe_servers = [redact_obj(s.model_dump()) for s in servers]
        typer.echo(json.dumps({"servers": safe_servers}, indent=2))
        return
    if not servers:
        _console.print(f"[dim]No MCP servers configured at {escape(str(mcp_path))}[/dim]")
        return

    table = Table(title=f"MCP Servers ({escape(str(mcp_path))})", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Transport")
    table.add_column("Enabled")
    table.add_column("Command / URL")
    table.add_column("CWD", style="dim")
    table.add_column("Timeout")
    for srv in servers:
        table.add_row(
            escape(srv.name),
            "http" if srv.url else "stdio",
            "[green]yes[/green]" if srv.enabled else "[dim]no[/dim]",
            escape(srv.url or " ".join(srv.command)),
            escape(srv.cwd if not srv.url else "-"),
            f"{srv.timeout_seconds:.1f}s",
        )
    _console.print(table)


@mcp_app.command(name="add")
def mcp_add(
    name: str = typer.Argument(..., help="Unique MCP server name."),
    command: list[str] | None = typer.Argument(
        None, help="Command and arguments to launch a stdio MCP server."
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    cwd: str = typer.Option(".", "--cwd", help="Working directory relative to repo."),
    timeout: float = typer.Option(15.0, "--timeout", help="Request timeout in seconds."),
    url: str | None = typer.Option(
        None, "--url", help="Streamable HTTP MCP endpoint URL (instead of a command)."
    ),
    header: list[str] | None = typer.Option(
        None,
        "--header",
        help="Extra HTTP header 'Name: Value' for remote servers (repeatable).",
    ),
) -> None:
    """Register or update a stdio or streamable-HTTP MCP server in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    cmd_list = list(command or [])
    if bool(cmd_list) == bool(url):
        _console.print("[bold red]Provide either a command or --url, not both.[/bold red]")
        raise typer.Exit(code=5)
    try:
        headers = _parse_mcp_headers(header)
        server = MCPServerConfig(
            name=name,
            command=cmd_list,
            url=url or "",
            headers=headers,
            cwd=cwd,
            timeout_seconds=timeout,
        )
    except (ConfigError, ValueError) as exc:
        _console.print(f"[bold red]MCP config error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    save_mcp_server(mcp_path, server)
    _console.print(f"[green]Saved MCP server '{escape(name)}' to {escape(str(mcp_path))}[/green]")


@mcp_app.command(name="remove")
def mcp_remove(
    name: str = typer.Argument(..., help="MCP server name to remove."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Remove an MCP server from `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if remove_mcp_server(mcp_path, name):
        _console.print(
            f"[green]Removed MCP server '{escape(name)}' from {escape(str(mcp_path))}[/green]"
        )
        return
    _console.print(
        f"[yellow]MCP server '{escape(name)}' not found in {escape(str(mcp_path))}[/yellow]"
    )
    raise typer.Exit(code=5)


@mcp_app.command(name="enable")
def mcp_enable(
    name: str = typer.Argument(..., help="MCP server name to enable."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Enable a configured MCP server in `.forge/mcp.json`."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if set_mcp_server_enabled(mcp_path, name, True):
        _console.print(f"[green]Enabled MCP server '{escape(name)}'[/green]")
        return
    _console.print(
        f"[yellow]MCP server '{escape(name)}' not found in {escape(str(mcp_path))}[/yellow]"
    )
    raise typer.Exit(code=5)


@mcp_app.command(name="disable")
def mcp_disable(
    name: str = typer.Argument(..., help="MCP server name to disable."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Disable a configured MCP server in `.forge/mcp.json` without removing it."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    if set_mcp_server_enabled(mcp_path, name, False):
        _console.print(f"[yellow]Disabled MCP server '{escape(name)}'[/yellow]")
        return
    _console.print(
        f"[yellow]MCP server '{escape(name)}' not found in {escape(str(mcp_path))}[/yellow]"
    )
    raise typer.Exit(code=5)


@mcp_app.command(name="health")
def mcp_health(
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Probe configured MCP servers (transport, status, tools, capabilities)."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    mcp_path = resolve_forge_dir(repo_root, config) / "mcp.json"
    manager = MCPManager(mcp_path, repo_root=repo_root)
    results = manager.health_check()
    if as_json:
        typer.echo(json.dumps({"servers": results}, indent=2))
        return
    if not results:
        _console.print(f"[dim]No MCP servers configured at {escape(str(mcp_path))}[/dim]")
        return
    table = Table(title="MCP Server Health", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Transport")
    table.add_column("Status")
    table.add_column("Tools")
    table.add_column("Capabilities")
    table.add_column("Error")
    for item in results:
        style = (
            "green"
            if item["status"] == "OK"
            else ("dim" if item["status"] == "DISABLED" else "red")
        )
        caps = ", ".join(item.get("capabilities") or []) or "-"
        table.add_row(
            escape(str(item["name"])),
            escape(str(item.get("transport", "-"))),
            f"[{style}]{escape(str(item['status']))}[/{style}]",
            escape(str(item["tools_count"])),
            escape(caps),
            escape(redact_text(str(item["error"] or ""))),
        )
    _console.print(table)


@mcp_app.command(name="login")
def mcp_login(
    name: str = typer.Argument(..., help="MCP server name to store token under."),
    authorize_url: str = typer.Option(..., "--authorize-url", help="OAuth 2.0 authorize URL."),
    token_url: str = typer.Option(..., "--token-url", help="OAuth 2.0 token endpoint URL."),
    client_id: str = typer.Option(..., "--client-id", help="OAuth client ID."),
    redirect_uri: str = typer.Option(
        "http://127.0.0.1:8765/callback", "--redirect-uri", help="OAuth redirect URI."
    ),
    scope: str = typer.Option("mcp:read mcp:tools", "--scope", help="Space-delimited OAuth scope."),
    code: str | None = typer.Option(
        None, "--code", help="Authorization code or full callback URL (skips interactive prompt)."
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the authorization URL instead of opening a browser."
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Authenticate a remote HTTP MCP server using RFC 7636 OAuth 2.0 PKCE."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    pkce = generate_pkce_pair()
    try:
        auth_url, expected_state = build_authorization_url(
            authorize_endpoint=authorize_url,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            pkce=pkce,
        )
    except ConfigError as exc:
        _console.print(f"[bold red]OAuth login failed:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    _console.print(f"[cyan]OAuth authorization URL:[/cyan]\n{escape(auth_url)}")
    if not no_browser and code is None:
        webbrowser.open(auth_url)

    raw_response = code if code is not None else typer.prompt("Paste code or callback URL")
    is_callback_url = raw_response.strip().startswith(("http://", "https://"))
    try:
        auth_code, returned_state = extract_code_and_state(raw_response)
        verify_oauth_state(expected_state, returned_state, required=is_callback_url)
        token_data = exchange_authorization_code(
            token_endpoint=token_url,
            client_id=client_id,
            code=auth_code,
            redirect_uri=redirect_uri,
            code_verifier=pkce.verifier,
        )
    except ConfigError as exc:
        _console.print(f"[bold red]OAuth login failed:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc

    token_path = resolve_forge_dir(repo_root, config) / "mcp_tokens.json"
    save_mcp_token(token_path, name, token_data)
    _console.print(
        f"[green]Stored OAuth token for MCP server '{escape(name)}' at {escape(str(token_path))}[/green]"
    )


@mcp_app.command(name="refresh")
def mcp_refresh(
    name: str = typer.Argument(..., help="MCP server name with a stored refresh token."),
    token_url: str = typer.Option(..., "--token-url", help="OAuth 2.0 token endpoint URL."),
    client_id: str = typer.Option(..., "--client-id", help="OAuth client ID."),
    scope: str | None = typer.Option(None, "--scope", help="Optional OAuth scope."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
) -> None:
    """Refresh a stored OAuth 2.0 access token using its saved refresh_token."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    token_path = resolve_forge_dir(repo_root, config) / "mcp_tokens.json"
    entry = load_mcp_token_entry(token_path, name)
    if entry is None or not entry.get("refresh_token"):
        _console.print(f"[red]No stored refresh_token found for MCP server '{escape(name)}'.[/red]")
        raise typer.Exit(code=5)
    try:
        refreshed = refresh_access_token(
            token_endpoint=token_url,
            client_id=client_id,
            refresh_token=str(entry["refresh_token"]),
            scope=scope,
        )
    except ConfigError as exc:
        _console.print(
            f"[bold red]OAuth refresh failed:[/bold red] {escape(redact_text(str(exc)))}"
        )
        raise typer.Exit(code=5) from exc
    save_mcp_token(token_path, name, refreshed)
    _console.print(f"[green]Refreshed OAuth token for MCP server '{escape(name)}'.[/green]")


@mcp_app.command(name="resources")
def mcp_resources(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List resources exposed by a configured MCP server."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        items = manager.list_server_resources(name)
    except Exception as exc:
        _console.print(f"[bold red]MCP resources error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps({"server": name, "resources": items}, indent=2))
        return
    if not items:
        _console.print(f"[dim]No resources exposed by '{escape(name)}'.[/dim]")
        return
    table = Table(title=f"MCP Resources ({escape(name)})", show_header=True)
    table.add_column("URI", style="cyan")
    table.add_column("Name")
    table.add_column("Description")
    for item in items:
        table.add_row(
            escape(str(item.get("uri", ""))),
            escape(str(item.get("name", ""))),
            escape(redact_text(str(item.get("description", ""))[:100])),
        )
    _console.print(table)


@mcp_app.command(name="resource-read")
def mcp_resource_read(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    uri: str = typer.Argument(..., help="Resource URI to read."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Read and display a single resource from a configured MCP server (redacted)."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        data = manager.read_server_resource(name, uri)
    except Exception as exc:
        _console.print(
            f"[bold red]MCP resource-read error:[/bold red] {escape(redact_text(str(exc)))}"
        )
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    contents = data.get("contents")
    if isinstance(contents, list) and contents:
        rendered = "\n\n".join(
            redact_text(str(c.get("text", c))) for c in contents if isinstance(c, dict)
        )
    else:
        rendered = redact_text(json.dumps(data, indent=2))
    _console.print(
        Panel(
            Text(rendered[:12000]),
            title=escape(f"{name}: {uri}"),
            border_style="cyan",
        )
    )


@mcp_app.command(name="prompts")
def mcp_prompts(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List prompt templates exposed by a configured MCP server."""
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        items = manager.list_server_prompts(name)
    except Exception as exc:
        _console.print(f"[bold red]MCP prompts error:[/bold red] {escape(redact_text(str(exc)))}")
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps({"server": name, "prompts": items}, indent=2))
        return
    if not items:
        _console.print(f"[dim]No prompts exposed by '{escape(name)}'.[/dim]")
        return
    table = Table(title=f"MCP Prompts ({escape(name)})", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Description")
    for item in items:
        table.add_row(
            escape(str(item.get("name", ""))),
            escape(redact_text(str(item.get("description", ""))[:100])),
        )
    _console.print(table)


@mcp_app.command(name="prompt-get")
def mcp_prompt_get(
    name: str = typer.Argument(..., help="Configured MCP server name."),
    prompt_name: str = typer.Argument(..., help="Prompt template name."),
    raw_args: str = typer.Option("{}", "--args", help="JSON object of prompt arguments."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target repository path."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Render and display a prompt template from a configured MCP server (redacted)."""
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        _console.print(f"[bold red]Invalid --args JSON:[/bold red] {escape(str(exc))}")
        raise typer.Exit(code=5) from exc
    if not isinstance(parsed, dict):
        _console.print("[bold red]--args must be a JSON object.[/bold red]")
        raise typer.Exit(code=5)
    repo_root = repo.resolve()
    config = _load_or_exit(repo_root=repo_root)
    manager = MCPManager(resolve_forge_dir(repo_root, config) / "mcp.json", repo_root=repo_root)
    try:
        data = manager.get_server_prompt(name, prompt_name, parsed)
    except Exception as exc:
        _console.print(
            f"[bold red]MCP prompt-get error:[/bold red] {escape(redact_text(str(exc)))}"
        )
        raise typer.Exit(code=5) from exc
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    _console.print(
        Panel(
            Text(redact_text(json.dumps(data, indent=2))[:12000]),
            title=escape(f"{name}: prompt {prompt_name}"),
            border_style="cyan",
        )
    )
