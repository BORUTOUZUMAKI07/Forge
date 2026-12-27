"""SQLite storage engine for sessions, checkpoints, tool/model calls, budgets, artifacts, and verdicts."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from forge.safety.path_policy import validate_session_id
from forge.safety.redact import redact_obj, redact_text
from forge.store.models import (
    ArtifactRecord,
    BudgetRecord,
    ModelCallRecord,
    SessionRecord,
    StepRecord,
    ToolCallRecord,
    VerdictRecord,
)
from forge.types import utc_now_iso

SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    task TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT NOT NULL,
    fast_model TEXT NOT NULL,
    verify_command TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    state TEXT NOT NULL,
    input_json TEXT NOT NULL,
    output_json TEXT NOT NULL,
    error_text TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE INDEX IF NOT EXISTS idx_steps_session_idx ON steps (session_id, idx);

CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    ok INTEGER NOT NULL,
    exit_code INTEGER,
    duration_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE INDEX IF NOT EXISTS idx_tool_calls_session ON tool_calls (session_id);

CREATE TABLE IF NOT EXISTS model_calls (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    cost_usd REAL,
    latency_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE INDEX IF NOT EXISTS idx_model_calls_session ON model_calls (session_id);

CREATE TABLE IF NOT EXISTS budgets (
    session_id TEXT PRIMARY KEY,
    steps_used INTEGER NOT NULL,
    repairs_used INTEGER NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    wall_time_seconds REAL NOT NULL,
    cost_usd REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE INDEX IF NOT EXISTS idx_artifacts_session_kind ON artifacts (session_id, kind);

CREATE TABLE IF NOT EXISTS verdicts (
    session_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    verification_json TEXT NOT NULL,
    diff_summary TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions (id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions (status);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions (updated_at);
"""


def new_id(prefix: str = "") -> str:
    short = uuid.uuid4().hex[:12]
    return f"{prefix}_{short}" if prefix else short


def _safe_json(obj: Any) -> str:
    return json.dumps(redact_obj(obj), ensure_ascii=False, default=str)


