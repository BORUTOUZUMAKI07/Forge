"""Command safety classifier: SAFE, ASK, BLOCKED."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

from forge.types import CommandClass, RunMode


@dataclass(frozen=True)
class PolicyDecision:
    command_class: CommandClass
    allowed: bool
    requires_approval: bool
    reason: str


# High-risk / destructive patterns that are ALWAYS blocked.
_BLOCKED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)\brm\s+(-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|--recursive\s+--force|--force\s+--recursive)\s+(/|~|\$HOME|\.\.|[A-Za-z]:\\?\s*$)"
        ),
        "destructive recursive delete",
    ),
    (re.compile(r"(?i)\brm\s+-rf\s+/\s*($|[;&|])"), "destructive rm -rf /"),
    (
        re.compile(r"(?i)\b(mkfs(\.[a-z0-9]+)?|fdisk|parted|format\s+[a-z]:)\b"),
        "disk formatting/partitioning",
    ),
    (re.compile(r"(?i)\bdd\s+.*\bof=/dev/"), "raw disk write with dd"),
    (
        re.compile(r"(?i)\b(shutdown|reboot|halt|poweroff|init\s+0|init\s+6)\b"),
        "system shutdown/reboot",
    ),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\}\s*;?\s*:"), "fork bomb"),
    (
        re.compile(
            r"(?i)\b(curl|wget)\b[^|]*\|\s*(?:(?:/[\w./-]+/)?env\s+)?(?:/[\w./-]+/)?(sh|bash|zsh|pwsh|powershell|python(?:3)?)\b"
        ),
        "remote script piped to shell",
    ),
    (re.compile(r"(?i)\bgit\s+push\b"), "git push is blocked by policy"),
    (re.compile(r"(?i)\b(printenv|env|set)\b\s*($|\||>)"), "potential credential/env dump"),
    (
        re.compile(
            r"""(?i)\b(cat|type|head|tail|more|less|grep|rg)\b[^|;&]*(?:(?:\.e['"]?n['"]?v\b)|id_rsa|id_ed25519|id_ecdsa|id_dsa|\.ssh[/\\]|credentials|secrets\.|mcp_tokens\.json)"""
        ),
        "reading sensitive credential file",
    ),
    (re.compile(r"(?i)\b(sudo|su\s+-|runas)\b"), "privilege escalation"),
    (re.compile(r"(?i)\bchmod\s+-R\s+777\s+/"), "unsafe recursive chmod on root"),
    (
        re.compile(r"(?i)\bRemove-Item\b.*-Recurse.*\s+([A-Za-z]:\\?$|/|~)"),
        "destructive PowerShell recursive delete",
    ),
    (re.compile(r"(?i)\bInvoke-Expression\b|\biex\b\s*\("), "dynamic PowerShell execution"),
    (re.compile(r"(?i)\brg\b[^|;&]*\s--pre(?:\s|=)"), "ripgrep --pre executes arbitrary commands"),
    (
        re.compile(
            r"(?i)\bfind\b[^|;&]*\s-(?:exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)\b"
        ),
        "find with exec/delete/write action",
    ),
    (
        re.compile(
            r"(?i)\bgit\b[^|;&]*(?:--ext-diff|--textconv|--no-index|--exec-path(?:=|\s+)|--output(?:=|\s+)|\bcore\.hooksPath|\bcore\.pager=)"
        ),
        "git config/external-diff/file-output command override",
    ),
    (
        re.compile(r"(?i:\bgit\b)[^|;&]*\s-c(?:\s+\S+|[^\s-]\S*)"),
        "git config -c override is blocked by policy",
    ),
    (re.compile(r"(?i)\bxargs\b"), "xargs arbitrary command execution"),
    (
        re.compile(
            r"(?i)\bgit\s+clean\b[^|;&]*-[a-z]*f[a-z]*d[a-z]*x\b|\bgit\s+clean\b[^|;&]*-[a-z]*x[a-z]*d[a-z]*f\b"
        ),
        "destructive git clean -fdx",
    ),
    (
        re.compile(r"(?i)\bgit\s+restore\s+(?:\.\s*($|[;&|])|--source\b.*?\s+\.)"),
        "whole-repo git restore . is blocked by policy",
    ),
    (
        re.compile(
            r"(?i)\b(npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\bcargo\s+publish\b|\buv\s+publish\b"
        ),
        "package publishing is blocked by policy",
    ),
    (
        re.compile(
            r"(?i)\b(curl|wget)\b[^|;&]*(-d\s*@|--data[^|;&]*@|-F\s*[^=]+=@|--upload-file|-T\s)"
        ),
        "potential file exfiltration over network",
    ),
    (
        re.compile(r"(?i)(?:^|[;&|]\s*)eval\s+"),
        "shell eval execution is blocked by policy",
    ),
)

