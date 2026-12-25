"""Deterministic context assembler respecting MAX_CONTEXT_CHARS and priority ordering."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from forge.context.index import CodeIndex
from forge.context.polyglot import POLYGLOT_EXTS
from forge.context.ranking import (
    PRIORITY_ERROR,
    PRIORITY_GIT,
    PRIORITY_RULES,
    PRIORITY_SEARCH,
    PRIORITY_SOURCE,
    PRIORITY_TASK,
    EvidenceItem,
    rank_evidence,
    score_path_relevance,
)
from forge.context.repo_map import RepoMap, build_repo_map
from forge.context.search import extract_task_keywords, search_relevant_snippets
from forge.context.symbols import build_symbol_outline
from forge.safety.path_policy import is_sensitive_read_path
from forge.safety.redact import redact_text
from forge.tools.git_tools import get_git_diff_text, get_git_status_text


class ContextBundle(BaseModel):
    repo_map: RepoMap
    items: list[EvidenceItem] = Field(default_factory=list)
    rendered_text: str
    truncated: bool = False
    chars_used: int = 0


def _read_truncated_file(path: Path, max_chars: int = 8000) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(max(max_chars * 4, 65536))
        if b"\x00" in raw[:4096]:
            return ""
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"


class ContextAssembler:
    """Builds bounded, ranked, redacted context packs for the agent."""

    def __init__(
        self,
        *,
        max_context_chars: int = 120000,
        max_file_chars: int = 8000,
        max_prompt_tokens: int | None = None,
        forge_dir: str = ".forge",
        use_code_index: bool = True,
    ) -> None:
        self.max_context_chars = max_context_chars
        self.max_file_chars = max_file_chars
        # Reserve margin (~25%) for system prompt, mode instructions, and compacted history.
        self.max_prompt_tokens = max_prompt_tokens
        self.forge_dir = forge_dir
        self.use_code_index = use_code_index

    def assemble(
        self,
        repo_root: Path,
        task: str,
        *,
        latest_error: str = "",
        touched_files: list[str] | None = None,
        extra_files: list[str] | None = None,
        max_source_files: int = 8,
    ) -> ContextBundle:
        root = repo_root.resolve()
        repo_map = build_repo_map(root)
        keywords = extract_task_keywords(task + ("\n" + latest_error if latest_error else ""))

        items: list[EvidenceItem] = [
            EvidenceItem(
                kind="task",
                source="user_task",
                content=redact_text(task),
                priority=PRIORITY_TASK,
                recency=100,
                relevance=10.0,
            )
        ]

        # 2. Repo rules / instructions / durable project memory
        for candidate_name in ("AGENTS.md", ".forge/memory.md", "README.md"):
            rule_path = root / candidate_name
            if rule_path.is_file():
                body = _read_truncated_file(rule_path, max_chars=4000)
                if body.strip():
                    items.append(
                        EvidenceItem(
                            kind="rules",
                            source=candidate_name,
                            content=redact_text(body),
                            priority=PRIORITY_RULES,
                            recency=55 if candidate_name == ".forge/memory.md" else 50,
                            relevance=5.0,
                        )
                    )

        # 3. Failing command / error output (highest recency)
        if latest_error.strip():
            items.append(
                EvidenceItem(
                    kind="error",
                    source="latest_error",
                    content=redact_text(latest_error[-6000:]),
                    priority=PRIORITY_ERROR,
                    recency=200,
                    relevance=10.0,
                )
            )

        # 4. Git status + diff
        status_txt = get_git_status_text(root)
        diff_txt = get_git_diff_text(root)
        git_parts: list[str] = []
        if status_txt:
            git_parts.append(f"git status:\n{status_txt}")
        if diff_txt:
            git_parts.append(f"git diff:\n{diff_txt[:6000]}")
        if git_parts:
            items.append(
                EvidenceItem(
                    kind="git",
                    source="git_state",
                    content=redact_text("\n\n".join(git_parts)),
                    priority=PRIORITY_GIT,
                    recency=90,
                    relevance=4.0,
                )
            )

        # Repo map summary
        items.append(
            EvidenceItem(
                kind="repo_map",
                source="repo_map",
                content=repo_map.to_compact_text(max_files=80),
                priority=PRIORITY_SOURCE,
                recency=10,
                relevance=1.0,
            )
        )

        # 5. Relevant source/test files (prioritizing touched files, explicit extras, then lexical score)
        def _safe_repo_rel(raw_rel: str) -> str | None:
            norm = raw_rel.replace("\\", "/")
            if is_sensitive_read_path(norm):
                return None
            try:
                resolved = (root / norm).resolve()
                resolved_rel = resolved.relative_to(root).as_posix()
            except (OSError, ValueError):
                return None
            if is_sensitive_read_path(resolved_rel) or not resolved.is_file():
                return None
            return resolved_rel

        chosen: list[str] = []
        for f in (touched_files or []) + (extra_files or []):
            safe_rel = _safe_repo_rel(f)
            if safe_rel is not None and safe_rel not in chosen:
                chosen.append(safe_rel)

        # Search hits
        search_hits = search_relevant_snippets(root, keywords, max_total=24) if keywords else []
        search_hit_files: dict[str, float] = {}
        for hit in search_hits:
            p = str(hit["path"])
            search_hit_files[p] = search_hit_files.get(p, 0.0) + 1.0

        candidate_scores: list[tuple[float, str]] = []
        for rel in repo_map.files:
            if rel in chosen or is_sensitive_read_path(rel):
                continue
            if rel in {"README.md", "AGENTS.md"}:
                continue
            if rel.endswith((".lock", ".png", ".jpg", ".gif", ".ico", ".pdf", ".zip")):
                continue
            score = score_path_relevance(rel, keywords) + search_hit_files.get(rel, 0.0)
            dot = rel.rfind(".")
            ext = rel[dot:].lower() if dot >= 0 else ""
            if ext in {".py", ".pyi"} or ext in POLYGLOT_EXTS:
                score += 0.5
            candidate_scores.append((score, rel))

        candidate_scores.sort(key=lambda pair: (-pair[0], pair[1]))
        for _, rel in candidate_scores:
            if len(chosen) >= max_source_files:
                break
            chosen.append(rel)

        for rel in chosen[:max_source_files]:
            safe_rel = _safe_repo_rel(rel)
            if safe_rel is None:
                continue
            full = (root / safe_rel).resolve()
            raw_content = _read_truncated_file(full, max_chars=self.max_file_chars)
            if not raw_content:
                continue
            numbered = "\n".join(
                f"{i}: {line}" for i, line in enumerate(raw_content.splitlines(), 1)
            )
            items.append(
                EvidenceItem(
                    kind="source",
                    source=rel,
                    content=redact_text(numbered),
                    priority=PRIORITY_SOURCE,
                    recency=60 if rel in (touched_files or []) else 20,
                    relevance=score_path_relevance(rel, keywords) + search_hit_files.get(rel, 0.0),
                )
            )

        # AST symbol outline for top relevant Python files
        symbol_outline = build_symbol_outline(root, chosen[:max_source_files])
        if symbol_outline.strip():
            items.append(
                EvidenceItem(
                    kind="symbols",
                    source="ast_outline",
                    content=redact_text(symbol_outline),
                    priority=PRIORITY_SOURCE,
                    recency=35,
                    relevance=3.0,
                )
            )

        # Persistent code-index summary (definitions, callers, BM25/FTS5 hits)
        if self.use_code_index and keywords:
            try:
                with CodeIndex(root, forge_dir=self.forge_dir) as idx:
                    idx.sync()
                    index_summary = idx.summary_for_keywords(keywords, limit=10)
            except Exception:
                index_summary = ""
            if index_summary.strip():
                items.append(
                    EvidenceItem(
                        kind="index",
                        source="code_index",
                        content=redact_text(index_summary),
                        priority=PRIORITY_SEARCH,
                        recency=30,
                        relevance=3.5,
                    )
                )

        # 6. Search snippet summary
        if search_hits:
            snippet_lines = [f"{h['path']}:{h['line']}: {h['text']}" for h in search_hits[:20]]
            items.append(
                EvidenceItem(
                    kind="search",
                    source="search_snippets",
                    content=redact_text("\n".join(snippet_lines)),
                    priority=PRIORITY_SEARCH,
                    recency=15,
                    relevance=2.0,
                )
            )

        ranked = rank_evidence(items)
        effective_char_cap = self.max_context_chars
        if self.max_prompt_tokens is not None and self.max_prompt_tokens > 0:
            # ~4 chars/token estimate, reserving up to 25% (min 1000 tokens if budget allows)
            # for system prompt, task instructions, and history framing.
            reserve = min(max(0, self.max_prompt_tokens // 4), 2500)
            usable_tokens = max(128, self.max_prompt_tokens - reserve)
            effective_char_cap = min(effective_char_cap, usable_tokens * 4)

        sections: list[str] = []
        used = 0
        truncated = False

        for item in ranked:
            section = f"## [{item.kind.upper()}] {item.source}\n{item.content}\n"
            sep_cost = 1 if sections else 0
            if used + sep_cost + len(section) > effective_char_cap:
                remaining = effective_char_cap - used - sep_cost
                if remaining > 200:
                    sections.append(section[: remaining - 30] + "\n... [context budget reached]\n")
                truncated = True
                break
            sections.append(section)
            used += sep_cost + len(section)

        rendered = "\n".join(sections)
        if len(rendered) > effective_char_cap:
            rendered = rendered[:effective_char_cap]
            truncated = True
        return ContextBundle(
            repo_map=repo_map,
            items=ranked,
            rendered_text=rendered,
            truncated=truncated,
            chars_used=len(rendered),
        )
