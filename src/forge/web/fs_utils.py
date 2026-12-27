"""Filesystem, EOL/BOM-safe writes, and safe environment config helpers for Forge Web IDE."""

from __future__ import annotations

import contextlib
import os
import re
import sys
from pathlib import Path
from typing import Any

from forge import __version__
from forge.config import load_config
from forge.safety.path_policy import is_sensitive_read_path
from forge.store.lock import atomic_write_text

_IGNORED_TREE_DIRS = frozenset(
    {
        ".git",
        ".forge",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|\x07"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI OSC/CSI/control escape sequences for clean plain-text terminal output."""
    return _ANSI_RE.sub("", text)


def write_preserving_eol_and_bom(target: Path, content: str) -> None:
    """Atomically write `content` preserving any existing UTF-8 BOM and CRLF/LF convention."""
    has_bom = False
    use_crlf = False
    if target.is_file():
        with contextlib.suppress(OSError):
            existing = target.read_bytes()
            has_bom = existing.startswith(b"\xef\xbb\xbf")
            sample = existing[3:] if has_bom else existing
            use_crlf = b"\r\n" in sample
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if use_crlf:
        normalized = normalized.replace("\n", "\r\n")
    raw = normalized.encode("utf-8")
    if has_bom:
        raw = b"\xef\xbb\xbf" + raw
    from forge.store.lock import atomic_write_bytes

    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, raw)


def list_repo_tree(repo_root: Path, max_files: int = 800) -> list[str]:
    """List repo files using pruned `os.walk` so huge ignored dirs are never descended into."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_TREE_DIRS)
        base = Path(dirpath)
        for fname in sorted(filenames):
            if len(files) >= max_files:
                return files
            fp = base / fname
            try:
                rel = fp.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if is_sensitive_read_path(rel):
                continue
            files.append(rel)
    return files


def available_sandboxes() -> list[str]:
    """Detect command sandbox backends available on this host."""
    options = ["host", "worktree"]
    if sys.platform == "win32":
        options.append("win-restricted")
    else:
        from forge.sandbox.os_sandbox import detect_os_sandbox_backend

        if detect_os_sandbox_backend() != "none":
            options.append("os")
    from forge.sandbox.container import DockerSandbox

    if DockerSandbox.is_available():
        options.append("docker")
    return options


def read_safe_env_status(repo_root: Path) -> dict[str, Any]:
    """Return safe config & provider readiness (NEVER returns raw API key values)."""
    cfg = load_config(repo_root=repo_root)
    return {
        "version": __version__,
        "repo_name": repo_root.name,
        "repo_root": str(repo_root),
        "mode": cfg.forge_mode.value,
        "default_model": cfg.default_model,
        "fast_model": cfg.fast_model,
        "max_steps": cfg.max_steps,
        "max_repairs": cfg.max_repairs,
        "ollama_base_url": cfg.ollama_base_url,
        "ollama_model": cfg.ollama_model,
        "ollama_embed_model": cfg.ollama_embed_model,
        "providers": {
            "groq": bool(cfg.groq_api_key and cfg.groq_api_key.get_secret_value().strip()),
            "gemini": bool(cfg.gemini_api_key and cfg.gemini_api_key.get_secret_value().strip()),
            "openrouter": bool(
                cfg.openrouter_api_key and cfg.openrouter_api_key.get_secret_value().strip()
            ),
            "openai": bool(cfg.openai_api_key and cfg.openai_api_key.get_secret_value().strip()),
            "anthropic": bool(
                cfg.anthropic_api_key and cfg.anthropic_api_key.get_secret_value().strip()
            ),
            "ollama": bool(cfg.ollama_model.strip()),
        },
        "sandboxes": available_sandboxes(),
    }


def update_local_env(repo_root: Path, updates: dict[str, str]) -> dict[str, Any]:
    """Safely update allowlisted keys in `<repo_root>/.env` without echoing secret values."""
    allowed_keys = {
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "OLLAMA_EMBED_MODEL",
        "DEFAULT_MODEL",
        "FAST_MODEL",
        "PROVIDER_ORDER",
        "FORGE_MODE",
    }
    clean_updates: dict[str, str] = {}
    from urllib.parse import urlparse

    from forge.config import PROVIDER_ORDER_DEFAULT

    for k, v in updates.items():
        key = str(k).strip().upper()
        if key not in allowed_keys:
            continue
        val = str(v).replace("\r", "").replace("\n", "").strip()
        if not val:
            continue
        if key == "FORGE_MODE" and val.lower() not in {"ask", "edit", "auto"}:
            return {"ok": False, "error": f"Invalid FORGE_MODE: {val!r} (expected ask|edit|auto)."}
        if key == "OLLAMA_BASE_URL":
            parsed = urlparse(val)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return {"ok": False, "error": f"Invalid OLLAMA_BASE_URL: {val!r}."}
        if key == "PROVIDER_ORDER":
            parts = [p.strip().lower() for p in val.split(",") if p.strip()]
            bad = [p for p in parts if p not in PROVIDER_ORDER_DEFAULT]
            if not parts or bad:
                return {
                    "ok": False,
                    "error": f"Invalid PROVIDER_ORDER entries: {', '.join(bad) or 'empty'}.",
                }
            val = ",".join(dict.fromkeys(parts))
        clean_updates[key] = val
    if not clean_updates:
        return {"ok": False, "error": "No valid settings provided."}
    env_path = repo_root / ".env"
    existing_lines = (
        env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if env_path.is_file()
        else []
    )
    written: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            k_part = line.split("=", 1)[0].strip().upper()
            if k_part in clean_updates:
                new_lines.append(f"{k_part}={clean_updates[k_part]}")
                written.add(k_part)
                continue
        new_lines.append(line)
    for key, val in clean_updates.items():
        if key not in written:
            new_lines.append(f"{key}={val}")
    atomic_write_text(env_path, "\n".join(new_lines) + "\n")
    return {"ok": True, "updated_keys": sorted(clean_updates.keys())}
