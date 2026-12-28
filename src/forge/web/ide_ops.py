"""Local IDE intelligence helpers for Forge Web IDE (CodeIndex + optional fast inline completion)."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx

from forge.config import load_config
from forge.context.index import CodeIndex
from forge.gateway.router import build_gateway
from forge.safety.path_policy import is_protected_write_path, is_sensitive_read_path
from forge.safety.redact import redact_text
from forge.types import Message
from forge.web.fs_utils import read_safe_env_status, write_preserving_eol_and_bom

_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]{0,100}$")
_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*|\s*```$")


def _is_loopback_ollama_url(raw_url: str) -> bool:
    from urllib.parse import urlparse

    try:
        parsed = urlparse(raw_url.strip())
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host in {"127.0.0.1", "localhost", "::1"}


def check_providers_status(repo_root: Path) -> dict[str, Any]:
    """Return safe provider readiness including live local Ollama reachability (never returns secrets)."""
    status = read_safe_env_status(repo_root)
    ollama_url = str(status.get("ollama_base_url") or "http://127.0.0.1:11434").rstrip("/")
    ollama_reachable = False
    ollama_models: list[str] = []
    if _is_loopback_ollama_url(ollama_url):
        try:
            with httpx.Client(timeout=0.8, trust_env=False, follow_redirects=False) as client:
                resp = client.get(f"{ollama_url}/api/tags")
                if resp.status_code < 400:
                    data = resp.json()
                    ollama_reachable = True
                    raw_models = data.get("models") or []
                    if isinstance(raw_models, list):
                        ollama_models = [
                            str(m.get("name") or "")
                            for m in raw_models[:12]
                            if isinstance(m, dict) and m.get("name")
                        ]
        except Exception:
            ollama_reachable = False
    cfg = load_config(repo_root=repo_root)
    status["provider_order"] = list(cfg.provider_order)
    status["ollama_reachable"] = ollama_reachable
    status["ollama_models"] = ollama_models
    return status


def ide_definition(idx: CodeIndex, name: str, *, current_path: str = "") -> dict[str, Any]:
    """Find best definition for `name` (preferring same-file symbol, then exact name match)."""
    sym = name.strip()
    if not _IDENT_RE.match(sym):
        return {"ok": False, "error": "Invalid symbol name.", "definitions": []}
    defs = idx.find_definition(sym, limit=20)
    if not defs:
        return {"ok": True, "name": sym, "definitions": []}
    defs.sort(
        key=lambda d: (
            0 if d.get("path") == current_path else 1,
            0 if d.get("name") == sym else 1,
            str(d.get("path") or ""),
            int(d.get("line") or 1),
        )
    )
    return {"ok": True, "name": sym, "definitions": defs}


def ide_references(idx: CodeIndex, name: str, *, limit: int = 100) -> dict[str, Any]:
    """Find indexed references + definitions for `name` across the repository."""
    sym = name.strip()
    if not _IDENT_RE.match(sym):
        return {"ok": False, "error": "Invalid symbol name.", "references": []}
    defs = idx.find_definition(sym, limit=20)
    refs = idx.find_references(sym, limit=limit)
    seen: set[tuple[str, int]] = set()
    merged: list[dict[str, Any]] = []
    for d in defs:
        p = str(d.get("path") or "")
        ln = int(d.get("line") or 1)
        if not p or (p, ln) in seen:
            continue
        seen.add((p, ln))
        merged.append(
            {"path": p, "line": ln, "col": 0, "kind": "def", "label": str(d.get("kind") or "def")}
        )
    for r in refs:
        p = str(r.get("path") or "")
        ln = int(r.get("line") or 1)
        if not p or (p, ln) in seen:
            continue
        seen.add((p, ln))
        merged.append(
            {"path": p, "line": ln, "col": int(r.get("col") or 0), "kind": "ref", "label": "ref"}
        )
    return {"ok": True, "name": sym, "references": merged[:limit]}


def ide_rename(
    repo_root: Path,
    idx: CodeIndex,
    old_name: str,
    new_name: str,
    *,
    dry_run: bool = True,
    approved: bool = False,
) -> dict[str, Any]:
    """Preview or apply whole-word symbol rename across indexed repo files (preserving BOM/EOL)."""
    old_sym = old_name.strip()
    new_sym = new_name.strip()
    if not _IDENT_RE.match(old_sym) or not _IDENT_RE.match(new_sym):
        return {"ok": False, "error": "Old and new names must be valid identifiers."}
    if old_sym == new_sym:
        return {"ok": False, "error": "New symbol name matches current name."}
    if not dry_run and not approved:
        return {"ok": False, "error": "Rename requires explicit approval (approved=True)."}

    line_map: dict[str, set[int]] = defaultdict(set)
    for d in idx.find_definition(old_sym, limit=100):
        line_map[str(d["path"])].add(int(d["line"]))
    for r in idx.find_references(old_sym, limit=200):
        line_map[str(r["path"])].add(int(r["line"]))

    token_re = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(old_sym)}(?![A-Za-z0-9_$])")
    file_plans: list[dict[str, Any]] = []
    total_edits = 0
    applied_files: list[str] = []
    from forge.context.polyglot import POLYGLOT_EXTS, strip_comments_and_strings

    for rel, lines_set in sorted(line_map.items()):
        if is_sensitive_read_path(rel):
            continue
        blocked, _ = is_protected_write_path(rel)
        if blocked:
            continue
        fp = (repo_root / rel).resolve()
        try:
            fp.relative_to(repo_root.resolve())
        except ValueError:
            continue
        if not fp.is_file():
            continue
        raw_text = fp.read_text(encoding="utf-8", errors="replace")
        file_lines = raw_text.splitlines(keepends=True)
        suffix_low = fp.suffix.lower()
        code_lines: list[str] | None = None
        if suffix_low in POLYGLOT_EXTS:
            code_lines = strip_comments_and_strings(raw_text, suffix=suffix_low).splitlines(
                keepends=True
            )
        changed_lines: list[int] = []
        file_count = 0
        for ln_no in sorted(lines_set):
            if 1 <= ln_no <= len(file_lines):
                orig_line = file_lines[ln_no - 1]
                mask_line = (
                    code_lines[ln_no - 1]
                    if code_lines is not None and ln_no - 1 < len(code_lines)
                    else orig_line
                )
                # Only replace identifier matches outside strings/comments when lexed.
                spans = [m.span() for m in token_re.finditer(mask_line)]
                if suffix_low in {".py", ".pyi"} and spans:
                    # Guard Python `#` comment tail safely.
                    hash_idx = orig_line.find("#")
                    if hash_idx >= 0 and not any(ch in orig_line[:hash_idx] for ch in ('"', "'")):
                        spans = [(s, e) for s, e in spans if e <= hash_idx]
                if spans:
                    parts: list[str] = []
                    cursor = 0
                    for start_i, end_i in spans:
                        parts.append(orig_line[cursor:start_i])
                        parts.append(new_sym)
                        cursor = end_i
                    parts.append(orig_line[cursor:])
                    file_lines[ln_no - 1] = "".join(parts)
                    changed_lines.append(ln_no)
                    file_count += len(spans)
        if file_count > 0:
            total_edits += file_count
            file_plans.append({"path": rel, "count": file_count, "lines": changed_lines[:30]})
            if not dry_run:
                write_preserving_eol_and_bom(fp, "".join(file_lines))
                applied_files.append(rel)

    if not dry_run and applied_files:
        idx.sync()

    return {
        "ok": True,
        "dry_run": dry_run,
        "old_name": old_sym,
        "new_name": new_sym,
        "file_count": len(file_plans),
        "total_edits": total_edits,
        "files": file_plans,
        "applied_files": applied_files,
    }


def ide_inline_complete(
    repo_root: Path,
    *,
    rel_path: str,
    prefix: str,
    suffix: str,
    gateway: Any = None,
) -> dict[str, Any]:
    """Generate a short ghost-text completion via the user's configured fast provider."""
    if rel_path and is_sensitive_read_path(rel_path):
        return {"ok": False, "error": "Refusing inline completion on sensitive file."}
    owns_gateway = gateway is None
    if owns_gateway:
        cfg = load_config(repo_root=repo_root)
        gw = build_gateway(cfg)
    else:
        gw = gateway
    try:
        if not gw.configured_providers():
            return {"ok": False, "error": "No LLM provider configured."}
        safe_prefix = redact_text(prefix[-2400:])
        safe_suffix = redact_text(suffix[:800])
        prompt = (
            f"File: {rel_path}\n"
            "Complete the code right at <CURSOR>. Output ONLY the raw continuation text "
            "(no markdown fences, no explanations, at most 4 lines).\n\n"
            f"{safe_prefix}<CURSOR>{safe_suffix}"
        )
        resp = gw.complete(
            [
                Message(
                    role="system",
                    content="You are an inline code completion engine. Return only the exact code continuation.",
                ),
                Message(role="user", content=prompt),
            ],
            fast=True,
            temperature=0.1,
            max_tokens=120,
            timeout_seconds=4.0,
        )
        text = _FENCE_RE.sub("", resp.text.strip("\r\n"))
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(lines[1:])
        lines_out = text.splitlines()[:6]
        completion = "\n".join(lines_out)[:240]
        return {
            "ok": bool(completion),
            "completion": completion,
            "provider": resp.provider,
            "model": resp.model,
        }
    except Exception as exc:
        return {"ok": False, "error": redact_text(str(exc)[:200])}
    finally:
        if owns_gateway:
            gw.close()


