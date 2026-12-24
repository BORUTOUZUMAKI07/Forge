"""Evidence priority ranking honoring the Forge context ordering rules."""

from __future__ import annotations

from pydantic import BaseModel

# Priority tiers matching the spec (lower number = higher priority).
PRIORITY_TASK = 1
PRIORITY_RULES = 2
PRIORITY_ERROR = 3
PRIORITY_GIT = 4
PRIORITY_SOURCE = 5
PRIORITY_SEARCH = 6
PRIORITY_WEB = 7


class EvidenceItem(BaseModel):
    kind: str  # task | rules | error | git | source | search | web | repo_map
    source: str
    content: str
    priority: int
    relevance: float = 0.0
    recency: int = 0


def rank_evidence(items: list[EvidenceItem]) -> list[EvidenceItem]:
    """Sort evidence by priority tier (asc), recency (desc), and relevance (desc)."""
    return sorted(
        items,
        key=lambda item: (item.priority, -item.recency, -item.relevance, item.source),
    )


def score_path_relevance(rel_path: str, keywords: list[str]) -> float:
    """Compute a simple lexical relevance score for a repo-relative file path."""
    lowered = rel_path.lower()
    score = 0.0
    for kw in keywords:
        kw_low = kw.lower()
        if kw_low in lowered:
            score += 2.0
        else:
            # Match bare stem if keyword is a filename or dotted symbol
            stem = kw_low.split("/")[-1].split(".")[0]
            if len(stem) >= 3 and stem in lowered:
                score += 1.0
    if "test" in lowered:
        score += 0.3
    return score
