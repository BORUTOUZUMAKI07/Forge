"""HTTP API GET/POST route dispatchers for the Forge Local Web IDE."""

from __future__ import annotations

import shutil
from http import HTTPStatus
from typing import Any

from forge.agent.walkthrough import load_walkthrough
from forge.config import load_config, resolve_forge_dir
from forge.errors import ConfigError, ForgeError
from forge.safety.path_policy import (
    is_protected_write_path,
    is_sensitive_read_path,
    validate_session_id,
)
from forge.safety.redact import redact_text
from forge.store.db import ForgeStore
from forge.store.lock import atomic_write_text
from forge.store.traces import TraceWriter
from forge.tools.search import _search_python, _search_with_rg
from forge.web.fs_utils import list_repo_tree, read_safe_env_status, update_local_env
from forge.web.fs_utils import write_preserving_eol_and_bom as write_file_safe
from forge.web.git_ops import (
    gh_create_pr,
    gh_list_items,
    git_checkout_branch,
    git_clone_repo,
    git_commit,
    git_conflicts,
    git_fetch,
    git_pull,
    git_push,
    git_resolve_conflict,
    git_stage,
    git_stash,
    git_status_summary,
)
from forge.web.ide_ops import check_providers_status
from forge.web.state import WorkbenchState
from forge.web.updater import check_for_updates


def _parse_dims(body: dict[str, Any]) -> tuple[int, int]:
    try:
        return int(body.get("cols") or 120), int(body.get("rows") or 30)
    except (TypeError, ValueError):
        return 120, 30


