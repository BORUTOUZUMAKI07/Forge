# Forge

Local-first, free-first, verifiable terminal coding agent built with an explicit Python state machine.

> **Product promise:** Make a verifiable code change in a repo. Only claim success when deterministic checks pass.

## What Forge Is / Is Not

**Forge is:**
- A single-user, local CLI coding agent and local loopback Web/Desktop IDE workbench (`forge web` / `forge desktop`) that runs inside a local git repository.
- Free-first and local-first: zero hosted databases, queues, vector stores, or telemetry SaaS.
- Orchestrated by an explicit, checkpointed Python state machine (no LangGraph).
- Patch-first, bounded by hard step/repair/wall-time/token/cost limits, and audited locally under `.forge/`.
- Honest about verification: `DONE` / `VERIFIED_PASS` means deterministic checks ran and passed. If checks did not run, the verdict is `UNVERIFIED`.

**Forge is not:**
- A hosted multi-user SaaS platform or cloud execution queue.
- A replacement for frontier backing models (output quality still depends on the LLM you configure).

## Architecture

```mermaid
flowchart TD
    CLI["Typer + Rich CLI"] --> Loop["AgentRunner (Explicit State Machine)"]
    Loop --> Ctx["Context Engine (Repo Map + Search + Ranking + Compaction)"]
    Loop --> GW["Model Gateway (Groq -> Gemini -> OpenRouter -> OpenAI -> Anthropic -> Ollama)"]
    GW --> Budget["Budget Guard (Steps / Repairs / Time / Tokens / Cost)"]
    Loop --> Tools["Typed Tool Runtime (FS / Search / Atomic Patch / Shell / Git)"]
    Tools --> Safety["Safety Layer (Workspace Jail + Command Policy + Redaction)"]
    Loop --> Verifier["Verifier (Auto-detect or --verify)"]
    Loop --> Store["Local Store (.forge/state.db + .forge/traces/*.jsonl)"]
```

State transitions:

```text
INTAKE -> CONTEXT -> PLAN -> EDIT -> VERIFY -> DONE (only on VERIFIED_PASS)
                        |              |
                        | (plan-only)  +-> REPAIR -> EDIT
                        +-> DONE       +-> FAILED / BUDGET_HIT
any non-terminal -> CANCELLED (Ctrl-C, resumable via checkpoint)
```

## Setup

Requires Python 3.12+ and `git`. Optional: `rg` (ripgrep, faster search; pure-Python fallback included) and `ollama` (local models).

```bash
# Core install with dev tooling
uv sync --extra dev

# Optional compiled / native extras (install any combination or `[all]`):
#   [ast]      offline tree-sitter ASTs (10 languages: JS/TS/Go/Rust/Java/C/C++/Ruby/PHP/C#)
#   [fast]     NumPy cached BLAS cosine scoring for local semantic search
#   [pty]      pywinpty ConPTY backend on Windows (Unix uses stdlib pty)
#   [desktop]  pywebview native desktop window for `forge desktop`
#   [browser]  Playwright headless Chromium `browser_check` visual tool
#   [tui]      full-screen Textual TUI (`forge tui --fullscreen`)
uv sync --extra dev --extra all

# Copy env template (keys only, never commit .env)
cp .env.example .env

# Edit .env locally and set at least one provider:
#   GROQ_API_KEY=...
#   GEMINI_API_KEY=...
#   OPENROUTER_API_KEY=...
#   or OLLAMA_MODEL=qwen2.5-coder:7b

# Check environment, tools, config, and provider connectivity
uv run forge doctor
```

## CLI Usage

