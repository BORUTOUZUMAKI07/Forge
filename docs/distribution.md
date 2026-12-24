# Forge Distribution & Release Guide

> **Current status:** Release artifacts can be built and verified locally via `scripts/build_release.py`. Public PyPI, Homebrew, and winget packages are **not yet published**.

## Building Reproducible Release Artifacts

```bash
python scripts/build_release.py
```

This builds both wheel (`.whl`) and source distribution (`.tar.gz`) into `dist/`, verifies that no `.env`, `.forge/`, SQLite DB, or private-key files leaked into the wheel, and writes `dist/SHA256SUMS.txt`.

## Installing Locally From a Wheel

```bash
# With uv (recommended)
uv tool install dist/forge_agent-0.1.0-py3-none-any.whl

# With optional full-screen Textual UI and tiktoken tokenizer
uv tool install "dist/forge_agent-0.1.0-py3-none-any.whl[tui,tokenizer]"

# With pipx
pipx install dist/forge_agent-0.1.0-py3-none-any.whl
```

Verify checksum before installing:

```bash
# Linux / macOS
sha256sum -c dist/SHA256SUMS.txt

# Windows PowerShell
Get-FileHash dist\forge_agent-0.1.0-py3-none-any.whl -Algorithm SHA256
```

## Release Checklist (Future Public Publish)

1. Confirm all 7 GitHub Actions CI jobs are green on `main`.
2. Bump `version` in `pyproject.toml` and update `CHANGELOG.md`.
3. Run `python scripts/check.py`, `python scripts/build_release.py`, and `python scripts/smoke_install.py --wheel`.
4. Tag release (`git tag vX.Y.Z`) and push tag to trigger `.github/workflows/release.yml`.
5. Publish to PyPI via Trusted Publishing (OIDC) — never commit API tokens.
6. Optionally submit Homebrew formula / winget manifest pointing to the tagged wheel/sdist SHA-256 checksums.
