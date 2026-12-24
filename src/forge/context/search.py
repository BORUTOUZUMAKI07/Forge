"""Task keyword extraction and targeted repo search helpers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from forge.tools.search import _search_python, _search_with_rg

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "then",
        "have",
        "will",
        "should",
        "could",
        "would",
        "make",
        "sure",
        "only",
        "also",
        "fix",
        "bug",
        "error",
        "task",
        "repo",
        "code",
        "file",
        "files",
        "change",
        "update",
        "check",
        "run",
        "test",
        "tests",
        "failing",
        "fail",
        "pass",
        "passing",
    }
)


def extract_task_keywords(task: str, *, max_keywords: int = 8) -> list[str]:
    """Extract distinctive identifiers and keywords from a task description."""
    # Prefer code-like identifiers (snake_case, camelCase, filenames, dotted names)
    raw_tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_./-]{2,}", task)
    scored: dict[str, int] = {}
    for tok in raw_tokens:
        cleaned = tok.strip(".-/")
        lowered = cleaned.lower()
        if len(cleaned) < 3 or lowered in _STOPWORDS:
            continue
        score = 1
        if "_" in cleaned or "." in cleaned or "/" in cleaned:
            score += 3
        if any(ch.isupper() for ch in cleaned[1:]):
            score += 2
        if score > scored.get(cleaned, 0):
            scored[cleaned] = score

    ordered = sorted(scored.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0].lower()))
    return [k for k, _ in ordered[:max_keywords]]


def search_relevant_snippets(
    repo_root: Path,
    keywords: list[str],
    *,
    max_per_keyword: int = 10,
    max_total: int = 30,
) -> list[dict[str, Any]]:
    """Search repository for task keywords, returning deduplicated snippet dicts."""
    import shutil

    rg_bin = shutil.which("rg")
    seen: set[tuple[str, int]] = set()
    results: list[dict[str, Any]] = []

    for kw in keywords:
        if len(results) >= max_total:
            break
        try:
            if rg_bin:
                hits, _ = _search_with_rg(
                    rg_bin=rg_bin,
                    pattern=re.escape(kw),
                    search_root=repo_root,
                    repo_root=repo_root,
                    glob=None,
                    max_results=max_per_keyword,
                    case_sensitive=False,
                    timeout=10.0,
                )
            else:
                hits, _ = _search_python(
                    pattern=re.escape(kw),
                    search_root=repo_root,
                    repo_root=repo_root,
                    glob=None,
                    max_results=max_per_keyword,
                    case_sensitive=False,
                )
        except Exception:
            continue

        for hit in hits:
            key = (str(hit["path"]), int(hit["line"]))
            if key in seen:
                continue
            seen.add(key)
            results.append({**hit, "keyword": kw})
            if len(results) >= max_total:
                break

    return results
