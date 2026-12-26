"""Auto-generated Markdown walkthrough artifacts persisted under `.forge/walkthroughs/`."""

from __future__ import annotations

from pathlib import Path

from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_text
from forge.store.lock import atomic_write_text
from forge.types import FinalVerdict, VerificationResult


def render_walkthrough_markdown(
    *,
    task: str,
    plan: list[str],
    plan_summary: str,
    verdict: FinalVerdict,
    verification: VerificationResult | None,
    commands_run: list[str],
    notes: list[str] | None = None,
) -> str:
    """Render a clean, honest, redacted Markdown walkthrough for a completed Forge run."""
    cost_str = f"${verdict.cost_usd:.6f}" if verdict.cost_usd is not None else "not measured"
    lines: list[str] = [
        f"# Forge Walkthrough — `{verdict.session_id}`",
        "",
        f"- **Verdict:** `{verdict.status.value}`",
        f"- **Reason:** {redact_text(verdict.reason)}",
        f"- **Steps:** {verdict.steps_used} | **Repairs:** {verdict.repairs_used} | **Tokens:** {verdict.total_tokens}",
        f"- **Wall time:** {verdict.wall_time_seconds:.2f}s | **Cost:** {cost_str}",
        "",
        "## Task",
        "",
        redact_text(task.strip()) or "(empty task)",
        "",
    ]
    if plan or plan_summary:
        lines.extend(["## Plan", ""])
        if plan_summary:
            lines.extend([redact_text(plan_summary.strip()), ""])
        for idx, step in enumerate(plan, 1):
            lines.append(f"{idx}. {redact_text(step)}")
        lines.append("")

    lines.extend(["## Changes", ""])
    if verdict.changed_files:
        for rel in verdict.changed_files:
            lines.append(f"- `{rel}`")
    else:
        lines.append("- No files changed.")
    lines.append("")

    if verdict.diff_summary.strip():
        diff_excerpt = redact_text(verdict.diff_summary.strip())[:12000]
        lines.extend(["## Diff Summary", "", "```diff", diff_excerpt, "```", ""])

    lines.extend(["## Verification", ""])
    if verification is not None and verification.checks:
        lines.append(
            f"Overall status: `{verification.status.value}` — {redact_text(verification.reason)}"
        )
        lines.append("")
        for chk in verification.checks:
            badge = "PASS" if chk.passed else "FAIL"
            lines.append(
                f"- **[{badge}]** `{redact_text(chk.command)}` (exit `{chk.exit_code}`, `{chk.duration_ms}ms`)"
            )
            tail = redact_text(chk.output_tail.strip())
            if tail:
                lines.extend(
                    ["  ```text", *["  " + ln for ln in tail[-2000:].splitlines()], "  ```"]
                )
    elif verification is not None:
        lines.append(f"`{verification.status.value}` — {redact_text(verification.reason)}")
    else:
        lines.append("No verification checks executed (`UNVERIFIED`).")
    lines.append("")

    if commands_run:
        lines.extend(["## Commands Run", ""])
        seen: set[str] = set()
        for cmd in commands_run:
            safe_cmd = redact_text(cmd)
            if safe_cmd not in seen:
                seen.add(safe_cmd)
                lines.append(f"- `{safe_cmd}`")
        lines.append("")

    if notes:
        lines.extend(["## Steering & Notes", ""])
        for note in notes[-12:]:
            lines.append(f"- {redact_text(note)}")
        lines.append("")

    lines.extend(
        [
            "## Next Steps",
            "",
            f"- Inspect trace logs: `forge logs {verdict.session_id}`",
            f'- Follow up on this session: `forge followup {verdict.session_id} "<next instruction>"`',
            f"- Resume if interrupted: `forge resume {verdict.session_id}`",
            "",
        ]
    )
    return "\n".join(lines)


def write_walkthrough(
    forge_dir: Path,
    *,
    task: str,
    plan: list[str],
    plan_summary: str,
    verdict: FinalVerdict,
    verification: VerificationResult | None,
    commands_run: list[str],
    notes: list[str] | None = None,
) -> Path:
    """Persist `<forge_dir>/walkthroughs/<session_id>.md` atomically and return its path."""
    sid = validate_session_id(verdict.session_id)
    out_dir = forge_dir / "walkthroughs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{sid}.md"
    content = render_walkthrough_markdown(
        task=task,
        plan=plan,
        plan_summary=plan_summary,
        verdict=verdict,
        verification=verification,
        commands_run=commands_run,
        notes=notes,
    )
    atomic_write_text(out_path, content)
    return out_path


def load_walkthrough(forge_dir: Path, session_id: str) -> str | None:
    """Read `<forge_dir>/walkthroughs/<session_id>.md` if it exists."""
    sid = validate_session_id(session_id)
    path = forge_dir / "walkthroughs" / f"{sid}.md"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")
