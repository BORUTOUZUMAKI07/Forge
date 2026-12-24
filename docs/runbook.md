# Forge Operations Runbook

## Quick Diagnostics

```bash
uv run forge doctor --repo .
uv run forge doctor --repo . --no-connectivity
uv run forge doctor --repo . --json
```

Checks Python version, config validity, token-budget bounds, `.env` gitignore hygiene, `git` availability & repo health (including Windows `dubious ownership`), `rg` (optional), writable `.forge/`, and provider reachability.

## Inspecting Sessions

```bash
# List recent sessions (table or JSON)
uv run forge sessions --repo . --limit 20
uv run forge sessions --repo . --json

# Inspect a session's state, budgets, changed files, and last verdict
uv run forge status <SESSION_ID> --repo .
uv run forge status <SESSION_ID> --repo . --json

# Inspect redacted trace events
uv run forge logs <SESSION_ID> --repo . --tail 50
```

## Resuming Interrupted Runs

If a run stops with `CANCELLED` (Ctrl-C) or crashes:

```bash
uv run forge resume <SESSION_ID> --repo .
```

Forge resumes from the latest persisted checkpoint artifact in `.forge/state.db`.

## Concurrency & Locks

Each repo uses `.forge/lock` to prevent concurrent runs from corrupting the working tree or SQLite state. On startup (once holding the lock), Forge automatically reconciles any orphaned non-terminal sessions to `CANCELLED`.

## Cleanup & Retention

```bash
# Keep only the latest 20 terminal sessions (prunes DB rows and trace files)
uv run forge clean --repo . --keep-sessions 20

# Remove all local .forge state for a repo
uv run forge clean --repo .
```

Trace files automatically rotate at 10 MiB (`<session_id>.jsonl.1`). Response caching is **off by default** (`RESPONSE_CACHE_ENABLED=false`) and uses TTL + max entries + max MB LRU eviction when enabled.

## Incident Playbook

| Symptom | Likely Cause | Action |
|---|---|---|
| `Another Forge process holds lock .forge/lock` | Concurrent run active, or previous process hard-crashed | Confirm no `forge` process is running using the PID shown in the error, then delete `.forge/lock` and re-run or `forge resume <ID>`. |
| Session stuck in `EDIT`/`VERIFY`/`REPAIR` | Process terminated before `finalize_run()` | Run a new command (auto-reconciles under lock to `CANCELLED`), or inspect with `forge logs <ID>` and run `forge resume <ID>`. |
| Corrupt or stale cache response | Partial write or changed model behavior | Set `RESPONSE_CACHE_ENABLED=false` or delete `.forge/cache/` (never holds authoritative state). |
| `.forge/state.db` or traces growing large | Many completed sessions | Run `uv run forge clean --repo . --keep-sessions 20`. |
| `Verification command blocked by policy` | Explicit `--verify` or model-suggested command matched `BLOCKED` policy | Replace with a safe test/lint command (e.g., `pytest -q`, `ruff check .`, `mypy src`). |
| `git repo health: WARN (dubious ownership)` | Windows ownership mismatch on temp/cloned repo | Add the repo path to git `safe.directory` if trusted. |
| `.forge/index.db` stale or corrupt | Interrupted indexing or moved files | Delete `.forge/index.db` — Forge rebuilds it incrementally on the next run. |
| Textual TUI run needs cancellation | Long-running task or stuck approval prompt | Type `/cancel` to trigger cooperative cancellation and deny pending approvals; inspect diff with `/diff`, then `/accept` or `/reject`. |
