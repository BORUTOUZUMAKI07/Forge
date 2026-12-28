"""Standalone desktop binary launcher for PyInstaller builds.

- Double-clicking `forge-windows-x64.exe` with no arguments opens Forge IDE directly.
- Passing CLI arguments (e.g. `--help`, `run`, `doctor`, `web`) forwards to `forge.cli:app`.
"""

from __future__ import annotations

import sys


def main() -> None:
    if len(sys.argv) == 1:
        sys.argv.append("desktop")
    from forge.cli import app

    app()


if __name__ == "__main__":
    main()
