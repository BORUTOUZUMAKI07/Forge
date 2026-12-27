"""Optional Playwright visual browser verifier tool (localhost / public URLs)."""

from __future__ import annotations

import importlib.util
import ipaddress
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from forge.safety.redact import redact_text
from forge.tools.base import Tool, ToolContext
from forge.tools.web_fetch import validate_public_url
from forge.types import ToolResult


def is_playwright_available() -> bool:
    """Return True when the optional `playwright` Python package is installed."""
    return importlib.util.find_spec("playwright") is not None


def _is_loopback_host(hostname: str) -> bool:
    lowered = hostname.strip().lower().rstrip(".")
    if lowered == "localhost":
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _validate_target_url(raw_url: str) -> str:
    """Allow loopback (`127.0.0.1`/`localhost`/`::1`) or validated public http/https URLs.

    Blocks non-http schemes, embedded credentials, RFC1918 LAN targets, and cloud metadata IPs.
    """
    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Unsupported URL for browser_check: {raw_url!r} (expected http/https).")
    if parsed.username or parsed.password:
        raise ValueError("browser_check blocks URLs containing embedded credentials.")
    if _is_loopback_host(parsed.hostname):
        return url
    validate_public_url(url)
    return url


def _unique_screenshot_path(base_dir: Path) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    suffix = uuid.uuid4().hex[:6]
    return base_dir / f"browser_check_{stamp}_{suffix}.png"


def run_browser_check(
    url: str,
    *,
    screenshot_path: Path | None = None,
    timeout_ms: int = 15_000,
) -> dict[str, Any]:
    """Load `url` in headless Chromium via optional Playwright and report console/page errors."""
    safe_url = _validate_target_url(url)
    if not is_playwright_available():
        return {
            "ok": False,
            "error": (
                "Optional `playwright` package is not installed. "
                "Install with: uv pip install playwright && playwright install chromium"
            ),
        }
    from playwright.sync_api import sync_playwright

    console_errors: list[str] = []
    page_errors: list[str] = []
    status_code: int | None = None
    title = ""
    saved_screenshot = ""
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.on(
                    "console",
                    lambda msg: (
                        console_errors.append(redact_text(msg.text[:300]))
                        if msg.type == "error"
                        else None
                    ),
                )
                page.on("pageerror", lambda err: page_errors.append(redact_text(str(err)[:300])))
                resp = page.goto(safe_url, timeout=timeout_ms, wait_until="domcontentloaded")
                status_code = resp.status if resp is not None else None
                title = redact_text(page.title())
                if screenshot_path is not None:
                    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(screenshot_path), full_page=True)
                    saved_screenshot = str(screenshot_path)
            finally:
                browser.close()
    except Exception as exc:
        return {
            "ok": False,
            "url": safe_url,
            "status_code": status_code,
            "title": title,
            "console_errors": console_errors[:20],
            "page_errors": page_errors[:20],
            "screenshot_path": saved_screenshot,
            "error": redact_text(str(exc)[:300]),
        }
    ok = (status_code is None or status_code < 400) and not page_errors
    return {
        "ok": ok,
        "url": safe_url,
        "status_code": status_code,
        "title": title,
        "console_errors": console_errors[:20],
        "page_errors": page_errors[:20],
        "screenshot_path": saved_screenshot,
    }


class BrowserCheckTool(Tool):
    name = "browser_check"
    description = (
        "Open a localhost or public web URL in headless Chromium (optional Playwright) to check "
        "HTTP status, page title, console errors, uncaught errors, and capture a screenshot."
    )
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http:// or https:// URL to inspect."},
                "save_screenshot": {
                    "type": "boolean",
                    "default": False,
                    "description": "Save a unique timestamped screenshot under .forge/screenshots/.",
                },
            },
            "required": ["url"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raw_url = str(args.get("url", "")).strip()
        if not raw_url:
            return ToolResult(ok=False, error="url is required")
        save_shot = bool(args.get("save_screenshot", False))
        shot_path = (
            _unique_screenshot_path(ctx.jail.repo_root / ctx.config.forge_dir / "screenshots")
            if save_shot
            else None
        )
        try:
            res = run_browser_check(raw_url, screenshot_path=shot_path)
        except Exception as exc:
            return ToolResult(ok=False, error=redact_text(str(exc)))
        if not res.get("ok"):
            return ToolResult(
                ok=False, data=res, error=str(res.get("error") or "Browser check reported errors")
            )
        return ToolResult(ok=True, data=res)
