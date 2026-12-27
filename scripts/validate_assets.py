"""Pure-Python validator for VS Code extension manifest, workflows, and static website assets."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def validate_vscode_extension(root: Path = ROOT) -> None:
    ext_dir = root / "extensions" / "vscode-forge"
    pkg_path = ext_dir / "package.json"
    if not pkg_path.is_file():
        raise AssertionError(f"Missing VS Code manifest: {pkg_path}")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    for field in ("name", "displayName", "version", "publisher", "main", "contributes"):
        if field not in pkg:
            raise AssertionError(f"Missing required field {field!r} in {pkg_path}")
    entry = ext_dir / str(pkg["main"]).lstrip("./")
    if not entry.is_file():
        raise AssertionError(f"VS Code extension entrypoint missing: {entry}")
    commands = pkg["contributes"].get("commands") or []
    if not commands:
        raise AssertionError("VS Code extension defines no contributes.commands")
    for cmd in commands:
        if not cmd.get("command") or not cmd.get("title"):
            raise AssertionError(f"Invalid command entry in package.json: {cmd!r}")
    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--check", str(entry)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"node --check failed for {entry}:\n{proc.stderr}")


def validate_website(root: Path = ROOT) -> None:
    site = root / "website"
    for name in ("index.html", "styles.css", "app.js"):
        fp = site / name
        if not fp.is_file() or fp.stat().st_size == 0:
            raise AssertionError(f"Missing or empty website asset: {fp}")
    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--check", str(site / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"node --check failed for website/app.js:\n{proc.stderr}")


def validate_workflows(root: Path = ROOT) -> None:
    wf_dir = root / ".github" / "workflows"
    for name in ("ci.yml", "pages.yml", "forge-pr-bot.yml"):
        fp = wf_dir / name
        if not fp.is_file() or fp.stat().st_size == 0:
            raise AssertionError(f"Missing or empty workflow: {fp}")
        text = fp.read_text(encoding="utf-8")
        if "jobs:" not in text or "name:" not in text:
            raise AssertionError(f"Workflow {fp} missing required name/jobs sections")
    pr_bot = (wf_dir / "forge-pr-bot.yml").read_text(encoding="utf-8")
    if "--base origin/main" not in pr_bot:
        raise AssertionError("forge-pr-bot.yml must pass --base origin/main to forge review")
    if "--body-file" not in pr_bot:
        raise AssertionError("forge-pr-bot.yml must use --body-file for clean Markdown comments")


def validate_web_ide_vendor(root: Path = ROOT) -> None:
    static_dir = root / "src" / "forge" / "web" / "static"
    vendor_dir = static_dir / "vendor"
    node = shutil.which("node")
    for fp in (
        static_dir / "app.js",
        static_dir / "diff_view.js",
        static_dir / "terminal_ui.js",
        static_dir / "ide_features.js",
        vendor_dir / "cm6.js",
        vendor_dir / "xterm.js",
    ):
        if not fp.is_file() or fp.stat().st_size == 0:
            raise AssertionError(f"Missing or empty Web IDE JS asset: {fp}")
        if node:
            proc = subprocess.run(
                [node, "--check", str(fp)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise AssertionError(f"node --check failed for {fp}:\n{proc.stderr}")
    xterm_css = vendor_dir / "xterm.css"
    if not xterm_css.is_file() or xterm_css.stat().st_size == 0:
        raise AssertionError(f"Missing or empty vendor CSS bundle: {xterm_css}")


def main() -> int:
    validate_vscode_extension()
    validate_website()
    validate_web_ide_vendor()
    validate_workflows()
    print("Asset validation PASS (VS Code extension, website, CM6/xterm vendor, GitHub workflows).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
