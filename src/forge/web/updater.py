"""Read-only GitHub Releases update checker (zero telemetry, zero credentials)."""

from __future__ import annotations

import re
import sys
from typing import Any

import httpx

from forge import __version__

DEFAULT_REPO_SLUG = "BORUTOUZUMAKI07/Forge"


def _parse_semver(version: str) -> tuple[int, ...]:
    cleaned = version.strip().lstrip("vV")
    nums = re.findall(r"\d+", cleaned)
    return tuple(int(n) for n in nums[:3]) if nums else (0,)


def _select_platform_asset(assets: Any) -> dict[str, str] | None:
    if not isinstance(assets, list):
        return None
    if sys.platform == "win32":
        tokens = ("windows", ".exe")
    elif sys.platform == "darwin":
        tokens = ("macos", ".dmg", "darwin")
    else:
        tokens = ("linux", "appimage")
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        url = str(item.get("browser_download_url") or "")
        low = name.lower()
        if low.endswith(".sha256") or not url.startswith("https://"):
            continue
        if any(tok in low for tok in tokens):
            return {"name": name, "url": url}
    return None


def check_for_updates(
    *,
    current_version: str = __version__,
    repo_slug: str = DEFAULT_REPO_SLUG,
    timeout_seconds: float = 5.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Query GitHub Releases (read-only) to see if a newer Forge version exists."""
    url = f"https://api.github.com/repos/{repo_slug}/releases/latest"
    should_close = client is None
    http = client or httpx.Client(timeout=timeout_seconds, trust_env=False)
    try:
        resp = http.get(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"forge/{current_version}",
            },
            timeout=timeout_seconds,
        )
        if resp.status_code == 404:
            return {
                "ok": True,
                "current_version": current_version,
                "latest_version": current_version,
                "update_available": False,
                "release_url": f"https://github.com/{repo_slug}/releases",
                "note": "No published GitHub Release yet.",
            }
        if resp.status_code >= 400:
            return {
                "ok": False,
                "current_version": current_version,
                "update_available": False,
                "error": f"GitHub API returned HTTP {resp.status_code}",
            }
        data = resp.json()
        tag = str(data.get("tag_name") or "").strip()
        latest = tag.lstrip("vV") or current_version
        update_available = _parse_semver(latest) > _parse_semver(current_version)
        asset = _select_platform_asset(data.get("assets"))
        out: dict[str, Any] = {
            "ok": True,
            "current_version": current_version,
            "latest_version": latest,
            "update_available": update_available,
            "release_url": str(data.get("html_url") or f"https://github.com/{repo_slug}/releases"),
            "upgrade_command": (
                f'uv tool install --force "forge-agent[tui] @ git+https://github.com/{repo_slug}.git@{tag}"'
                if tag
                else f'uv tool install --force "forge-agent[tui] @ git+https://github.com/{repo_slug}.git"'
            ),
        }
        if asset is not None:
            out["asset_name"] = asset["name"]
            out["asset_url"] = asset["url"]
        return out
    except Exception as exc:
        return {
            "ok": False,
            "current_version": current_version,
            "update_available": False,
            "error": str(exc),
        }
    finally:
        if should_close:
            http.close()