# Commands that require explicit approval (ASK) when not blocked.
_ASK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\b(?:python(?:3)?|py)(?:\s+-[A-Za-z]+)*\s+-c\b"),
        "inline python -c execution requires approval",
    ),
    (
        re.compile(
            r"(?i)\b(?:node|deno|bun)(?:\s+--?[A-Za-z-]+)*\s+(?:-e|--eval)\b|\b(?:ruby|perl)(?:\s+-[A-Za-z]+)*\s+-e\b"
        ),
        "inline script execution requires approval",
    ),
    (
        re.compile(
            r"(?i)\b(cmd(?:\.exe)?\s+/c|powershell(?:\.exe)?\s+-(?:c|command)|pwsh(?:\.exe)?\s+-(?:c|command)|(?:ba|z)?sh\s+-[a-z]*c)\b"
        ),
        "nested shell invocation",
    ),
    (
        re.compile(
            r"(?i)\b(pip|pip3|uv\s+add|uv\s+pip|uv\s+sync|poetry\s+add|npm\s+install|npm\s+i|pnpm\s+install|pnpm\s+add|yarn\s+add|cargo\s+add|go\s+get)\b"
        ),
        "dependency installation/mutation",
    ),
    (
        re.compile(r"(?i)\b(docker|podman|kubectl|helm|terraform)\b"),
        "container/infrastructure command",
    ),
    (
        re.compile(
            r"(?i)\bgit\s+(checkout|switch|reset|clean|rebase|merge|cherry-pick|revert|tag|branch\s+-[dD])\b"
        ),
        "mutating git command",
    ),
    (
        re.compile(
            r"(?i)\b(curl|wget|ssh|scp|rsync|nc|ncat|telnet|Invoke-WebRequest|Invoke-RestMethod)\b"
        ),
        "network command",
    ),
    (
        re.compile(r"(?i)\b(rm|del|rmdir|Remove-Item|mv|Move-Item)\b"),
        "file deletion or move command",
    ),
)

# Clearly read-only or standard verification/lint/test commands.
_SAFE_EXACT_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("pytest",),
    ("ruff",),
    ("mypy",),
    ("flake8",),
    ("black", "--check"),
    ("git", "status"),
    ("git", "diff"),
    ("git", "log"),
    ("git", "show"),
    ("git", "branch"),
    ("git", "rev-parse"),
    ("rg",),
    ("ls",),
    ("dir",),
    ("pwd",),
    ("echo",),
    ("cat",),
    ("head",),
    ("tail",),
    ("wc",),
    ("find",),
    ("grep",),
    ("which",),
    ("where",),
    ("uv", "run", "pytest"),
    ("uv", "run", "ruff"),
    ("uv", "run", "mypy"),
    ("uv", "run", "python", "-m", "pytest"),
    ("uv", "run", "python", "-m", "mypy"),
    ("uv", "run", "python", "-m", "ruff"),
    ("python", "-m", "pytest"),
    ("python3", "-m", "pytest"),
    ("python", "-m", "unittest"),
    ("python3", "-m", "unittest"),
    ("python", "-m", "mypy"),
    ("python3", "-m", "mypy"),
    ("python", "-m", "ruff"),
    ("python3", "-m", "ruff"),
    ("python", "-m", "py_compile"),
    ("python3", "-m", "py_compile"),
    ("python", "--version"),
    ("python3", "--version"),
    ("npm", "test"),
    ("npm", "run", "test"),
    ("npm", "run", "lint"),
    ("npm", "run", "typecheck"),
    ("npm", "run", "build"),
    ("pnpm", "test"),
    ("pnpm", "run", "test"),
    ("pnpm", "run", "lint"),
    ("yarn", "test"),
    ("go", "test"),
    ("go", "vet"),
    ("cargo", "test"),
    ("cargo", "check"),
    ("cargo", "clippy"),
)

# Shell chaining/redirection/substitution operators that prevent naive prefix approval.
_CHAIN_OPERATORS = re.compile(r"(?:&&|\|\||[;|&`<>()\r\n]|\$\()")


def _tokenize_command(cmd: str) -> list[str]:
    import os

    try:
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        tokens = cmd.split()
    return [t.strip('"').strip("'").lower() for t in tokens]