def dispatch_api_get(ws: WorkbenchState, path: str, query: dict[str, list[str]]) -> tuple[int, Any]:
    """Dispatch authenticated GET `/api/*` requests (excluding `/api/events` SSE)."""
    repo = ws.repo_root

    if path == "/api/status":
        snap = ws.snapshot_status()
        return HTTPStatus.OK, {
            **snap,
            "settings": read_safe_env_status(repo),
            "pending_approval": ws.approvals.current(),
            "recent_events": ws.hub.recent(60),
        }
    if path == "/api/files":
        return HTTPStatus.OK, {"files": list_repo_tree(repo)}
    if path in {"/api/file", "/api/diagnostics"}:
        rel = (query.get("path", [""])[0] or "").strip()
        if not rel:
            return HTTPStatus.BAD_REQUEST, {"error": "path is required"}
        try:
            resolved = ws.jail.resolve(rel, must_exist=True)
            norm_rel = ws.jail.relative(resolved)
        except ForgeError as exc:
            return HTTPStatus.FORBIDDEN, {"error": str(exc)}
        if is_sensitive_read_path(norm_rel):
            return HTTPStatus.FORBIDDEN, {"error": "Sensitive file access blocked."}
        if path == "/api/diagnostics":
            return HTTPStatus.OK, ws.get_diagnostics(norm_rel)
        if not resolved.is_file():
            return HTTPStatus.NOT_FOUND, {"error": "Not a file."}
        text = resolved.read_text(encoding="utf-8", errors="replace")
        return HTTPStatus.OK, {
            "path": norm_rel,
            "content": text[:200_000],
            "truncated": len(text) > 200_000,
        }
    if path == "/api/search":
        pattern = (query.get("q", [""])[0] or "").strip()
        if not pattern:
            return HTTPStatus.OK, {"matches": [], "truncated": False}
        rg_bin = shutil.which("rg")
        try:
            if rg_bin:
                matches, trunc = _search_with_rg(
                    rg_bin=rg_bin,
                    pattern=pattern,
                    search_root=repo,
                    repo_root=repo,
                    glob=None,
                    max_results=80,
                    case_sensitive=False,
                    timeout=10.0,
                )
            else:
                matches, trunc = _search_python(
                    pattern=pattern,
                    search_root=repo,
                    repo_root=repo,
                    glob=None,
                    max_results=80,
                    case_sensitive=False,
                )
            return HTTPStatus.OK, {"matches": matches, "truncated": trunc}
        except Exception as exc:
            return HTTPStatus.OK, {"error": redact_text(str(exc)), "matches": []}
    if path == "/api/semantic":
        q_text = (query.get("q", [""])[0] or "").strip()
        return HTTPStatus.OK, {"results": ws.semantic_search(q_text) if q_text else []}
    if path == "/api/parallel/status":
        return HTTPStatus.OK, ws.snapshot_parallel_status()
    if path == "/api/sessions":
        cfg = load_config(repo_root=repo)
        db_path = resolve_forge_dir(repo, cfg) / "state.db"
        if not db_path.is_file():
            return HTTPStatus.OK, {"sessions": []}
        with ForgeStore(db_path) as store:
            items = [r.model_dump() for r in store.list_sessions(limit=50)]
        return HTTPStatus.OK, {"sessions": items}
    if path in {"/api/walkthrough", "/api/logs"}:
        sid = (query.get("session_id", [""])[0] or "").strip()
        try:
            validate_session_id(sid)
        except ConfigError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        fdir = resolve_forge_dir(repo, load_config(repo_root=repo))
        if path == "/api/walkthrough":
            md = load_walkthrough(fdir, sid)
            return HTTPStatus.OK, {
                "session_id": sid,
                "markdown": redact_text(md) if md is not None else None,
            }
        events = TraceWriter.read_events(fdir / "traces" / f"{sid}.jsonl", tail=100)
        return HTTPStatus.OK, {"session_id": sid, "events": events}
    if path == "/api/git/status":
        return HTTPStatus.OK, git_status_summary(repo)
    if path == "/api/git/conflicts":
        return HTTPStatus.OK, git_conflicts(repo)
    if path == "/api/git/stash":
        return HTTPStatus.OK, git_stash(repo, action="list")
    if path == "/api/github/list":
        kind = (query.get("kind", ["prs"])[0] or "prs").strip()
        return HTTPStatus.OK, gh_list_items(repo, kind=kind)
    if path == "/api/git/diff":
        staged = query.get("staged", ["0"])[0] in {"1", "true", "yes"}
        hunks, raw_diff = ws.refresh_hunks(staged=staged)
        return HTTPStatus.OK, {"staged": staged, "hunks": hunks, "raw": raw_diff}
    if path == "/api/rules":
        rules_file = repo / "AGENTS.md"
        mem_file = resolve_forge_dir(repo, load_config(repo_root=repo)) / "memory.md"
        return HTTPStatus.OK, {
            "agents_md": redact_text(rules_file.read_text(encoding="utf-8", errors="replace"))
            if rules_file.is_file()
            else "",
            "memory_md": redact_text(mem_file.read_text(encoding="utf-8", errors="replace"))
            if mem_file.is_file()
            else "",
        }
    if path == "/api/update-check":
        return HTTPStatus.OK, check_for_updates()
    if path == "/api/settings":
        return HTTPStatus.OK, read_safe_env_status(repo)
    if path == "/api/providers/status":
        return HTTPStatus.OK, check_providers_status(repo)
    if path == "/api/ide/definition":
        sym = (query.get("name", [""])[0] or "").strip()
        cur_path = (query.get("path", [""])[0] or "").strip()
        return HTTPStatus.OK, ws.ide_definition(sym, current_path=cur_path)
    if path == "/api/ide/references":
        sym = (query.get("name", [""])[0] or "").strip()
        return HTTPStatus.OK, ws.ide_references(sym)
    if path == "/api/ide/outline":
        rel = (query.get("path", [""])[0] or "").strip()
        try:
            resolved = ws.jail.resolve(rel, must_exist=True)
            norm_rel = ws.jail.relative(resolved)
        except ForgeError as exc:
            return HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc), "symbols": []}
        return HTTPStatus.OK, ws.ide_outline(norm_rel)
    if path == "/api/pty/status":
        return HTTPStatus.OK, ws.pty_status()
    if path == "/api/pty/read":
        raw_flag = query.get("raw", ["0"])[0] in {"1", "true", "yes"}
        return HTTPStatus.OK, ws.pty_read(raw=raw_flag)
    return HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint."}


