"""Unified permission engine evaluating (action, resource) with rule provenance."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from forge.store.lock import atomic_write_text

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
                    self._rules.append(rule)
                except Exception:
                    continue

    def remember_for_session(self, action: str, resource: str) -> None:
        """Remember an approved (action, resource) pair for the current session only."""
        self._session_allows.add((action.lower(), resource))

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

    def evaluate(
        self, action: str, resource: str, *, default_effect: PermissionEffect = "allow"
    ) -> PermissionDecision:
        """Evaluate (action, resource) with deny > ask > allow precedence.

        Specific exact-match allow rules (like `.env.example`) override broader deny globs
        only when they appear as an exact filename match.
        """
        act = action.lower().strip()
        res = resource.replace("\\", "/").strip()
        if (act, res) in self._session_allows:
            return PermissionDecision(
                effect="allow",
                action=act,
                resource=res,
                rule_source="session:remembered",
                reason="Previously approved for this session",
            )

        exact_allow: PermissionRule | None = None
        matched: list[PermissionRule] = []
        for rule in self._rules:
            if rule.action not in {"*", act}:
                continue
            if rule.pattern == res and rule.effect == "allow":
                exact_allow = rule
            elif fnmatch.fnmatch(res, rule.pattern):
                matched.append(rule)

        if exact_allow is not None:
            return PermissionDecision(
                effect="allow",
                action=act,
                resource=res,
                rule_source=exact_allow.source,
                reason=exact_allow.reason or f"Exact allow rule '{exact_allow.pattern}'",
            )

        if not matched:
            return PermissionDecision(
                effect=default_effect,
                action=act,
                resource=res,
                rule_source="default",
                reason=f"No explicit rule matched; default={default_effect}",
            )

        # Any explicit deny always wins.
        denies = [r for r in matched if r.effect == "deny"]
        if denies:
            winner = denies[0]
        else:
            # Project-scoped rules override builtin defaults (e.g. trusted MCP allowlist).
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