```bash
# Inspect environment and configuration
forge doctor --repo .

# Plan only (no edits, no mutating commands)
forge plan "Fix the failing calculator test" --repo tests/fixtures/toy_repo_fail

# Run full agent loop with explicit verification command
forge run "Fix add() in calculator.py" --repo tests/fixtures/toy_repo_fail --verify "python -m pytest -q"

# Run with stricter limits or custom mode
forge run "Fix bug" --repo . --mode edit --max-steps 20 --max-repairs 2 --model llama-3.3-70b-versatile

# Resume an interrupted or checkpointed session
forge resume <SESSION_ID> --repo .

# Inspect session state, budget usage, changed files, and last verdict
forge status <SESSION_ID> --repo .

# Show redacted JSONL trace summary
forge logs <SESSION_ID> --repo . --tail 50

# Run golden evaluation tasks (retries provider-only 429/quota errors optionally)
forge eval --suite tasks/ --limit 10 --provider-error-retries 2

# Interactive Rich UI (zero extra deps) or full-screen Textual UI (requires textual)
forge tui --repo .
forge tui --repo . --fullscreen

# Local loopback Web IDE Workbench & native desktop window (127.0.0.1, token-authenticated)
forge web --repo .
forge desktop --repo .

# Run multiple tasks concurrently in isolated temporary git worktrees
forge parallel "Add unit tests for parser" "Tighten type hints in utils" --repo .

# View auto-generated Markdown Walkthrough report
forge walkthrough <SESSION_ID> --repo .

# Non-interactive CI/script execution with JSONL events
forge exec "Fix failing test" --repo . --mode auto --json

# Read-only code review over tracked git diff
forge review --repo .

# Redacted reproducibility bundle export & durable project memory
forge export <SESSION_ID> --repo . --output bundle.json
forge memory --repo . --add "Always run pytest -q"

# MCP server management (stdio & streamable HTTP, OAuth PKCE + refresh, resources/prompts)
forge mcp list --repo . --all
forge mcp add local python server.py --repo .
forge mcp add remote --url https://mcp.example.com/mcp --repo .
forge mcp enable remote --repo .
forge mcp disable remote --repo .
forge mcp health --repo .
forge mcp login remote --authorize-url ... --token-url ... --client-id ... --repo .
forge mcp refresh remote --token-url ... --client-id ... --repo .
forge mcp resources remote --repo .
forge mcp resource-read remote mem://note --repo .
forge mcp prompts remote --repo .
forge mcp prompt-get remote review --repo .

# Version / local upgrade instructions
forge version

# Remove local .forge artifacts for a repository
forge clean --repo .
```

### Sandbox Backends (`--sandbox host|worktree|docker|os`)

- `host` (default): sanitized subprocess env + command policy + workspace jail.
- `worktree`: isolated temporary git worktree (supports `--apply-worktree` on `VERIFIED_PASS`).
- `docker`: ephemeral network-isolated Docker container (requires Docker daemon).
- `os`: native `bwrap` (Linux / WSL2 Ubuntu) or `sandbox-exec` (macOS). Fails closed (exit `5`) on native Windows where those binaries are unavailable.
- `win-restricted`: pure-Python Win32 Low-Integrity (`S-1-16-4096`) Restricted Token sandbox (blocks writes/deletes to medium-integrity files on Windows without Docker or WSL2).

### Exit Codes

| Code | Meaning |
|---:|---|
| `0` | `VERIFIED_PASS` (or command completed successfully) |
| `2` | `FAILED` |
| `3` | `UNVERIFIED` or `CANCELLED` |
| `4` | `BUDGET_HIT` |
| `5` | Config or safety policy error |

## Safety Model

- **Workspace jail:** Every file read, write, patch, search, and shell `cwd` resolves inside the repo root; path traversal and symlink escapes are blocked.
- **Command policy:** Commands are classified as `SAFE`, `ASK`, or `BLOCKED`:
  - `SAFE`: read-only inspection and standard test/lint/typecheck commands (`pytest`, `ruff`, `mypy`, `git status/diff`, `rg`, `npm test`, `go test`, `cargo test`, etc.).
  - `ASK`: dependency installs, containers, mutating git commands, network commands, deletions, or unrecognized commands. Interactive confirmation defaults to deny in non-interactive runs.
  - `BLOCKED`: destructive deletes (`rm -rf /`), disk format/`dd`, shutdown/reboot, fork bombs, `curl|sh`, `git push`, env dumps, credential reads, privilege escalation.