def classify_command(
    command: str, *, allow_network_commands: bool = False
) -> tuple[CommandClass, str]:
    """Classify a shell command into SAFE, ASK, or BLOCKED with a clear reason."""
    stripped = command.strip()
    if not stripped:
        return CommandClass.BLOCKED, "empty command"

    # 1. Always check BLOCKED patterns first (even inside chained commands).
    for pattern, reason in _BLOCKED_PATTERNS:
        if pattern.search(stripped):
            return CommandClass.BLOCKED, reason

    # 2. Check explicit shell redirection outside workspace (e.g., > /etc/passwd or > C:/Windows/...)
    if re.search(
        r">\s*(?:/etc/|/usr/|/bin/|/root/|~|[A-Za-z]:[/\\]Windows)", stripped, re.IGNORECASE
    ):
        return CommandClass.BLOCKED, "redirection to system directory"

    # 3. Check ASK patterns.
    for pattern, reason in _ASK_PATTERNS:
        if pattern.search(stripped):
            if reason == "network command" and allow_network_commands:
                return CommandClass.ASK, "network command (enabled, still requires approval)"
            return CommandClass.ASK, reason

    # 4. Reject multiline commands or compound/piped shell constructs conservatively.
    if "\n" in stripped or "\r" in stripped:
        return CommandClass.ASK, "multi-line shell command requires approval"
    if _CHAIN_OPERATORS.search(stripped):
        segments = re.split(r"&&|\|\||;", stripped)
        if len(segments) > 1 and not re.search(r"[|`<>()\r\n]|(?<!&)&(?!&)|\$\(", stripped):
            all_safe = True
            for seg in segments:
                seg_cls, _ = classify_command(seg, allow_network_commands=allow_network_commands)
                if seg_cls == CommandClass.BLOCKED:
                    return CommandClass.BLOCKED, f"blocked subcommand: {seg.strip()}"
                if seg_cls != CommandClass.SAFE:
                    all_safe = False
            if all_safe:
                return CommandClass.SAFE, "chained safe commands"
        return CommandClass.ASK, "compound or piped shell command"

    tokens = _tokenize_command(stripped)
    if not tokens:
        return CommandClass.BLOCKED, "empty command"

    # Allow leading executable basename normalization (e.g., .venv/bin/pytest or .venv\Scripts\pytest.exe)
    head = tokens[0].replace("\\", "/").split("/")[-1]
    if head.endswith(".exe"):
        head = head[:-4]
    norm_tokens = [head, *tokens[1:]]

    for prefix in _SAFE_EXACT_PREFIXES:
        plen = len(prefix)
        if len(norm_tokens) >= plen and tuple(norm_tokens[:plen]) == prefix:
            return CommandClass.SAFE, f"allowlisted safe command ({' '.join(prefix)})"

    # Unknown commands require ASK confirmation.
    return CommandClass.ASK, "unrecognized command requires approval"


def evaluate_command_policy(
    command: str,
    *,
    mode: RunMode,
    allow_network_commands: bool = False,
    auto_approve_safe_commands: bool = True,
    explicit_approve_ask: bool = False,
    permissions: Any = None,
) -> PolicyDecision:
    """Single authoritative shell policy evaluating static classification + optional PermissionEngine."""
    cmd_class, reason = classify_command(command, allow_network_commands=allow_network_commands)

    if cmd_class == CommandClass.BLOCKED:
        return PolicyDecision(
            command_class=CommandClass.BLOCKED,
            allowed=False,
            requires_approval=False,
            reason=reason,
        )

    # Check explicit PermissionEngine rules for shell commands before mode fallback.
    if permissions is not None and hasattr(permissions, "evaluate"):
        perm = permissions.evaluate("shell", command, default_effect="ask")
        if perm.effect == "deny":
            return PolicyDecision(
                command_class=CommandClass.BLOCKED,
                allowed=False,
                requires_approval=False,
                reason=f"[{perm.rule_source}] {perm.reason}",
            )
        # Never let a wildcard allow rule bypass ASK mode or static ASK/compound checks.
        if (
            perm.effect == "allow"
            and perm.rule_source != "default"
            and mode != RunMode.ASK
            and cmd_class == CommandClass.SAFE
        ):
            return PolicyDecision(
                command_class=CommandClass.SAFE,
                allowed=True,
                requires_approval=False,
                reason=f"[{perm.rule_source}] {perm.reason}",
            )

    if mode == RunMode.ASK:
        if cmd_class == CommandClass.SAFE:
            # In ask mode, disallow mutating commands; safe read-only/test commands are allowed.
            return PolicyDecision(
                command_class=CommandClass.SAFE,
                allowed=True,
                requires_approval=not auto_approve_safe_commands,
                reason=reason,
            )
        return PolicyDecision(
            command_class=CommandClass.ASK,
            allowed=False,
            requires_approval=False,
            reason=f"ask mode blocks potentially mutating command ({reason})",
        )

    if mode == RunMode.AUTO:
        if cmd_class == CommandClass.SAFE:
            return PolicyDecision(
                command_class=CommandClass.SAFE,
                allowed=True,
                requires_approval=False,
                reason=reason,
            )
        if explicit_approve_ask:
            return PolicyDecision(
                command_class=CommandClass.ASK,
                allowed=True,
                requires_approval=False,
                reason=f"explicitly approved ({reason})",
            )
        return PolicyDecision(
            command_class=CommandClass.ASK,
            allowed=False,
            requires_approval=False,
            reason=f"auto mode blocks ASK command without explicit approval ({reason})",
        )

    # EDIT mode: SAFE auto-approved if configured; ASK requires interactive approval.
    if cmd_class == CommandClass.SAFE:
        return PolicyDecision(
            command_class=CommandClass.SAFE,
            allowed=True,
            requires_approval=not auto_approve_safe_commands,
            reason=reason,
        )

    return PolicyDecision(
        command_class=CommandClass.ASK,
        allowed=True,
        requires_approval=not explicit_approve_ask,
        reason=reason,
    )