def dispatch_api_post(ws: WorkbenchState, path: str, body: dict[str, Any]) -> tuple[int, Any]:
    """Dispatch authenticated POST `/api/*` requests."""
    repo = ws.repo_root

    if path == "/api/file/save":
        rel = str(body.get("path") or "").strip()
        content = body.get("content")
        if not rel or not isinstance(content, str):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": "path and string content are required.",
            }
        try:
            resolved = ws.jail.resolve(rel, must_exist=False)
            norm_rel = ws.jail.relative(resolved)
        except ForgeError as exc:
            return HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)}
        if is_sensitive_read_path(norm_rel):
            return HTTPStatus.FORBIDDEN, {"ok": False, "error": "Sensitive file write blocked."}
        blocked, reason = is_protected_write_path(norm_rel)
        if blocked:
            return HTTPStatus.FORBIDDEN, {"ok": False, "error": reason}
        write_file_safe(resolved, content)
        ws.invalidate_index()
        return HTTPStatus.OK, {
            "ok": True,
            "path": norm_rel,
            "bytes": len(content.encode("utf-8")),
        }
    if path == "/api/run":
        task = str(body.get("task") or "").strip()
        if not task:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Task is required."}
        raw_refs = body.get("context_refs")
        if raw_refs is None:
            context_refs: list[str] = []
        elif isinstance(raw_refs, list):
            context_refs = [str(r) for r in raw_refs]
        else:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": "context_refs must be a list of paths.",
            }
        ok, msg = ws.start_run(
            task=task,
            mode=str(body.get("mode") or "edit"),
            sandbox=str(body.get("sandbox") or "host"),
            verify_command=str(body.get("verify_command") or ""),
            approve_plan=bool(body.get("approve_plan", True)),
            plan_only=bool(body.get("plan_only", False)),
            context_refs=context_refs,
            continue_chat=bool(body.get("continue_chat", True)),
        )
        return (HTTPStatus.OK if ok else HTTPStatus.CONFLICT), {"ok": ok, "message": msg}
    if path == "/api/chat/new":
        ws.reset_chat()
        return HTTPStatus.OK, {"ok": True}
    if path == "/api/steer":
        instruction = str(body.get("instruction") or "").strip()
        return HTTPStatus.OK, {"ok": ws.steer(instruction) if instruction else False}
    if path == "/api/cancel":
        return HTTPStatus.OK, {"ok": ws.cancel()}
    if path == "/api/parallel/cancel":
        return HTTPStatus.OK, {"ok": ws.cancel_parallel()}
    if path == "/api/plan/decision":
        raw_steps = body.get("steps")
        steps = [str(s) for s in raw_steps] if isinstance(raw_steps, list) else None
        return HTTPStatus.OK, {"ok": ws.resolve_plan(bool(body.get("approved", False)), steps)}
    if path == "/api/approval/decision":
        return HTTPStatus.OK, {
            "ok": ws.approvals.resolve(
                str(body.get("id") or ""), str(body.get("decision") or "deny")
            )
        }
    if path == "/api/parallel":
        raw_tasks = body.get("tasks") or []
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "tasks list required"}
        ok, msg = ws.start_parallel(raw_tasks)
        return (HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT), {"ok": ok, "message": msg}
    if path == "/api/git/checkout":
        return HTTPStatus.OK, git_checkout_branch(
            repo, str(body.get("branch") or ""), create=bool(body.get("create", False))
        )
    if path == "/api/git/stage":
        return HTTPStatus.OK, git_stage(
            repo, str(body.get("path") or ""), unstage=bool(body.get("unstage", False))
        )
    if path == "/api/git/hunk":
        return HTTPStatus.OK, ws.apply_hunk(
            hunk_id=str(body.get("id") or ""),
            patch=str(body.get("patch") or ""),
            reverse=bool(body.get("reverse", False)),
        )
    if path == "/api/git/commit":
        return HTTPStatus.OK, git_commit(repo, str(body.get("message") or ""))
    if path == "/api/git/push":
        return HTTPStatus.OK, git_push(repo, approved=bool(body.get("approved", False)))
    if path == "/api/git/pr":
        return HTTPStatus.OK, gh_create_pr(
            repo,
            title=str(body.get("title") or ""),
            body=str(body.get("body") or ""),
            approved=bool(body.get("approved", False)),
        )
    if path == "/api/git/fetch":
        return HTTPStatus.OK, git_fetch(repo)
    if path == "/api/git/pull":
        res = git_pull(
            repo,
            ff_only=bool(body.get("ff_only", True)),
            approved=bool(body.get("approved", False)),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/git/stash":
        res = git_stash(
            repo,
            action=str(body.get("action") or "list"),
            message=str(body.get("message") or ""),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/git/conflict/resolve":
        res = git_resolve_conflict(
            repo,
            str(body.get("path") or ""),
            strategy=str(body.get("strategy") or ""),
            approved=bool(body.get("approved", False)),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/git/clone":
        res = git_clone_repo(
            str(body.get("url") or ""),
            parent_dir=repo.parent,
            folder_name=str(body.get("folder") or ""),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/ide/edit-selection":
        rel = str(body.get("path") or "").strip()
        res = ws.ide_edit_selection(
            rel_path=rel,
            selection=str(body.get("selection") or ""),
            instruction=str(body.get("instruction") or ""),
            before=str(body.get("before") or ""),
            after=str(body.get("after") or ""),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/rules":
        target = str(body.get("target") or "memory_md")
        content = str(body.get("content") or "")
        if target == "agents_md":
            blocked, reason = is_protected_write_path("AGENTS.md")
            if blocked:
                return HTTPStatus.FORBIDDEN, {"ok": False, "error": reason}
            atomic_write_text(repo / "AGENTS.md", redact_text(content))
        else:
            fdir = resolve_forge_dir(repo, load_config(repo_root=repo))
            atomic_write_text(fdir / "memory.md", redact_text(content))
        return HTTPStatus.OK, {"ok": True}
    if path == "/api/settings":
        raw_values = body.get("values")
        if raw_values is None:
            raw_values = {}
        if not isinstance(raw_values, dict):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "values must be a JSON object."}
        res = update_local_env(repo, raw_values)
        if res.get("ok"):
            ws.invalidate_gateway()
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/ide/rename":
        res = ws.ide_rename(
            str(body.get("old_name") or ""),
            str(body.get("new_name") or ""),
            dry_run=bool(body.get("dry_run", True)),
            approved=bool(body.get("approved", False)),
        )
        return (HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST), res
    if path == "/api/ide/complete":
        res = ws.ide_complete(
            rel_path=str(body.get("path") or "").strip(),
            prefix=str(body.get("prefix") or ""),
            suffix=str(body.get("suffix") or ""),
        )
        return HTTPStatus.OK, res
    if path == "/api/terminal":
        cmd = str(body.get("command") or "").strip()
        if not cmd:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "command is required"}
        return ws.run_terminal_command(cmd, approved=bool(body.get("approved", False)))
    if path == "/api/pty/start":
        cols, rows = _parse_dims(body)
        return ws.pty_start(cols=cols, rows=rows)
    if path == "/api/pty/write":
        data = body.get("data")
        if not isinstance(data, str):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "string data is required"}
        return ws.pty_write(data)
    if path == "/api/pty/resize":
        cols, rows = _parse_dims(body)
        return HTTPStatus.OK, ws.pty_resize(cols, rows)
    if path == "/api/pty/stop":
        return HTTPStatus.OK, ws.pty_stop()
    return HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint."}
