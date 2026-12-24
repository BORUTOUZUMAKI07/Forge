"""Live Rich terminal dashboard displaying state, plan, timeline, tokens, and syntax diff."""

from __future__ import annotations

import time
from collections import deque
from pathlib import Path

from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from forge.agent.loop import AgentCallbacks
from forge.safety.redact import redact_text
from forge.tools.git_tools import get_git_diff_text
from forge.types import (
    AgentState,
    ModelResponse,
    RunMode,
    VerdictStatus,
    VerificationResult,
)

_STATE_COLORS: dict[AgentState, str] = {
    AgentState.INTAKE: "bright_blue",
    AgentState.CONTEXT: "cyan",
    AgentState.PLAN: "bright_cyan",
    AgentState.EDIT: "yellow",
    AgentState.VERIFY: "magenta",
    AgentState.REPAIR: "bright_magenta",
    AgentState.DONE: "bold green",
    AgentState.FAILED: "bold red",
    AgentState.BUDGET_HIT: "bold yellow",
    AgentState.CANCELLED: "yellow",
}


class LiveDashboard:
    """Real-time Rich Live dashboard for observing a Forge agent run."""

    def __init__(
        self,
        *,
        console: Console,
        repo_root: Path,
        task: str,
        mode: RunMode,
        max_tokens: int,
        max_timeline: int = 14,
    ) -> None:
        self.console = console
        self.repo_root = repo_root
        self.task = redact_text(task)
        self.mode = mode
        self.max_tokens = max(1, max_tokens)
        self._start = time.monotonic()
        self.state: AgentState = AgentState.INTAKE
        self.state_reason: str = "starting"
        self.plan_steps: list[str] = []
        self.plan_summary: str = ""
        self.tokens_used: int = 0
        self.timeline: deque[tuple[str, str, str]] = deque(maxlen=max_timeline)
        self.last_diff: str = ""
        self.stream_buffer: str = ""
        self._live: Live | None = None

    def callbacks(self) -> AgentCallbacks:
        """Return AgentCallbacks wired directly to update this live dashboard."""

        def on_state(state: AgentState, reason: str) -> None:
            self.state = state
            self.state_reason = redact_text(reason)
            self.timeline.append(
                (
                    "STATE",
                    f"[{_STATE_COLORS.get(state, 'white')}]{state.value}[/]",
                    self.state_reason[:80],
                )
            )
            if state in {AgentState.VERIFY, AgentState.DONE, AgentState.FAILED}:
                self._refresh_diff()
            self._update()

        def on_plan(steps: list[str], summary: str) -> None:
            self.plan_steps = [redact_text(s) for s in steps[:10]]
            self.plan_summary = redact_text(summary[:180])
            self.timeline.append(("PLAN", "[cyan]READY[/]", f"{len(self.plan_steps)} step(s)"))
            self._update()

        def on_tool(name: str, ok: bool, duration_ms: int, detail: str) -> None:
            badge = "[green]PASS[/]" if ok else "[red]FAIL[/]"
            extra = f" {redact_text(detail[:55])}" if detail else ""
            self.timeline.append(("TOOL", badge, f"{name} ({duration_ms}ms){extra}"))
            if name in {"apply_patch", "write_file", "git_restore"}:
                self._refresh_diff()
            self._update()

        def on_model(resp: ModelResponse) -> None:
            self.tokens_used += resp.total_tokens
            self.stream_buffer = ""
            est = " est" if resp.tokens_estimated else ""
            self.timeline.append(
                (
                    "MODEL",
                    "[bright_blue]OK[/]",
                    f"{resp.provider}/{resp.model} · {resp.total_tokens} tok{est} · {resp.latency_ms}ms",
                )
            )
            self._update()

        def on_token(delta: str) -> None:
            self.stream_buffer = (self.stream_buffer + redact_text(delta))[-1200:]
            self._update()

        def on_verify(res: VerificationResult) -> None:
            badge = (
                "[green]VERIFIED_PASS[/]"
                if res.status == VerdictStatus.VERIFIED_PASS
                else f"[red]{res.status.value}[/]"
            )
            self.timeline.append(("VERIFY", badge, redact_text(res.reason[:70])))
            self._refresh_diff()
            self._update()

        def on_info(msg: str) -> None:
            self.timeline.append(("INFO", "[dim]NOTE[/]", redact_text(msg[:80])))
            self._update()

        return AgentCallbacks(
            on_state=on_state,
            on_plan=on_plan,
            on_tool=on_tool,
            on_verify=on_verify,
            on_model=on_model,
            on_token=on_token,
            on_info=on_info,
        )

    def _refresh_diff(self) -> None:
        try:
            self.last_diff = redact_text(get_git_diff_text(self.repo_root))
        except Exception:
            self.last_diff = ""

    def _build_header(self) -> Panel:
        elapsed = time.monotonic() - self._start
        pct = min(100, int((self.tokens_used / self.max_tokens) * 100))
        bar_len = 16
        filled = int((pct / 100) * bar_len)
        bar = "█" * filled + "░" * (bar_len - filled)
        st_color = _STATE_COLORS.get(self.state, "white")
        title = Text()
        title.append("FORGE ", style="bold bright_cyan")
        title.append(f"[{self.repo_root.name}] ", style="dim")
        title.append(f"mode={self.mode.value} ", style="bold")
        title.append(f"state={self.state.value} ", style=st_color)
        title.append(
            f"· {elapsed:5.1f}s · tok {self.tokens_used:,}/{self.max_tokens:,} ", style="dim"
        )
        title.append(f"[{bar}] {pct}%", style="cyan" if pct < 80 else "yellow")
        task_line = Text(self.task[:140], style="white")
        return Panel(Group(title, task_line), border_style="cyan", padding=(0, 1))

    def _build_plan_panel(self) -> Panel:
        if not self.plan_steps:
            return Panel(
                Text("Waiting for plan...", style="dim italic"),
                title="Plan",
                border_style="blue",
            )
        lines: list[Text] = []
        if self.plan_summary:
            lines.append(Text(self.plan_summary, style="italic cyan"))
        for idx, step in enumerate(self.plan_steps, 1):
            lines.append(Text(f"{idx}. {step}", style="white"))
        return Panel(Group(*lines), title="Plan", border_style="blue", padding=(0, 1))

    def _build_timeline_panel(self) -> Panel:
        table = Table.grid(padding=(0, 1))
        table.add_column(style="dim", width=7)
        table.add_column(width=15)
        table.add_column()
        for kind, badge, msg in self.timeline:
            table.add_row(kind, badge, msg)
        return Panel(table, title="Timeline", border_style="bright_blue", padding=(0, 1))

    def _build_diff_panel(self) -> Panel:
        if not self.last_diff.strip():
            return Panel(
                Text("No file edits yet.", style="dim italic"),
                title="Live Diff",
                border_style="green",
            )
        preview = "\n".join(self.last_diff.splitlines()[:28])
        syntax = Syntax(preview, "diff", theme="monokai", line_numbers=False, word_wrap=True)
        return Panel(syntax, title="Live Diff", border_style="green", padding=(0, 1))

    def _build_stream_panel(self) -> Panel:
        content = self.stream_buffer.strip()[-500:]
        if not content:
            return Panel(
                Text("Waiting for model tokens...", style="dim italic"),
                title="Live Stream",
                border_style="bright_cyan",
            )
        return Panel(
            Text(content, style="white"),
            title="Live Stream",
            border_style="bright_cyan",
            padding=(0, 1),
        )

    def render(self) -> Layout:
        layout = Layout()
        layout.split_column(
            Layout(self._build_header(), name="header", size=4),
            Layout(name="body"),
        )
        layout["body"].split_row(
            Layout(name="left", ratio=3),
            Layout(name="right", ratio=2),
        )
        layout["left"].split_column(
            Layout(self._build_plan_panel(), name="plan", size=7),
            Layout(self._build_timeline_panel(), name="timeline"),
        )
        layout["right"].split_column(
            Layout(self._build_stream_panel(), name="stream", size=8),
            Layout(self._build_diff_panel(), name="diff"),
        )
        return layout

    def _update(self) -> None:
        if self._live is not None:
            self._live.update(self.render())

    def __enter__(self) -> LiveDashboard:
        self._live = Live(
            self.render(),
            console=self.console,
            refresh_per_second=6,
            transient=False,
        )
        self._live.__enter__()
        return self

    def __exit__(self, *args: object) -> None:
        if self._live is not None:
            self._live.__exit__(None, None, None)
            self._live = None
