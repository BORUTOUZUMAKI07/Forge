"""Measured-only evaluation report builder and formatter."""

from __future__ import annotations

from pydantic import BaseModel, Field


class EvalTaskResult(BaseModel):
    task_id: str
    repo_fixture: str
    expected_verdict: str
    actual_verdict: str
    matched: bool
    wall_time_seconds: float
    repairs_used: int
    total_tokens: int
    cost_usd: float | None = None
    failure_reason: str = ""
    failure_category: str = "task"
    provider_retries: int = 0


class EvalReport(BaseModel):
    total: int
    passed: int
    failed: int
    pass_rate: float
    avg_wall_time_seconds: float
    avg_repairs: float
    avg_tokens: float
    avg_cost_usd: float | None = None
    provider_unavailable: int = 0
    mode: str = "live"
    results: list[EvalTaskResult] = Field(default_factory=list)


def build_eval_report(results: list[EvalTaskResult], *, mode: str = "live") -> EvalReport:
    """Aggregate strictly measured evaluation results (no fabricated numbers)."""
    total = len(results)
    if total == 0:
        return EvalReport(
            total=0,
            passed=0,
            failed=0,
            pass_rate=0.0,
            avg_wall_time_seconds=0.0,
            avg_repairs=0.0,
            avg_tokens=0.0,
            avg_cost_usd=None,
            provider_unavailable=0,
            mode=mode,
            results=[],
        )

    passed = sum(1 for r in results if r.matched)
    failed = total - passed
    provider_unavailable = sum(
        1 for r in results if not r.matched and r.failure_category == "provider_unavailable"
    )
    avg_wall = round(sum(r.wall_time_seconds for r in results) / total, 3)
    avg_repairs = round(sum(r.repairs_used for r in results) / total, 3)
    avg_tokens = round(sum(r.total_tokens for r in results) / total, 1)
    known_costs = [r.cost_usd for r in results if r.cost_usd is not None]
    avg_cost = round(sum(known_costs) / len(known_costs), 6) if known_costs else None

    return EvalReport(
        total=total,
        passed=passed,
        failed=failed,
        pass_rate=round(passed / total, 4),
        avg_wall_time_seconds=avg_wall,
        avg_repairs=avg_repairs,
        avg_tokens=avg_tokens,
        avg_cost_usd=avg_cost,
        provider_unavailable=provider_unavailable,
        mode=mode,
        results=results,
    )


def render_eval_markdown(report: EvalReport) -> str:
    """Format an EvalReport as concise markdown (labels unmeasured cost honestly)."""
    cost_str = f"${report.avg_cost_usd:.6f}" if report.avg_cost_usd is not None else "not measured"
    heading = (
        "# Forge Eval Report (offline_scripted — NOT a live LLM benchmark)"
        if report.mode == "offline_scripted"
        else "# Forge Eval Report (measured)"
    )
    lines = [
        heading,
        "",
        f"- Mode: {report.mode}",
        f"- Tasks total: {report.total}",
        f"- Matched expected verdict: {report.passed}",
        f"- Failed to match: {report.failed}",
        f"- Pass rate: {report.pass_rate * 100:.1f}%",
        f"- Avg wall time: {report.avg_wall_time_seconds:.3f}s",
        f"- Avg repairs: {report.avg_repairs:.2f}",
        f"- Avg tokens: {report.avg_tokens:.1f}",
        f"- Avg cost USD: {cost_str}",
        f"- Provider-unavailable failures: {report.provider_unavailable}",
        "",
        "| Task ID | Expected | Actual | Match | Time (s) | Repairs | Tokens | Provider retries | Notes |",
        "|---|---|---|---|---:|---:|---:|---:|---|",
    ]
    for r in report.results:
        match_str = "PASS" if r.matched else "FAIL"
        safe_id = r.task_id.replace("\r", "").replace("\n", " ").replace("|", "\\|")
        notes = (
            r.failure_reason.replace("\r", "").replace("\n", " ").replace("|", "\\|")[:80]
            if not r.matched
            else ""
        )
        lines.append(
            f"| {safe_id} | {r.expected_verdict} | {r.actual_verdict} | {match_str} "
            f"| {r.wall_time_seconds:.2f} | {r.repairs_used} | {r.total_tokens} "
            f"| {r.provider_retries} | {notes} |"
        )
    return "\n".join(lines)