def ide_file_outline(repo_root: Path, rel_path: str) -> dict[str, Any]:
    """Return structured symbol outline (classes/functions/methods) for one repo file."""
    norm = rel_path.replace("\\", "/").strip()
    if not norm:
        return {"ok": False, "error": "path is required", "symbols": []}
    if is_sensitive_read_path(norm):
        return {"ok": False, "error": "Sensitive file access blocked.", "symbols": []}
    from forge.lsp.client import get_symbols_with_fallback

    data = get_symbols_with_fallback(repo_root, norm)
    return {"ok": True, **data}


def ide_edit_selection(
    repo_root: Path,
    *,
    rel_path: str,
    selection: str,
    instruction: str,
    before: str = "",
    after: str = "",
    gateway: Any = None,
) -> dict[str, Any]:
    """Generate a preview-only inline edit (Cursor `Ctrl+I` style) without modifying disk."""
    import difflib

    if rel_path and is_sensitive_read_path(rel_path):
        return {"ok": False, "error": "Refusing inline edit on sensitive file."}
    if not selection.strip():
        return {"ok": False, "error": "Select code in the editor first."}
    if not instruction.strip():
        return {"ok": False, "error": "Enter an edit instruction."}
    if len(selection) > 24_000:
        return {"ok": False, "error": "Selection is too large (max 24,000 characters)."}
    owns_gateway = gateway is None
    if owns_gateway:
        cfg = load_config(repo_root=repo_root)
        gw = build_gateway(cfg)
    else:
        gw = gateway
    try:
        if not gw.configured_providers():
            return {"ok": False, "error": "No LLM provider configured."}
        safe_before = redact_text(before[-1000:])
        safe_sel = redact_text(selection)
        safe_after = redact_text(after[:1000:])
        safe_inst = redact_text(instruction.strip()[:1000])
        prompt = (
            f"File: {rel_path}\n"
            f"Instruction: {safe_inst}\n\n"
            "Context before selection:\n"
            f"{safe_before}\n\n"
            "Replace ONLY the selected code below. Output ONLY the replacement code "
            "(no markdown fences, no commentary, preserve indentation):\n"
            f"{safe_sel}\n\n"
            "Context after selection:\n"
            f"{safe_after}"
        )
        resp = gw.complete(
            [
                Message(
                    role="system",
                    content=(
                        "You are a precise inline code editor. Return ONLY the exact replacement "
                        "code for the selected block with no markdown fences or explanations."
                    ),
                ),
                Message(role="user", content=prompt),
            ],
            fast=False,
            temperature=0.1,
            max_tokens=1600,
            timeout_seconds=25.0,
        )
        proposed = _FENCE_RE.sub("", resp.text.strip("\r\n"))
        if proposed.startswith("```"):
            lines = proposed.splitlines()
            proposed = "\n".join(lines[1:])
        if not proposed:
            return {"ok": False, "error": "Model returned an empty replacement."}
        diff_lines = list(
            difflib.unified_diff(
                selection.splitlines(keepends=True),
                proposed.splitlines(keepends=True),
                fromfile=f"a/{rel_path or 'selection'}",
                tofile=f"b/{rel_path or 'selection'}",
            )
        )
        return {
            "ok": True,
            "original": selection,
            "proposed": proposed,
            "diff": redact_text("".join(diff_lines)),
            "provider": resp.provider,
            "model": resp.model,
        }
    except Exception as exc:
        return {"ok": False, "error": redact_text(str(exc)[:240])}
    finally:
        if owns_gateway:
            gw.close()
