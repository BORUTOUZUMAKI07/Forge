"""Optional native desktop window launcher (`forge desktop`) using `pywebview` or browser fallback."""

from __future__ import annotations

import contextlib
import importlib.util
import threading
import webbrowser
from pathlib import Path
from typing import Any

from forge.web.server import ForgeWebServer


def is_pywebview_available() -> bool:
    return importlib.util.find_spec("webview") is not None


def launch_desktop_app(
    repo_root: Path,
    *,
    port: int = 0,
    open_browser_fallback: bool = True,
) -> str:
    """Launch `ForgeWebServer` inside a native window via optional `pywebview`, else default browser."""
    server = ForgeWebServer(repo_root=repo_root, port=port)
    url = server.launch_url
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if is_pywebview_available():
            import webview  # type: ignore[import-not-found]

            wv: Any = webview
            wv.create_window(
                title=f"Forge IDE — {repo_root.resolve().name}",
                url=url,
                width=1440,
                height=900,
                min_size=(960, 600),
            )
            wv.start()
            return "pywebview"
        if open_browser_fallback:
            webbrowser.open(url)
        with contextlib.suppress(KeyboardInterrupt):
            thread.join()
        return "browser"
    finally:
        server.shutdown()
