# Changelog

All notable changes to Forge are documented in this file. No unmeasured metrics or fabricated claims are recorded here.

## Unreleased

### Added
- Pure-Python cross-platform gate and smoke runners (`scripts/check.py`, `scripts/smoke_install.py --wheel`) replacing legacy PowerShell scripts (`scripts/check.ps1`, `scripts/smoke_install.ps1`).
- Persistent incremental pure-Python code index (`src/forge/context/index.py`) stored in `<forge_dir>/index.db` with stdlib AST symbols, imports, call-graph edges, identifier references, and SQLite FTS5/BM25 search (with `LIKE` fallback when FTS5 is absent).
- Read-only code-index tools (`find_definition`, `find_references`, `find_callers`, `semantic_search`) registered in `ToolRegistry`, allowed for parallel read-only batching in `ActionExecutor`, and surfaced by `ContextAssembler`.
- Pluggable tokenizer (`src/forge/gateway/tokenizer.py`) using optional `tiktoken` (`[tokenizer]` extra) with calibrated pure-Python fallback reporting `is_estimated=True`.
- Opt-in Anthropic ephemeral prompt caching (`ENABLE_PROMPT_CACHING=false` default) and streaming `tool_use` SSE JSON delta assembly (`stream_anthropic_with_tools`).
- Mid-stream retry/fallback partial-delta deduplication in `ModelGateway` (`on_reset` callback or duplicate suppression).
- `shell=False` execution via `shlex.split` for simple non-compound commands in `src/forge/tools/shell.py` (compound syntax and shell builtins retain `shell=True`).
- Opt-in untracked shell-file rollback cleanup (`ROLLBACK_CLEAN_UNTRACKED=false` default) tracking only files confirmed newly created during `run_command`.
- Cooperative `cancel_event` in `AgentRunner`, plus `/cancel`, `/accept`, `/reject`, and live token/budget status readout in the Textual TUI (`src/forge/ui/app.py`).
- Multi-file `tests/fixtures/real_service_pkg/` fixture and 10 new eval tasks (`tasks/11_`–`20_`, 20 tasks total).
- Deterministic CI eval mode (`forge eval --offline`, `src/forge/eval/offline.py`) strictly tagged `mode="offline_scripted"` and wired into `.github/workflows/ci.yml`.
- Architecture guide (`docs/architecture.md`).

### Hardened
- `ForgeStore` now validates `session_id` via `validate_session_id()` at entry of every session-scoped method.
- `PermissionEngine` and `ActionExecutor` now honor dynamic `FORGE_DIR` instead of hardcoding `.forge/*` and `.forge/todos.json`.