- **Modes:**
  - `ask`: no file edits, no mutating shell commands.
  - `edit`: edits allowed; `ASK` commands require explicit confirmation.
  - `auto`: `SAFE` commands auto-approved; `ASK` commands blocked unless `--approve-ask` is passed; `BLOCKED` always blocked.
- **Secret redaction:** Registered `.env` values and common secret patterns (API keys, Bearer tokens, private keys, password assignments) are redacted before model prompts, logs, traces, and error output.
- **Optional web tools:** `web_search` and `web_fetch` are disabled by default (`WEB_SEARCH_ENABLED=false`, `WEB_FETCH_ENABLED=false`). `web_fetch` blocks localhost, private, link-local, reserved, and metadata IP ranges.

## Verification & Evaluation

- If `--verify` / `VERIFY_COMMAND` is provided, Forge runs it directly.
- Otherwise Forge auto-detects checks from project files (`pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml`).
- Verdicts:
  - `VERIFIED_PASS`: required checks ran and all passed.
  - `FAILED`: required checks ran and at least one failed.
  - `UNVERIFIED`: no runnable check was found, executables were missing, or checks did not execute.
- `forge eval --suite tasks/` executes YAML tasks in isolated temporary git repositories and reports measured metrics only. Use `--offline` for deterministic CI replay (`mode: offline_scripted`, NOT a live LLM benchmark). If a provider does not report cost, cost is labeled `not measured`.
- Latest measured live 20-task snapshot (`5f232f6`, `forge eval --suite tasks/ --json` under fresh daily quotas): **19/20 matched** (`pass_rate: 0.95`, `provider_unavailable: 0`, `provider_retries: 0`, avg wall time `22.195s`, avg repairs `0.0`, avg tokens `17688.0`, avg cost USD `0.0` where reported / `not measured` when omitted). On `ec5d3b1`, the single prior failure (`pkg_mypy_clean`) passed live (**1/1 `VERIFIED_PASS`**, `11.403s`, `14954` tokens, `0` retries); a fresh contiguous 20-task snapshot on fresh daily quota has not yet been re-measured (the same-day re-run hit daily free-tier `quota` caps cleanly and completed in `3m07s` with `2/20` matched, `18` `provider_unavailable`). The 20-task Python suite (`tasks/*.yaml`) spans `toy_repo_fail`, `toy_repo_pass`, `real_mini_pkg`, `no_tests_repo`, and `real_service_pkg` (16 `VERIFIED_PASS`, 2 `UNVERIFIED`, 2 `BUDGET_HIT`). Live results depend on external provider availability/quotas; CI runs mocked tests and `forge eval --suite tasks/ --offline`.

## Local Web IDE Workbench (`forge web`)

Token-authenticated, loopback-only (`127.0.0.1`) IDE served with zero runtime CDN calls (all vendor bundles ship inside the wheel):

- **Offline CodeMirror 6 editor:** multi-cursor editing, folding gutter, bracket matching, `Ctrl+F` search, inline LSP/AST lint markers, Dark/Light theme sync, and fallback textarea overlay.
- **Local IDE intelligence (`CodeIndex` + AST/tree-sitter):** `F12` / `Ctrl+Click` Go-to-Definition, `Shift+F12` Find All References strip, `F2` preview-first Rename Symbol (approval-gated, preserves BOM/CRLF, skips `.env`/protected paths), and opt-in **`AI Tab`** ghost-text completion (`Tab` accept / `Esc` dismiss).
- **Offline `xterm.js` VT100 PTY terminal:** `Policy | PTY` segmented toggle (`Policy` default), real ANSI colors, direct interactive typing, auto-fit resize, and `Ctrl+C`/`Stop` controls (`pywinpty` ConPTY on Windows, stdlib `pty` on Unix).
- **Diff, Git & Agent panels:** unified/split per-hunk Accept/Reject diffs (including untracked files), Source Control with approval-gated Push/PR, live streaming agent timeline, Plan approval gate, Walkthrough viewer, trace Logs viewer, Parallel Worktrees launcher, Settings → Providers (`PROVIDER_ORDER`, `DEFAULT_MODEL`, `FAST_MODEL`, live Ollama reachability), and responsive layouts verified at `1440×900`, `1024×768`, `768×1024`, and `390×844`.

