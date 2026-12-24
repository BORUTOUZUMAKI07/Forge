# Forge Architecture

Forge is a local-first, single-user, pure-Python terminal coding agent built around an explicit Python state machine and evidence-based verification.

## Core Modules

| Layer | Location | Responsibility |
|---|---|---|
| CLI & TUI | `src/forge/cli.py`, `src/forge/ui/{tui,dashboard,app}.py` | Typer CLI, zero-dependency Rich Live TUI, optional full-screen Textual app with `/cancel`, `/accept`, `/reject`, inline `/approve`, and live token/budget bar |
| Agent Runtime | `src/forge/agent/{loop,state_machine,executor,planner,repair,verdict,rollback,subagent}.py` | Explicit state machine, cooperative `cancel_event`, action execution, bounded repair loop, disk-backed raw-byte rollback (CRLF/BOM safe), opt-in untracked shell cleanup |
| Context Engine | `src/forge/context/{assembler,repo_map,symbols,index,ranking,search,compaction}.py` | Repo map, AST outlines, incremental SQLite AST/call-graph/FTS5 index (`<forge_dir>/index.db`), ranking, compaction |
| Model Gateway | `src/forge/gateway/{router,base,tokenizer,budget,cache,cooldown,native_tools,sse,pricing,...}.py` | Multi-provider routing (`groq`, `gemini`, `openrouter`, `openai`, `anthropic`, `ollama`), native tool calling, SSE streaming + delta dedup, optional Anthropic `cache_control`, pluggable tokenizer |
| Tool Runtime | `src/forge/tools/{registry,fs,search,patch,shell,git_tools,symbols,index_tools,extra,web_*}.py` | Typed workspace-jailed tools, atomic unified patching, `shell=False` for simple commands, read-only parallel batching |
| Safety | `src/forge/safety/{workspace,path_policy,permissions,policy,approvals,redact}.py` | Workspace jail, sensitive read/write denylists, dynamic `forge_dir` permissions, command SAFE/ASK/BLOCKED policy, secret redaction |
| Verification | `src/forge/verify/{runner,detectors}.py` | Policy-checked deterministic checks (`VERIFIED_PASS` / `FAILED` / `UNVERIFIED`) |
| Persistence | `src/forge/store/{db,models,traces,audit,lock}.py` | Single-connection SQLite state store with validated `session_id` on every method, JSONL traces, exclusive `.forge/lock` |
| Eval Harness | `src/forge/eval/{runner,report,offline}.py` | Isolated temporary git workspaces, retry-only on `provider_unavailable`, 20-task Python suite, `offline_scripted` CI replay |
| Scripts | `scripts/{check,smoke_install}.py` | Pure-Python cross-platform quality gate and isolated wheel install smoke test |

## State Machine & Truth Contract

```mermaid
stateDiagram-v2
    [*] --> INTAKE
    INTAKE --> CONTEXT
    CONTEXT --> PLAN
    PLAN --> EDIT
    PLAN --> DONE: plan_only
    EDIT --> VERIFY
    VERIFY --> DONE: VERIFIED_PASS
    VERIFY --> REPAIR
    REPAIR --> EDIT
    INTAKE --> FAILED
    CONTEXT --> FAILED
    PLAN --> FAILED
    EDIT --> FAILED
    VERIFY --> FAILED
    REPAIR --> FAILED
    INTAKE --> BUDGET_HIT
    CONTEXT --> BUDGET_HIT
    PLAN --> BUDGET_HIT
    EDIT --> BUDGET_HIT
    VERIFY --> BUDGET_HIT
    REPAIR --> BUDGET_HIT
    INTAKE --> CANCELLED
    CONTEXT --> CANCELLED
    PLAN --> CANCELLED
    EDIT --> CANCELLED
    VERIFY --> CANCELLED
    REPAIR --> CANCELLED
```

- **Verified truth only:** `VERIFIED_PASS` requires a deterministic check to actually execute and exit `0`. Missing checks or unavailable binaries yield `UNVERIFIED`.
- **Single terminalization path:** `AgentRunner` persists status, checkpoint, budget, verdict, and redacted audit events on every exit (success, failure, budget hit, cooperative cancel, interrupt, or unexpected exception).

## Architecture Decision Records (ADRs)

1. **Pure-Python runtime and tooling:** Keeps installation, testing, and auditing self-contained (`scripts/check.py`, `scripts/smoke_install.py`, stdlib AST/SQLite FTS5 index). No JS/TS/Go/Rust IDE forks or hosted databases.
2. **Explicit state machine over graph frameworks:** Deterministic transitions, trivial checkpoint/resume, and strict budget/cancel enforcement without external orchestration dependencies.
3. **Offline vs. live evaluation separation:** `forge eval --offline` replays deterministic scripted responses strictly tagged `mode="offline_scripted"` to test the harness in CI with zero secrets. It is never aggregated with or reported as live LLM pass rates.
4. **Honest OS sandbox boundaries:** Linux (`bwrap`) and macOS (`sandbox-exec`) are supported via `--sandbox os`; Docker is opt-in via `--sandbox docker`. Windows lacks an unprivileged kernel sandbox equivalent, so `--sandbox os` fails closed (exit `5`).
5. **Opt-in destructive rollback:** `ROLLBACK_ON_FAIL` restores snapshotted files byte-for-byte. Newly created untracked shell files are never deleted unless `ROLLBACK_CLEAN_UNTRACKED=true` is explicitly enabled.

## Measured CodeIndex Scale Benchmarks

Measured locally on Windows (CPython 3.13.12, SQLite FTS5 enabled, `scripts/bench_index.py`):

| Metric | 2,000 Python files | 10,000 Python files |
|---|---:|---:|
| Cold sync | `5.14 s` | `85.44 s` |
| Warm no-op sync | `579 ms` | `2.86 s` |
| Incremental 1-file edit sync | `595 ms` | `2.90 s` |
| `find_definition` | `2.15 ms` | `9.64 ms` |
| `find_callers` | `1.17 ms` | `4.17 ms` |
| `semantic_search` (FTS5 BM25) | `7.64 ms` | `24.65 ms` |
| SQLite DB size | `4.61 MB` | `22.91 MB` |

Non-Python files (`.js`, `.jsx`, `.ts`, `.tsx`, `.go`, `.rs`) receive lightweight regex declaration symbols plus FTS5 chunks; full AST call-graph edges are Python-only. See [distribution.md](distribution.md) for wheel/sdist build and checksum instructions.
