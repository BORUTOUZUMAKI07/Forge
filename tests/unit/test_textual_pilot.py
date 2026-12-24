"""Headless interactive Textual Pilot E2E tests for ForgeTextualApp.

Skips cleanly in environments without the optional `[tui]` extra (`textual`).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, RichLog, Static

from forge.config import ForgeConfig
from forge.ui.app import build_textual_app


def test_textual_app_pilot_slash_commands_and_keybindings(tmp_path: Path) -> None:
    async def _run() -> None:
        app, ctrl = build_textual_app(config=ForgeConfig(), repo_root=tmp_path)
        async with app.run_test(size=(120, 40)) as pilot:  # type: ignore[attr-defined]
            # Core 3-pane widgets are mounted.
            assert app.query_one("#sessions", RichLog) is not None  # type: ignore[attr-defined]
            assert app.query_one("#transcript", RichLog) is not None  # type: ignore[attr-defined]
            assert app.query_one("#tools", RichLog) is not None  # type: ignore[attr-defined]
            assert app.query_one("#diff", RichLog) is not None  # type: ignore[attr-defined]
            composer = app.query_one("#composer", Input)  # type: ignore[attr-defined]
            status = app.query_one("#status", Static)  # type: ignore[attr-defined]

            # Submit /mode auto and verify live status bar updates.
            composer.value = "/mode auto"
            await pilot.press("enter")
            await pilot.pause()
            assert ctrl.mode.value == "auto"
            assert "Mode: auto" in str(status.render())

            # Submit core slash commands through the real composer widget.
            for cmd in ("/help", "/status", "/cancel", "/accept", "/diff"):
                composer.value = cmd
                await pilot.press("enter")
                await pilot.pause()

            # Ctrl+L keybinding clears transcript.
            ctrl.push_token("sample line")
            await pilot.press("ctrl+l")
            await pilot.pause()
            assert ctrl.transcript == []

            # Ctrl+R keybinding refreshes sessions list cleanly.
            await pilot.press("ctrl+r")
            await pilot.pause()

    asyncio.run(_run())