class ForgeStore:
    """Single-connection local SQLite store living inside `<repo>/.forge/state.db`.

    Cross-process concurrency is coordinated by `.forge/lock` (FileLock); this class
    is not intended for unsynchronized sharing across multiple threads.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout=30000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(SCHEMA_SQL)
            ver_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if ver_row is not None:
                try:
                    existing_ver = int(str(ver_row["value"]))
                except ValueError:
                    existing_ver = SCHEMA_VERSION
                if existing_ver > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema version {existing_ver} is newer than supported version "
                        f"{SCHEMA_VERSION}. Upgrade Forge before opening {db_path}."
                    )
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()
        except Exception:
            self._conn.close()
            raise

    def mark_orphan_sessions_interrupted(self, *, exclude_session_id: str | None = None) -> int:
        """Mark stale non-terminal sessions left behind by a hard crash as CANCELLED.

        Caller MUST hold the exclusive repo `.forge/lock`.
        """
        non_terminal = ("INTAKE", "CONTEXT", "PLAN", "EDIT", "VERIFY", "REPAIR")
        placeholders = ",".join("?" for _ in non_terminal)
        now = utc_now_iso()
        with self._conn:
            if exclude_session_id:
                exclude_session_id = validate_session_id(exclude_session_id)
                cur = self._conn.execute(
                    f"UPDATE sessions SET status = 'CANCELLED', updated_at = ? "  # nosec B608
                    f"WHERE status IN ({placeholders}) AND id != ?",
                    (now, *non_terminal, exclude_session_id),
                )
            else:
                cur = self._conn.execute(
                    f"UPDATE sessions SET status = 'CANCELLED', updated_at = ? "  # nosec B608
                    f"WHERE status IN ({placeholders})",
                    (now, *non_terminal),
                )
        return cur.rowcount

    def prune_old_sessions(
        self, *, keep_latest: int = 50, trace_dir: Path | None = None
    ) -> list[str]:
        """Delete oldest terminal sessions beyond keep_latest; returns removed session IDs.

        When `trace_dir` is provided, matching `<session_id>.jsonl` and `.jsonl.1` files
        are also removed so traces do not leak on disk.
        """
        if keep_latest < 0:
            return []
        with self._conn:
            rows = self._conn.execute(
                """
                SELECT id FROM sessions
                WHERE status IN ('DONE', 'FAILED', 'BUDGET_HIT', 'CANCELLED')
                ORDER BY updated_at DESC, rowid DESC
                """,
            ).fetchall()
            to_remove = [str(r["id"]) for r in rows[keep_latest:]]
            if not to_remove:
                return []
            # Chunk deletes to stay well below SQLite's SQLITE_MAX_VARIABLE_NUMBER.
            for start in range(0, len(to_remove), 500):
                chunk = to_remove[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                for table in (
                    "steps",
                    "tool_calls",
                    "model_calls",
                    "budgets",
                    "artifacts",
                    "verdicts",
                ):
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE session_id IN ({placeholders})",  # nosec B608
                        chunk,
                    )
                self._conn.execute(
                    f"DELETE FROM sessions WHERE id IN ({placeholders})",  # nosec B608
                    chunk,
                )
        if trace_dir is not None and trace_dir.is_dir():
            for sid in to_remove:
                for suffix in (".jsonl", ".jsonl.1"):
                    (trace_dir / f"{sid}{suffix}").unlink(missing_ok=True)
        return to_remove

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ForgeStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- Sessions --

    def create_session(
        self,
        *,
        repo_root: str,
        task: str,
        mode: str,
        model: str = "",
        fast_model: str = "",
        verify_command: str = "",
        session_id: str | None = None,
        status: str = "INTAKE",
    ) -> SessionRecord:
        sid = validate_session_id(session_id) if session_id else new_id("sess")
        now = utc_now_iso()
        redacted_task = redact_text(task)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sessions (id, repo_root, task, mode, status, model, fast_model, verify_command, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    repo_root,
                    redacted_task,
                    mode,
                    status,
                    model,
                    fast_model,
                    verify_command,
                    now,
                    now,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO budgets (session_id, steps_used, repairs_used, prompt_tokens, completion_tokens, total_tokens, wall_time_seconds, cost_usd)
                VALUES (?, 0, 0, 0, 0, 0, 0.0, 0.0)
                """,
                (sid,),
            )
        return SessionRecord(
            id=sid,
            repo_root=repo_root,
            task=redacted_task,
            mode=mode,
            status=status,
            model=model,
            fast_model=fast_model,
            verify_command=verify_command,
            created_at=now,
            updated_at=now,
        )

    def get_session(self, session_id: str) -> SessionRecord | None:
        sid = validate_session_id(session_id)
        row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is None:
            return None
        return SessionRecord(**dict(row))

    def list_sessions(self, *, limit: int = 20) -> list[SessionRecord]:
        rows = self._conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()
        return [SessionRecord(**dict(r)) for r in rows]

    def update_session_status(self, session_id: str, status: str) -> None:
        sid = validate_session_id(session_id)
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, sid),
            )

    # -- Steps / Checkpoints --

    def record_step(
        self,
        *,
        session_id: str,
        idx: int,
        state: str,
        input_data: Any = None,
        output_data: Any = None,
        error_text: str = "",
        started_at: str | None = None,
        ended_at: str | None = None,
    ) -> StepRecord:
        sid = validate_session_id(session_id)
        step_id = new_id("step")
        now = utc_now_iso()
        start = started_at or now
        end = ended_at or now
        in_json = _safe_json(input_data if input_data is not None else {})
        out_json = _safe_json(output_data if output_data is not None else {})
        err = redact_text(error_text)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO steps (id, session_id, idx, state, input_json, output_json, error_text, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (step_id, sid, idx, state, in_json, out_json, err, start, end),
            )
            self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                (state, end, sid),
            )
        return StepRecord(
            id=step_id,
            session_id=sid,
            idx=idx,
            state=state,
            input_json=in_json,
            output_json=out_json,
            error_text=err,
            started_at=start,
            ended_at=end,
        )

    def get_steps(self, session_id: str) -> list[StepRecord]:
        sid = validate_session_id(session_id)
        rows = self._conn.execute(
            "SELECT * FROM steps WHERE session_id = ? ORDER BY idx ASC, started_at ASC, rowid ASC",
            (sid,),
        ).fetchall()
        return [StepRecord(**dict(r)) for r in rows]

    def get_latest_step(self, session_id: str) -> StepRecord | None:
        sid = validate_session_id(session_id)
        row = self._conn.execute(
            "SELECT * FROM steps WHERE session_id = ? ORDER BY idx DESC, started_at DESC, rowid DESC LIMIT 1",
            (sid,),
        ).fetchone()
        return StepRecord(**dict(row)) if row else None

    # -- Tool Calls --

    def record_tool_call(
        self,
        *,
        session_id: str,
        step_id: str,
        tool_name: str,
        args: Any,
        result: Any,
        ok: bool,
        exit_code: int | None = None,
        duration_ms: int = 0,
    ) -> ToolCallRecord:
        sid = validate_session_id(session_id)
        call_id = new_id("tool")
        now = utc_now_iso()
        args_json = _safe_json(args)
        result_json = _safe_json(result)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO tool_calls (id, session_id, step_id, tool_name, args_json, result_json, ok, exit_code, duration_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    sid,
                    step_id,
                    tool_name,
                    args_json,
                    result_json,
                    1 if ok else 0,
                    exit_code,
                    duration_ms,
                    now,
                ),
            )
        return ToolCallRecord(
            id=call_id,
            session_id=sid,
            step_id=step_id,
            tool_name=tool_name,
            args_json=args_json,
            result_json=result_json,
            ok=ok,
            exit_code=exit_code,
            duration_ms=duration_ms,
            created_at=now,
        )

    def get_tool_calls(self, session_id: str) -> list[ToolCallRecord]:
        sid = validate_session_id(session_id)
        rows = self._conn.execute(
            "SELECT * FROM tool_calls WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (sid,),
        ).fetchall()
        return [ToolCallRecord(**{**dict(r), "ok": bool(r["ok"])}) for r in rows]

    # -- Model Calls --

    def record_model_call(
        self,
        *,
        session_id: str,
        step_id: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cost_usd: float | None,
        latency_ms: int,
    ) -> ModelCallRecord:
        sid = validate_session_id(session_id)
        call_id = new_id("llm")
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO model_calls (id, session_id, step_id, provider, model, prompt_tokens, completion_tokens, total_tokens, cost_usd, latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    sid,
                    step_id,
                    provider,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    cost_usd,
                    latency_ms,
                    now,
                ),
            )
        return ModelCallRecord(
            id=call_id,
            session_id=sid,
            step_id=step_id,
            provider=provider,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            created_at=now,
        )

    def get_model_calls(self, session_id: str) -> list[ModelCallRecord]:
        sid = validate_session_id(session_id)
        rows = self._conn.execute(
            "SELECT * FROM model_calls WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (sid,),
        ).fetchall()
        return [ModelCallRecord(**dict(r)) for r in rows]

    # -- Budgets --

    def get_budget(self, session_id: str) -> BudgetRecord | None:
        sid = validate_session_id(session_id)
        row = self._conn.execute("SELECT * FROM budgets WHERE session_id = ?", (sid,)).fetchone()
        return BudgetRecord(**dict(row)) if row else None

    def upsert_budget(self, budget: BudgetRecord) -> None:
        sid = validate_session_id(budget.session_id)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO budgets (session_id, steps_used, repairs_used, prompt_tokens, completion_tokens, total_tokens, wall_time_seconds, cost_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    steps_used=excluded.steps_used,
                    repairs_used=excluded.repairs_used,
                    prompt_tokens=excluded.prompt_tokens,
                    completion_tokens=excluded.completion_tokens,
                    total_tokens=excluded.total_tokens,
                    wall_time_seconds=excluded.wall_time_seconds,
                    cost_usd=excluded.cost_usd
                """,
                (
                    sid,
                    budget.steps_used,
                    budget.repairs_used,
                    budget.prompt_tokens,
                    budget.completion_tokens,
                    budget.total_tokens,
                    budget.wall_time_seconds,
                    budget.cost_usd,
                ),
            )

    # -- Artifacts / Checkpoints --

    def save_artifact(
        self,
        *,
        session_id: str,
        kind: str,
        content: Any,
        path: str = "",
    ) -> ArtifactRecord:
        sid = validate_session_id(session_id)
        art_id = new_id("art")
        now = utc_now_iso()
        content_json = _safe_json(content)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO artifacts (id, session_id, kind, path, content_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (art_id, sid, kind, path, content_json, now),
            )
        return ArtifactRecord(
            id=art_id,
            session_id=sid,
            kind=kind,
            path=path,
            content_json=content_json,
            created_at=now,
        )

    def get_latest_artifact(self, session_id: str, kind: str) -> ArtifactRecord | None:
        sid = validate_session_id(session_id)
        row = self._conn.execute(
            "SELECT * FROM artifacts WHERE session_id = ? AND kind = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (sid, kind),
        ).fetchone()
        return ArtifactRecord(**dict(row)) if row else None

    def get_artifacts(self, session_id: str, *, kind: str | None = None) -> list[ArtifactRecord]:
        sid = validate_session_id(session_id)
        if kind:
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE session_id = ? AND kind = ? ORDER BY created_at ASC, rowid ASC",
                (sid, kind),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
                (sid,),
            ).fetchall()
        return [ArtifactRecord(**dict(r)) for r in rows]

    # -- Verdicts --

    def save_verdict(
        self,
        *,
        session_id: str,
        status: str,
        reason: str,
        verification_data: Any = None,
        diff_summary: str = "",
    ) -> VerdictRecord:
        sid = validate_session_id(session_id)
        now = utc_now_iso()
        redacted_reason = redact_text(reason)
        ver_json = _safe_json(verification_data if verification_data is not None else {})
        redacted_diff = redact_text(diff_summary)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO verdicts (session_id, status, reason, verification_json, diff_summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    status=excluded.status,
                    reason=excluded.reason,
                    verification_json=excluded.verification_json,
                    diff_summary=excluded.diff_summary,
                    created_at=excluded.created_at
                """,
                (sid, status, redacted_reason, ver_json, redacted_diff, now),
            )
        return VerdictRecord(
            session_id=sid,
            status=status,
            reason=redacted_reason,
            verification_json=ver_json,
            diff_summary=redacted_diff,
            created_at=now,
        )

    def get_verdict(self, session_id: str) -> VerdictRecord | None:
        sid = validate_session_id(session_id)
        row = self._conn.execute("SELECT * FROM verdicts WHERE session_id = ?", (sid,)).fetchone()
        return VerdictRecord(**dict(row)) if row else None
