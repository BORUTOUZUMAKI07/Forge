"""Local-only Forge Web IDE Workbench (`forge web` / `forge desktop`)."""

from __future__ import annotations

__all__ = ["ForgeWebServer", "start_web_server"]

from forge.web.server import ForgeWebServer, start_web_server
