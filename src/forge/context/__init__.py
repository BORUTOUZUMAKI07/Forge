"""Context engine: repo map, search, evidence ranking, compaction, and prompt assembly."""

from forge.context.assembler import ContextAssembler, ContextBundle
from forge.context.compaction import ConversationState, compact_history
from forge.context.ranking import EvidenceItem, rank_evidence
from forge.context.repo_map import RepoMap, build_repo_map
from forge.context.search import extract_task_keywords, search_relevant_snippets

__all__ = [
    "ContextAssembler",
    "ContextBundle",
    "ConversationState",
    "EvidenceItem",
    "RepoMap",
    "build_repo_map",
    "compact_history",
    "extract_task_keywords",
    "rank_evidence",
    "search_relevant_snippets",
]
