"""Verdict builder ensuring honest, evidence-backed final statuses."""

from __future__ import annotations

from forge.types import (
    BudgetSnapshot,
    FinalVerdict,
    VerdictStatus,
    VerificationResult,
)


def build_final_verdict(
    *,
    session_id: str,
    status: VerdictStatus,
    reason: str,
    verification: VerificationResult | None = None,
    diff_summary: str = "",
    changed_files: list[str] | None = None,
    budget: BudgetSnapshot | None = None,
    cost_known: bool = False,
    provider_unavailable: bool = False,
) -> FinalVerdict:
    """Build FinalVerdict without fabricating cost or verification results."""
    # Enforce non-negotiable rule: VERIFIED_PASS requires an actual passing VerificationResult.
    final_status = status
    final_reason = reason
    if final_status == VerdictStatus.VERIFIED_PASS and (
        verification is None or verification.status != VerdictStatus.VERIFIED_PASS
    ):
        final_status = VerdictStatus.UNVERIFIED
        final_reason = "Verification did not run or pass; downgrading verdict to UNVERIFIED."

    return FinalVerdict(
        session_id=session_id,
        status=final_status,
        reason=final_reason,
        verification=verification,
        diff_summary=diff_summary,
        changed_files=changed_files or [],
        steps_used=budget.steps_used if budget else 0,
        repairs_used=budget.repairs_used if budget else 0,
        total_tokens=budget.total_tokens if budget else 0,
        cost_usd=(budget.cost_usd if (budget and cost_known) else None),
        wall_time_seconds=budget.wall_time_seconds if budget else 0.0,
        provider_unavailable=provider_unavailable,
    )
