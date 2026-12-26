"""Explicit action executor handling patch/write/tool_calls/verify/fail (SRP)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from forge.agent.refactor_guard import check_python_syntax, find_signature_impact
from forge.agent.rollback import RollbackManager
from forge.store.audit import AuditLog
from forge.tools.base import ToolContext
from forge.tools.registry import ToolRegistry
from forge.types import AgentAction, RunMode, ToolResult

_DIFF_HEADER_RE = re.compile(r"^(?:---|\+\+\+)\s+(?:[ab]/)?([^\t\r\n]+)", re.MULTILINE)

_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "list_files",
        "glob_files",
        "search_text",
        "git_status",
        "git_diff",
        "get_repo_map",
        "get_symbols",
        "get_diagnostics",
        "find_definition",
        "find_references",
        "find_callers",
        "semantic_search",
    }
)


def _list_untracked_files(repo_root: Any) -> set[str]:
    """Return untracked non-ignored repo-relative paths via git (empty if unavailable)."""
    try:
        safe = f"safe.directory={repo_root.resolve().as_posix()}"
        proc = subprocess.run(
            ["git", "-c", safe, "ls-files", "--others", "--exclude-standard"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        return {
            line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()
        }
    except (OSError, subprocess.SubprocessError):
        return set()


def _snapshot_git_status_files(repo_root: Any) -> tuple[set[str], set[str]]:
    """Return `(tracked_changed, untracked)` in a single `git status --porcelain -z -uall` call."""
    try:
        safe = f"safe.directory={repo_root.resolve().as_posix()}"
        proc = subprocess.run(
            ["git", "-c", safe, "status", "--porcelain", "-z", "-uall"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            return set(), set()
        tracked: set[str] = set()
        untracked: set[str] = set()
        entries = proc.stdout.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            status = entry[:2]
            path = entry[3:].replace("\\", "/")
            if ("R" in status or "C" in status) and i < len(entries):
                i += 1
            if status == "??":
                untracked.add(path)
            else:
                tracked.add(path)
        return tracked, untracked
    except (OSError, subprocess.SubprocessError):
        return set(), set()


@dataclass(frozen=True)
class ActionOutcome:
    """Explicit result from executing a single AgentAction."""

    proceed_to_verify: bool
    error: str = ""
    failed_explicitly: bool = False
    kind: str = "unknown"  # PATCH_APPLIED | FILE_WRITTEN | INSPECTED | VERIFY | FAILED | ERROR
    tool_results: tuple[tuple[str, str, ToolResult], ...] = ()


class ActionExecutor:
    """Dispatches structured AgentActions to Forge tools with snapshots and audit logging."""

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        rollback: RollbackManager,
        audit: AuditLog,
        on_tool: Callable[[str, bool, int, str], None],
        on_checkpoint: Callable[[], None],
    ) -> None:
        self._registry = registry
        self._rollback = rollback
        self._audit = audit
        self._on_tool = on_tool
        self._on_checkpoint = on_checkpoint

    def _permission_pairs(
        self, tool_name: str, args: dict[str, Any], *, forge_dir: str = ".forge"
    ) -> list[tuple[str, str]]:
        """Map every Forge tool call to explicit (permission_action, resource) pairs."""
        if tool_name == "read_file":
            return [("read", str(args.get("path", "")))]
        if tool_name == "list_files":
            return [("read", str(args.get("glob", "**/*")))]
        if tool_name == "glob_files":
            return [("read", str(args.get("pattern", "**/*")))]
        if tool_name == "search_text":
            return [("read", str(args.get("path", ".")))]
        if tool_name == "git_status":
            return [("read", ".git/status")]
        if tool_name == "git_diff":
            return [("read", str(args.get("path") or "."))]
        if tool_name == "get_repo_map":
            return [("read", ".")]
        if tool_name in {"get_symbols", "get_diagnostics"}:
            return [("read", str(args.get("path", "")))]
        if tool_name in {
            "find_definition",
            "find_references",
            "find_callers",
            "semantic_search",
        }:
            return [("read", str(args.get("name") or args.get("query") or "."))]
        if tool_name == "todo_state":
            op = str(args.get("op", "read")).strip().lower()
            norm_dir = forge_dir.replace("\\", "/").strip().strip("/") or ".forge"
            return [("write" if op == "write" else "read", f"{norm_dir}/todos.json")]
        if tool_name == "ask_user":
            return [("ask_user", str(args.get("question", ""))[:80])]
        if tool_name == "write_file":
            return [("write", str(args.get("path", "")))]
        if tool_name == "git_restore":
            return [("write", str(args.get("path", "")))]
        if tool_name == "apply_patch":
            diff = str(args.get("unified_diff", ""))
            targets = list(
                dict.fromkeys(
                    m.strip() for m in _DIFF_HEADER_RE.findall(diff) if m.strip() != "/dev/null"
                )
            )
            return [("edit", t) for t in targets] or [("edit", "*")]
        if tool_name == "run_command":
            return [("shell", str(args.get("cmd", "")))]
        if tool_name in {"web_fetch", "browser_check"}:
            return [("webfetch", str(args.get("url", "")))]
        if tool_name == "web_search":
            return [("websearch", str(args.get("query", "")))]
        if tool_name == "delegate_subagent":
            return [("subagent", str(args.get("role", "explore")))]
        if tool_name.startswith("mcp_"):
            return [("mcp", tool_name)]
        return [("tool", tool_name)]

    def _check_permission(
        self, tool_name: str, args: dict[str, Any], tool_ctx: ToolContext
    ) -> tuple[bool, str]:
        """Enforce PermissionEngine rules with provenance and scoped approvals."""
        engine = tool_ctx.permissions
        if engine is None:
            return True, ""
        pairs = self._permission_pairs(tool_name, args, forge_dir=tool_ctx.config.forge_dir)
        for action, resource in pairs:
            decision = engine.evaluate(action, resource)
            if decision.effect == "deny":
                msg = (
                    f"Permission denied by {decision.rule_source} "
                    f"({action} {resource}): {decision.reason}"
                )
                self._audit.error(msg)
                return False, msg
            if decision.effect == "ask" and action != "shell":
                if tool_ctx.explicit_approve_ask:
                    continue
                choice = tool_ctx.approvals.approve_action(
                    action,
                    resource,
                    rule_source=decision.rule_source,
                    reason=decision.reason,
                )
                if choice == "deny":
                    msg = (
                        f"Permission requires approval ({decision.rule_source}): "
                        f"{action} {resource}"
                    )
                    self._audit.error(msg)
                    return False, msg
                if choice == "allow_session":
                    engine.remember_for_session(action, resource)
                elif choice == "allow_project":
                    engine.remember_in_project(
                        action, resource, reason=f"approved via {decision.rule_source}"
                    )
        return True, ""

    def execute(
        self,
        *,
        step_id: str,
        action: AgentAction,
        tool_ctx: ToolContext,
        mode: RunMode,
        touched_files: list[str],
        commands_run: list[str],
        history_entries: list[str],
    ) -> ActionOutcome:
        if action.action == "apply_patch":
            if not action.unified_diff:
                return ActionOutcome(
                    proceed_to_verify=False,
                    error="apply_patch action is missing unified_diff.",
                    kind="ERROR",
                )
            if mode == RunMode.ASK:
                return ActionOutcome(
                    proceed_to_verify=True,
                    error="ask mode skips edits",
                    kind="VERIFY",
                )
            allowed, deny_reason = self._check_permission(
                "apply_patch", {"unified_diff": action.unified_diff}, tool_ctx
            )
            if not allowed:
                self._on_tool("apply_patch", False, 0, deny_reason)
                return ActionOutcome(proceed_to_verify=False, error=deny_reason, kind="ERROR")
            self._rollback.snapshot_diff_targets(action.unified_diff)
            res = self._registry.invoke(
                "apply_patch", tool_ctx, {"unified_diff": action.unified_diff}
            )
            self._audit.tool_call(
                step_id=step_id,
                tool_name="apply_patch",
                args={"diff_chars": len(action.unified_diff)},
                result=res.model_dump(),
                ok=res.ok,
                duration_ms=res.meta.duration_ms,
            )
            self._on_tool("apply_patch", res.ok, res.meta.duration_ms, res.error or action.summary)
            if res.ok and isinstance(res.data, dict):
                files = [str(f) for f in res.data.get("changed_files", [])]
                for f in files:
                    if f not in touched_files:
                        touched_files.append(f)
                self._audit.patch_applied(files=files, ok=True, detail=action.summary)
                history_entries.append(f"PATCH applied to {', '.join(files)}: {action.summary}")
                syntax_errors = check_python_syntax(tool_ctx.jail.repo_root, files)
                if syntax_errors:
                    err_msg = "SYNTAX CHECK FAILED after patch: " + "; ".join(syntax_errors)
                    history_entries.append(err_msg)
                    return ActionOutcome(proceed_to_verify=False, error=err_msg, kind="ERROR")
                impact = find_signature_impact(
                    tool_ctx.jail.repo_root,
                    action.unified_diff,
                    forge_dir=tool_ctx.config.forge_dir,
                )
                history_entries.extend(impact)
                return ActionOutcome(proceed_to_verify=True, kind="PATCH_APPLIED")
            err = res.error or "Patch failed to apply."
            self._audit.patch_applied(files=[], ok=False, detail=err)
            history_entries.append(f"PATCH FAILED: {err}")
            return ActionOutcome(proceed_to_verify=False, error=err, kind="ERROR")

        if action.action == "write_file":
            if not action.file_path or action.file_content is None:
                return ActionOutcome(
                    proceed_to_verify=False,
                    error="write_file action requires file_path and file_content.",
                    kind="ERROR",
                )
            if mode == RunMode.ASK:
                return ActionOutcome(
                    proceed_to_verify=True,
                    error="ask mode skips edits",
                    kind="VERIFY",
                )
            allowed, deny_reason = self._check_permission(
                "write_file", {"path": action.file_path}, tool_ctx
            )
            if not allowed:
                self._on_tool("write_file", False, 0, deny_reason)
                return ActionOutcome(proceed_to_verify=False, error=deny_reason, kind="ERROR")
            self._rollback.snapshot_file(action.file_path)
            args: dict[str, Any] = {
                "path": action.file_path,
                "content": action.file_content,
                "overwrite": action.overwrite,
            }
            res = self._registry.invoke("write_file", tool_ctx, args)
            self._audit.tool_call(
                step_id=step_id,
                tool_name="write_file",
                args={
                    "path": action.file_path,
                    "overwrite": action.overwrite,
                    "chars": len(action.file_content),
                },
                result=res.model_dump(),
                ok=res.ok,
                duration_ms=res.meta.duration_ms,
            )
            self._on_tool("write_file", res.ok, res.meta.duration_ms, res.error or action.file_path)
            if res.ok:
                if action.file_path not in touched_files:
                    touched_files.append(action.file_path)
                history_entries.append(f"WRITE {action.file_path}: {action.summary}")
                return ActionOutcome(proceed_to_verify=True, kind="FILE_WRITTEN")
            err = res.error or "write_file failed"
            return ActionOutcome(proceed_to_verify=False, error=err, kind="ERROR")

        if action.action == "tool_calls":
            if not action.tool_calls:
                return ActionOutcome(
                    proceed_to_verify=False,
                    error="tool_calls action contained no tool calls.",
                    kind="ERROR",
                )
            batch = action.tool_calls[:8]
            all_read_only = len(batch) > 1 and all(
                str(tc.get("name", "")) in _READ_ONLY_TOOLS for tc in batch
            )
            if all_read_only:
                parsed_calls: list[tuple[str, str, dict[str, Any]]] = [
                    (
                        str(tc.get("id") or f"call_{idx}"),
                        str(tc.get("name", "")),
                        dict(tc["args"]) if isinstance(tc.get("args"), dict) else {},
                    )
                    for idx, tc in enumerate(batch)
                ]

                # Check permissions sequentially on the main thread before fanning out
                # so ApprovalManager/PermissionEngine never race across worker threads.
                allowed_calls: list[tuple[str, str, dict[str, Any]]] = []
                denied_map: dict[int, tuple[str, str, dict[str, Any], ToolResult]] = {}
                for pos, (cid, name, args_map) in enumerate(parsed_calls):
                    allowed, deny_reason = self._check_permission(name, args_map, tool_ctx)
                    if not allowed:
                        denied_map[pos] = (
                            cid,
                            name,
                            args_map,
                            ToolResult(ok=False, error=deny_reason),
                        )
                    else:
                        allowed_calls.append((cid, name, args_map))

                def _invoke(
                    item: tuple[str, str, dict[str, Any]],
                ) -> tuple[str, str, dict[str, Any], ToolResult]:
                    cid, name, args_map = item
                    return cid, name, args_map, self._registry.invoke(name, tool_ctx, args_map)

                if allowed_calls:
                    with ThreadPoolExecutor(max_workers=min(4, len(allowed_calls))) as pool:
                        ran_iter = iter(pool.map(_invoke, allowed_calls))
                        parallel_out = [
                            denied_map[pos] if pos in denied_map else next(ran_iter)
                            for pos in range(len(parsed_calls))
                        ]
                else:
                    parallel_out = [denied_map[pos] for pos in range(len(parsed_calls))]

                recorded_parallel: list[tuple[str, str, ToolResult]] = []
                for p_cid, p_name, p_args, p_res in parallel_out:
                    recorded_parallel.append((p_cid, p_name, p_res))
                    self._audit.tool_call(
                        step_id=step_id,
                        tool_name=p_name,
                        args=p_args,
                        result=p_res.model_dump(),
                        ok=p_res.ok,
                        exit_code=None,
                        duration_ms=p_res.meta.duration_ms,
                    )
                    self._on_tool(p_name, p_res.ok, p_res.meta.duration_ms, p_res.error or "")
                    snippet = (
                        json.dumps(p_res.data, default=str)[:800]
                        if p_res.ok
                        else (p_res.error or "error")
                    )
                    history_entries.append(f"TOOL {p_name} ok={p_res.ok}: {snippet}")
                if len(history_entries) > 60:
                    del history_entries[:-60]
                self._on_checkpoint()
                return ActionOutcome(
                    proceed_to_verify=False,
                    kind="INSPECTED",
                    tool_results=tuple(recorded_parallel),
                )

            recorded_seq: list[tuple[str, str, ToolResult]] = []
            for idx, tc in enumerate(batch):
                tc_id = str(tc.get("id") or f"call_{idx}")
                tname = str(tc.get("name", ""))
                raw_args = tc.get("args")
                targs: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

                allowed, deny_reason = self._check_permission(tname, targs, tool_ctx)
                if not allowed:
                    res = ToolResult(ok=False, error=deny_reason)
                    recorded_seq.append((tc_id, tname, res))
                    self._audit.tool_call(
                        step_id=step_id,
                        tool_name=tname,
                        args=targs,
                        result=res.model_dump(),
                        ok=False,
                        duration_ms=0,
                    )
                    self._on_tool(tname, False, 0, deny_reason)
                    history_entries.append(f"TOOL {tname} DENIED: {deny_reason}")
                    self._on_checkpoint()
                    continue

                # Snapshot targets BEFORE mutating tool calls executed via tool_calls too.
                pre_shell_files: set[str] | None = None
                pre_untracked_files: set[str] | None = None
                if mode != RunMode.ASK:
                    if tname == "apply_patch" and isinstance(targs.get("unified_diff"), str):
                        self._rollback.snapshot_diff_targets(targs["unified_diff"])
                    elif tname in {"write_file", "git_restore"} and isinstance(
                        targs.get("path"), str
                    ):
                        self._rollback.snapshot_file(targs["path"])
                    elif tname == "run_command":
                        pre_shell_files, pre_untracked_files = _snapshot_git_status_files(
                            tool_ctx.jail.repo_root
                        )

                res = self._registry.invoke(tname, tool_ctx, targs)
                recorded_seq.append((tc_id, tname, res))
                if pre_shell_files is not None:
                    post_shell_files, post_untracked = _snapshot_git_status_files(
                        tool_ctx.jail.repo_root
                    )
                    delta = sorted(post_shell_files - pre_shell_files)
                    if delta:
                        self._rollback.record_shell_mutations(delta)
                        history_entries.append(
                            "SHELL MUTATION (outside patch rollback): " + ", ".join(delta)
                        )
                    if pre_untracked_files is not None:
                        created = sorted(post_untracked - pre_untracked_files)
                        if created:
                            self._rollback.record_shell_untracked(created)
                self._audit.tool_call(
                    step_id=step_id,
                    tool_name=tname,
                    args=targs,
                    result=res.model_dump(),
                    ok=res.ok,
                    exit_code=(res.data.get("exit_code") if isinstance(res.data, dict) else None),
                    duration_ms=res.meta.duration_ms,
                )
                self._on_tool(tname, res.ok, res.meta.duration_ms, res.error or "")
                if tname == "run_command":
                    cmd_val = targs.get("cmd")
                    if isinstance(cmd_val, str):
                        commands_run.append(cmd_val)
                if tname in {"apply_patch", "write_file"} and res.ok and isinstance(res.data, dict):
                    edited_paths: list[str] = []
                    for f in res.data.get("changed_files", []):
                        fs = str(f)
                        edited_paths.append(fs)
                        if fs not in touched_files:
                            touched_files.append(fs)
                    if res.data.get("path"):
                        ps = str(res.data["path"])
                        if ps not in edited_paths:
                            edited_paths.append(ps)
                        if ps not in touched_files:
                            touched_files.append(ps)
                    if tname == "apply_patch" and isinstance(targs.get("unified_diff"), str):
                        self._audit.patch_applied(
                            files=edited_paths,
                            ok=True,
                            detail=action.summary,
                        )
                    syn_err = check_python_syntax(tool_ctx.jail.repo_root, edited_paths)
                    if syn_err:
                        history_entries.append(f"SYNTAX CHECK WARNING: {syn_err}")
                snippet = (
                    json.dumps(res.data, default=str)[:800] if res.ok else (res.error or "error")
                )
                history_entries.append(f"TOOL {tname} ok={res.ok}: {snippet}")
                if len(history_entries) > 60:
                    del history_entries[:-60]
                self._on_checkpoint()
            return ActionOutcome(
                proceed_to_verify=False,
                kind="INSPECTED",
                tool_results=tuple(recorded_seq),
            )

        if action.action == "verify":
            return ActionOutcome(proceed_to_verify=True, kind="VERIFY")

        if action.action == "fail":
            return ActionOutcome(
                proceed_to_verify=False,
                error=action.summary or "Model reported task failure.",
                failed_explicitly=True,
                kind="FAILED",
            )

        return ActionOutcome(
            proceed_to_verify=False,
            error=f"Unknown or unsupported action: {action.action!r}",
            kind="ERROR",
        )
