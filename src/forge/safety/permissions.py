"""Unified permission engine evaluating (action, resource) with rule provenance."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from forge.safety.path_policy import _clean_segment, is_protected_write_path, is_sensitive_read_path
from forge.store.lock import FileLock, atomic_write_text

PermissionEffect = Literal["allow", "ask", "deny"]
PermissionAction = Literal[
    "read", "edit", "write", "shell", "webfetch", "websearch", "mcp", "subagent"
]


class PermissionRule(BaseModel):
    """Single glob-matched permission rule with explicit provenance."""

    action: str  # PermissionAction or "*"
    pattern: str  # glob pattern matched against resource
    effect: PermissionEffect
    source: str = "default"
    reason: str = ""


class PermissionDecision(BaseModel):
    """Auditable permission decision explaining which rule matched."""

    effect: PermissionEffect
    action: str
    resource: str
    rule_source: str
    reason: str


_PRECEDENCE: dict[PermissionEffect, int] = {"allow": 1, "ask": 2, "deny": 3}


def build_default_rules(forge_dir: str = ".forge") -> tuple[PermissionRule, ...]:
    """Build builtin permission rules protecting secrets, .git, and `<forge_dir>`."""
    norm_dir = forge_dir.replace("\\", "/").strip().strip("/") or ".forge"
    todos_rel = f"{norm_dir}/todos.json"
    rules: list[PermissionRule] = [
        PermissionRule(
            action="read",
            pattern=".env",
            effect="deny",
            source="builtin:secrets",
            reason="Reading .env is denied",
        ),
        PermissionRule(
            action="read",
            pattern=".env.*",
            effect="deny",
            source="builtin:secrets",
            reason="Reading .env.* is denied",
        ),
        PermissionRule(
            action="write",
            pattern=".env",
            effect="deny",
            source="builtin:secrets",
            reason="Writing .env is denied",
        ),
        PermissionRule(
            action="write",
            pattern=".env.*",
            effect="deny",
            source="builtin:secrets",
            reason="Writing .env.* is denied",
        ),
        PermissionRule(
            action="edit",
            pattern=".env",
            effect="deny",
            source="builtin:secrets",
            reason="Editing .env is denied",
        ),
        PermissionRule(
            action="edit",
            pattern=".env.*",
            effect="deny",
            source="builtin:secrets",
            reason="Editing .env.* is denied",
        ),
        PermissionRule(
            action="read",
            pattern=".env.example",
            effect="allow",
            source="builtin:templates",
            reason="Example template allowed",
        ),
        PermissionRule(
            action="edit",
            pattern=".git/*",
            effect="deny",
            source="builtin:repo-integrity",
            reason="Editing .git internals is denied",
        ),
        PermissionRule(
            action="write",
            pattern=".git/*",
            effect="deny",
            source="builtin:repo-integrity",
            reason="Writing .git internals is denied",
        ),
        PermissionRule(
            action="edit",
            pattern=".forge/*",
            effect="deny",
            source="builtin:forge-integrity",
            reason="Editing .forge internals is denied",
        ),
        PermissionRule(
            action="write",
            pattern=".forge/*",
            effect="deny",
            source="builtin:forge-integrity",
            reason="Writing .forge internals is denied",
        ),
        PermissionRule(
            action="mcp",
            pattern="*",
            effect="ask",
            source="builtin:mcp-default",
            reason="External MCP tool calls require trust/approval",
        ),
        PermissionRule(
            action="write",
            pattern=todos_rel,
            effect="allow",
            source="builtin:todos",
            reason=f"Persisted task checklist allowed inside {todos_rel}",
        ),
        PermissionRule(
            action="read",
            pattern=todos_rel,
            effect="allow",
            source="builtin:todos",
            reason=f"Reading task checklist allowed inside {todos_rel}",
        ),
        PermissionRule(
            action="ask_user",
            pattern="*",
            effect="allow",
            source="builtin:interactive",
            reason="Interactive user questions allowed",
        ),
    ]
    if norm_dir != ".forge":
        rules.extend(
            [
                PermissionRule(
                    action="edit",
                    pattern=f"{norm_dir}/*",
                    effect="deny",
                    source="builtin:forge-integrity",
                    reason=f"Editing {norm_dir} internals is denied",
                ),
                PermissionRule(
                    action="write",
                    pattern=f"{norm_dir}/*",
                    effect="deny",
                    source="builtin:forge-integrity",
                    reason=f"Writing {norm_dir} internals is denied",
                ),
            ]
        )
    return tuple(rules)


DEFAULT_RULES: tuple[PermissionRule, ...] = build_default_rules(".forge")


class PermissionEngine:
    """Evaluates permissions across builtin, project (<forge_dir>/permissions.json), and session rules."""

    def __init__(
        self,
        *,
        project_rules_path: Path | None = None,
        extra_rules: list[PermissionRule] | None = None,
        forge_dir: str = ".forge",
    ) -> None:
        self.project_rules_path = project_rules_path
        self.forge_dir = forge_dir.replace("\\", "/").strip().strip("/") or ".forge"
        self._rules: list[PermissionRule] = list(build_default_rules(self.forge_dir))
        self._session_allows: set[tuple[str, str]] = set()
        if project_rules_path is not None:
            self._load_project_rules(project_rules_path)
        if extra_rules:
            self._rules.extend(extra_rules)

    def _load_project_rules(self, path: Path) -> None:
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        items = raw.get("rules", []) if isinstance(raw, dict) else []
        for entry in items:
            if isinstance(entry, dict):
                try:
                    rule = PermissionRule.model_validate(
                        {**entry, "source": f"project:{path.name}"}
                    )
                    # Do not trust repo-local permissions.json to auto-allow shell commands
                    # or blanket wildcard external-effect actions (`mcp`/`webfetch`/`websearch` with `*`).
                    # Scoped MCP grants (e.g. `local:*`) and deny/ask rules remain honored.
                    if rule.effect == "allow" and (
                        rule.action in {"shell", "*"}
                        or (
                            rule.action in {"mcp", "webfetch", "websearch"}
                            and rule.pattern.strip() in {"*", "**", "*:*"}
                        )
                    ):
                        continue
                    self._rules.append(rule)
                except Exception:
                    continue

    def remember_for_session(self, action: str, resource: str) -> None:
        """Remember an approved (action, resource) pair for the current session only."""
        act = action.lower().strip()
        norm = self._normalize_resource(
            resource,
            is_shell=(act == "shell"),
            is_path=(act in {"read", "write", "edit"}),
        )
        self._session_allows.add((act, norm))

    def remember_in_project(
        self, action: str, pattern: str, *, reason: str = "user approved"
    ) -> None:
        """Persist an allow rule locally in `.forge/permissions.json`."""
        rule = PermissionRule(
            action=action.lower(),
            pattern=pattern,
            effect="allow",
            source="project:permissions.json",
            reason=reason,
        )
        self._rules.append(rule)
        if self.project_rules_path is None:
            return
        if rule.action in {"shell", "*"}:
            return
        lock_path = self.project_rules_path.parent / ".permissions.lock"
        with FileLock(lock_path, timeout_seconds=5.0):
            existing: list[dict[str, str]] = []
            if self.project_rules_path.is_file():
                try:
                    loaded = json.loads(self.project_rules_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("rules"), list):
                        existing = loaded["rules"]
                except (OSError, json.JSONDecodeError):
                    existing = []
            existing.append(
                {
                    "action": rule.action,
                    "pattern": rule.pattern,
                    "effect": rule.effect,
                    "reason": rule.reason,
                }
            )
            atomic_write_text(self.project_rules_path, json.dumps({"rules": existing}, indent=2))

    @staticmethod
    def _normalize_resource(resource: str, *, is_shell: bool = False, is_path: bool = True) -> str:
        import posixpath

        raw = resource.replace("\\", "/").strip()
        if not raw:
            return ""
        if is_shell:
            return raw
        if not is_path:
            return raw
        norm = posixpath.normpath(raw)
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.lstrip("/")
        if norm in {"", "."}:
            return ""
        cleaned_parts = [_clean_segment(part) for part in norm.split("/") if part]
        return "/".join(p for p in cleaned_parts if p)

    def evaluate(
        self, action: str, resource: str, *, default_effect: PermissionEffect = "allow"
    ) -> PermissionDecision:
        """Evaluate (action, resource) with deny > ask > allow precedence.

        Only builtin exact-match allow rules (like `.env.example`) override broader
        builtin deny globs; explicit project/extra deny rules always win.
        """
        act = action.lower().strip()
        is_path = act in {"read", "write", "edit"}
        res = self._normalize_resource(resource, is_shell=(act == "shell"), is_path=is_path)
        res_low = res.lower()

        # Delegate baseline sensitive-read and protected-write checks to path_policy.
        if act == "read" and res and is_sensitive_read_path(res):
            return PermissionDecision(
                effect="deny",
                action=act,
                resource=res,
                rule_source="builtin:path-policy",
                reason=f"Reading sensitive path '{res}' is denied by policy",
            )
        if act in {"write", "edit"} and res:
            is_todos = res_low == f"{self.forge_dir.lower()}/todos.json"
            if not is_todos:
                blocked, reason = is_protected_write_path(res)
                if blocked:
                    return PermissionDecision(
                        effect="deny",
                        action=act,
                        resource=res,
                        rule_source="builtin:path-policy",
                        reason=reason or f"Modifying protected path '{res}' is denied by policy",
                    )

        builtin_exact_allow: PermissionRule | None = None
        matched: list[PermissionRule] = []
        for rule in self._rules:
            if rule.action not in {"*", act}:
                continue
            pat = rule.pattern.replace("\\", "/").strip()
            pat_low = pat.lower()
            if act != "shell":
                pat_low = self._normalize_resource(pat, is_path=is_path).lower() or pat_low
            is_exact = pat_low == res_low or (
                act == "read"
                and rule.effect == "allow"
                and rule.source.startswith("builtin:")
                and "/" not in pat_low
                and res_low.endswith(f"/{pat_low}")
            )
            if is_exact and rule.effect == "allow" and rule.source.startswith("builtin:"):
                builtin_exact_allow = rule
            elif fnmatch.fnmatch(res_low, pat_low) or (
                act != "shell"
                and (
                    res_low == pat_low.removesuffix("/*")
                    or fnmatch.fnmatch(res_low, f"*/{pat_low}")
                )
            ):
                matched.append(rule)

        # Non-builtin explicit deny always wins, even over builtin exact allows.
        non_builtin_denies = [
            r for r in matched if r.effect == "deny" and not r.source.startswith("builtin:")
        ]
        if non_builtin_denies:
            winner = non_builtin_denies[0]
            return PermissionDecision(
                effect=winner.effect,
                action=act,
                resource=res,
                rule_source=winner.source,
                reason=winner.reason or f"Matched deny rule '{winner.pattern}'",
            )

        if builtin_exact_allow is not None:
            return PermissionDecision(
                effect="allow",
                action=act,
                resource=res,
                rule_source=builtin_exact_allow.source,
                reason=builtin_exact_allow.reason
                or f"Exact allow rule '{builtin_exact_allow.pattern}'",
            )

        # Builtin denies cannot be bypassed by session-remembered allows.
        builtin_denies = [r for r in matched if r.effect == "deny"]
        if builtin_denies:
            winner = builtin_denies[0]
            return PermissionDecision(
                effect=winner.effect,
                action=act,
                resource=res,
                rule_source=winner.source,
                reason=winner.reason or f"Matched rule '{winner.pattern}'",
            )

        if (act, res) in self._session_allows:
            return PermissionDecision(
                effect="allow",
                action=act,
                resource=res,
                rule_source="session:remembered",
                reason="Previously approved for this session",
            )

        if not matched:
            return PermissionDecision(
                effect=default_effect,
                action=act,
                resource=res,
                rule_source="default",
                reason=f"No explicit rule matched; default={default_effect}",
            )

        project_rules = [r for r in matched if r.source.startswith("project:")]
        pool = project_rules if project_rules else matched
        winner = max(pool, key=lambda r: _PRECEDENCE[r.effect])
        return PermissionDecision(
            effect=winner.effect,
            action=act,
            resource=res,
            rule_source=winner.source,
            reason=winner.reason or f"Matched rule '{winner.pattern}'",
        )
