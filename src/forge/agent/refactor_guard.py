"""Pre-verify Python syntax checking and cross-file caller-impact analysis.

Helps every model tier (including smaller/free-tier LLMs) succeed on multi-file
refactors by catching syntax errors instantly and warning about affected callers
when a function/method signature is modified.
"""

from __future__ import annotations

import ast
import re
import warnings
from pathlib import Path

from forge.context.index import CodeIndex

_DEF_LINE_RE = re.compile(r"^[+-]\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.MULTILINE)


def check_python_syntax(repo_root: Path, rel_paths: list[str]) -> list[str]:
    """Return concise SyntaxError descriptions for any broken `.py` files just written."""
    errors: list[str] = []
    for rel in rel_paths:
        if not rel.lower().endswith(".py"):
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        try:
            source = full.read_text(encoding="utf-8", errors="replace")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast.parse(source, filename=rel)
        except SyntaxError as exc:
            line_no = exc.lineno or 0
            msg = exc.msg or "invalid syntax"
            errors.append(f"{rel}:{line_no}: SyntaxError: {msg}")
        except OSError:
            continue
    return errors


def find_signature_impact(
    repo_root: Path,
    unified_diff: str,
    *,
    forge_dir: str = ".forge",
    max_symbols: int = 5,
    max_callers_per_symbol: int = 6,
) -> list[str]:
    """Return concise caller-impact hints for any `def` signatures modified in `unified_diff`."""
    candidates = list(dict.fromkeys(_DEF_LINE_RE.findall(unified_diff)))[:max_symbols]
    if not candidates:
        return []
    warnings: list[str] = []
    try:
        with CodeIndex(repo_root, forge_dir=forge_dir) as idx:
            idx.sync()
            for sym in candidates:
                callers = idx.find_callers(sym, limit=max_callers_per_symbol)
                if not callers:
                    continue
                locs = ", ".join(f"{c['path']}:{c['line']} ({c['caller']})" for c in callers)
                warnings.append(
                    f"IMPACT WARNING: signature of `{sym}()` changed — check caller(s): {locs}"
                )
    except Exception:
        return []
    return warnings