## Performance & Scale Benchmarks

Measured locally with `scripts/bench_scale_10k.py` on a 10,000-file multi-language synthetic monorepo (Python + TypeScript + Go + JavaScript + Markdown):

| Metric | Measured Result |
| --- | --- |
| `list_repo_tree(max=2000)` | `464.89ms` |
| `CodeIndex` cold sync (10,000 files, tree-sitter + Python AST + FTS5) | `17.62s` (`14.8 MB` DB) |
| `CodeIndex` warm re-sync (10,000 skipped) | `4.71s` |
| `find_definition()` / `find_references()` / FTS5 `semantic_search()` | `5.63ms` / `5.06ms` / `7.34ms` |
| `LocalEmbeddingStore` cold index (8,000 files) / warm re-sync | `11.90s` (`25.99 MB` DB) / `3.21s` |
| `LocalEmbeddingStore.search()` (inverted top-400 pre-filter) | `68.91ms` |
| Cached NumPy BLAS cosine scoring (5,000 × 192 vectors) | `3.81ms` vs `60.25ms` pure Python (**15.8× faster**) |

## Local Storage

All runtime state stays in `.forge/` inside the target repo:
- `.forge/state.db` — SQLite tables for `sessions`, `steps`, `tool_calls`, `model_calls`, `budgets`, `artifacts`, `verdicts`.
- `.forge/index.db` — incremental pure-Python AST symbol, call-graph, reference, and SQLite FTS5/BM25 code index.
- `.forge/traces/<session_id>.jsonl` — redacted structured audit trace events.
- `.forge/forge.log` — redacted JSONL log file.

See [docs/architecture.md](docs/architecture.md), [docs/security.md](docs/security.md), [docs/runbook.md](docs/runbook.md), [docs/integrations.md](docs/integrations.md), and [CHANGELOG.md](CHANGELOG.md).

## Limitations & Inherent Boundaries

- **Backing model limits:** Final multi-file refactor quality and latency depend directly on the configured LLM (free-tier models vary and enforce RPM/TPM/daily quotas).
- **Windows OS sandbox:** Windows has no unprivileged kernel equivalent to Linux `bwrap` or macOS `sandbox-exec`. `--sandbox os` fails closed (exit `5`) on native Windows; use `--sandbox docker`, `--sandbox worktree`, or WSL2 Ubuntu `bwrap` for untrusted repos.
- **Compound shell commands:** Redirections, pipes, subshells, and shell builtins still run through policy-gated `shell=True`.
- **Non-Python AST depth:** With the optional `[ast]` extra, Forge uses offline compiled **tree-sitter** CST/AST grammars across 10 languages (JS/JSX, TS/TSX, Go, Rust, Java, C, C++, Ruby, PHP, C#), falling back automatically to lexical indexing when omitted. External LSP servers fill in full type-checked semantics when installed on `PATH`.
- **Patch format:** Patch application requires valid standard unified diff hunks matching current file context.
- **Product category (by design):** Single-user, local-first CLI/TUI + loopback Web/Desktop IDE workbench — no multi-user auth, no mobile app, and no hosted cloud sandbox/queue.

## Troubleshooting

Run `forge doctor` first. Common issues:
- **No provider configured:** copy `.env.example` to `.env` and set at least one provider key or `OLLAMA_MODEL`.
- **`rg` not found:** warning only; Forge falls back to pure-Python search.
- **`UNVERIFIED` verdict:** pass `--verify "<command>"` explicitly when auto-detection cannot find a runnable test suite.
- **Command blocked:** check whether the command is `ASK` (needs interactive approval or `--approve-ask`) or `BLOCKED` by policy.
- **Config error (exit 5):** validate env var types and bounds against `.env.example`.

## Development

```bash
# Single all-green gate command
make check
# Or on Windows PowerShell:
python scripts/check.py
# CLI smoke test (add --wheel to build & install into an isolated temp venv):
python scripts/smoke_install.py
python scripts/smoke_install.py --wheel
```

## License

MIT
