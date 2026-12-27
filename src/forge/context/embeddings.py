"""Local-first semantic embeddings store backed by SQLite (zero cloud vector DB).

Uses optional local Ollama `/api/embeddings` when `ollama_base_url` + `ollama_embed_model`
are configured; otherwise falls back cleanly to a pure-Python hashed token TF vector
index so semantic similarity ranking works offline with zero extra dependencies.

Stores float32 BLOB vectors with `(mtime_ns, size)` incremental refresh and an in-memory
decoded-vector cache so repeated searches do not re-read files or re-parse JSON.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import json
import math
import operator
import os
import re
import sqlite3
import struct
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,40}")
_HASH_DIM = 192
_DEFAULT_INDEX_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".md", ".yaml", ".yml", ".toml"}
)
_TERM_INDEX_LIMIT = 40
_QUERY_TERM_LIMIT = 24


def _extract_tokens(text: str) -> Counter[str]:
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(text):
        low = tok.lower()
        tokens.append(low)
        for part in tok.split("_"):
            for sub in _SUBTOKEN_RE.findall(part):
                sub_low = sub.lower()
                if len(sub_low) >= 2 and sub_low != low:
                    tokens.append(sub_low)
    return Counter(tokens)


def _term_id(token: str) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest[:8], "little") & 0x7FFFFFFFFFFFFFFF


def _pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_vector(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4 != 0:
        return []
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


_SUBTOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[0-9]+")


def _hash_embed(text: str, *, dim: int = _HASH_DIM) -> list[float]:
    """Deterministic pure-Python signed-hash TF embedding with snake/camel subtokenization."""
    counts = _extract_tokens(text)
    if not counts:
        return [0.0] * dim
    vec = [0.0] * dim
    for tok, freq in counts.items():
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * (1.0 + math.log(freq))
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0.0:
        vec = [x / norm for x in vec]
    return vec


def _normalize(vec: list[float]) -> tuple[float, ...]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0:
        return tuple(0.0 for _ in vec)
    inv = 1.0 / norm
    return tuple(x * inv for x in vec)


def _dot(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    return float(sum(map(operator.mul, a, b)))


def _ollama_embed(
    text: str,
    *,
    base_url: str,
    model: str,
    timeout_seconds: float = 10.0,
) -> list[float] | None:
    url = base_url.rstrip("/") + "/api/embeddings"
    try:
        with httpx.Client(timeout=timeout_seconds, trust_env=False) as client:
            resp = client.post(url, json={"model": model, "prompt": text[:8000]})
            if resp.status_code >= 400:
                return None
            data = resp.json()
            emb = data.get("embedding")
            if isinstance(emb, list) and emb and all(isinstance(v, int | float) for v in emb):
                return [float(v) for v in emb]
    except Exception:
        return None
    return None


def _batch_score_vectors(
    q_vec: tuple[float, ...],
    candidates: list[tuple[str, str, tuple[float, ...]]],
    *,
    matrix: Any | None = None,
) -> list[tuple[float, str, str]]:
    """Score candidate unit vectors using cached NumPy BLAS matrix when provided, else fast dot."""
    if not candidates:
        return []
    dim = len(q_vec)
    if matrix is not None:
        try:
            import numpy as np

            qv = np.asarray(q_vec, dtype=np.float32)
            scores = matrix @ qv
            return [
                (float(scores[i]), candidates[i][0], candidates[i][1])
                for i in range(len(candidates))
                if float(scores[i]) > 0.0
            ]
        except Exception:
            pass
    same_dim = [c for c in candidates if len(c[2]) == dim]
    if not same_dim:
        return []
    if len(same_dim) >= 1024:
        try:
            import numpy as np

            mat = np.asarray([c[2] for c in same_dim], dtype=np.float32)
            qv = np.asarray(q_vec, dtype=np.float32)
            scores = mat @ qv
            return [
                (float(scores[i]), same_dim[i][0], same_dim[i][1])
                for i in range(len(same_dim))
                if float(scores[i]) > 0.0
            ]
        except Exception:
            pass
    scored: list[tuple[float, str, str]] = []
    for path, backend, vec in same_dim:
        score = _dot(q_vec, vec)
        if score > 0.0:
            scored.append((score, path, backend))
    return scored


class LocalEmbeddingStore:
    """SQLite-backed local embedding index with binary BLOB storage and incremental refresh."""

    def __init__(
        self,
        db_path: Path,
        *,
        ollama_base_url: str = "",
        ollama_embed_model: str = "",
    ) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ollama_base_url = ollama_base_url.strip()
        self.ollama_embed_model = ollama_embed_model.strip()
        self._vec_cache: dict[str, tuple[str, str, tuple[float, ...]]] = {}
        self._np_matrix_cache: dict[
            tuple[str, int], tuple[list[tuple[str, str, tuple[float, ...]]], Any]
        ] = {}
        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA temp_store=MEMORY;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS embeddings (
                path TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                backend TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                vector_blob BLOB,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                size INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS embedding_terms (
                term_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                PRIMARY KEY (term_id, path)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_embedding_terms_path ON embedding_terms(path)"
        )
        # Smooth migration for older DBs created before BLOB/mtime columns existed.
        existing_cols = {
            str(r["name"]) for r in self._conn.execute("PRAGMA table_info(embeddings)").fetchall()
        }
        if "vector_blob" not in existing_cols:
            self._conn.execute("ALTER TABLE embeddings ADD COLUMN vector_blob BLOB")
        if "mtime_ns" not in existing_cols:
            self._conn.execute(
                "ALTER TABLE embeddings ADD COLUMN mtime_ns INTEGER NOT NULL DEFAULT 0"
            )
        if "size" not in existing_cols:
            self._conn.execute("ALTER TABLE embeddings ADD COLUMN size INTEGER NOT NULL DEFAULT 0")
        self._conn.commit()

    def close(self) -> None:
        self._vec_cache.clear()
        self._np_matrix_cache.clear()
        self._conn.close()

    def __enter__(self) -> LocalEmbeddingStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _embed(self, text: str) -> tuple[str, list[float]]:
        if self.ollama_base_url and self.ollama_embed_model:
            vec = _ollama_embed(
                text,
                base_url=self.ollama_base_url,
                model=self.ollama_embed_model,
            )
            if vec is not None:
                return f"ollama:{self.ollama_embed_model}", vec
        return "local-hash-tf", _hash_embed(text)

    def index_text(
        self,
        rel_path: str,
        text: str,
        *,
        mtime_ns: int = 0,
        size: int = 0,
        _commit: bool = True,
    ) -> str:
        """Index or refresh one repo-relative file's embedding vector."""
        chash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
        row = self._conn.execute(
            "SELECT content_hash, backend FROM embeddings WHERE path = ?", (rel_path,)
        ).fetchone()
        if row is not None and str(row["content_hash"]) == chash:
            return str(row["backend"])
        backend, vec = self._embed(text)
        unit_vec = _normalize(vec)
        blob = _pack_vector(list(unit_vec))
        params = (rel_path, chash, backend, "", blob, mtime_ns, size)
        sql = """
            INSERT INTO embeddings (path, content_hash, backend, vector_json, vector_blob, mtime_ns, size)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                content_hash = excluded.content_hash,
                backend = excluded.backend,
                vector_json = excluded.vector_json,
                vector_blob = excluded.vector_blob,
                mtime_ns = excluded.mtime_ns,
                size = excluded.size
        """
        if _commit:
            with self._conn:
                self._conn.execute(sql, params)
                self._refresh_terms(rel_path, backend, text)
        else:
            self._conn.execute(sql, params)
            self._refresh_terms(rel_path, backend, text)
        if len(self._vec_cache) >= 2048:
            self._vec_cache.pop(next(iter(self._vec_cache)), None)
        self._vec_cache[rel_path] = (chash, backend, unit_vec)
        self._np_matrix_cache.clear()
        return backend

    def _refresh_terms(self, rel_path: str, backend: str, text: str) -> None:
        self._conn.execute("DELETE FROM embedding_terms WHERE path = ?", (rel_path,))
        if backend != "local-hash-tf":
            return
        top_tokens = [tok for tok, _ in _extract_tokens(text).most_common(_TERM_INDEX_LIMIT)]
        if top_tokens:
            self._conn.executemany(
                "INSERT OR IGNORE INTO embedding_terms (term_id, path) VALUES (?, ?)",
                [(_term_id(tok), rel_path) for tok in top_tokens],
            )

    def index_repo_incremental(
        self,
        repo_root: Path,
        *,
        ignored_dirs: frozenset[str] | set[str],
        max_files: int = 600,
        max_bytes_per_file: int = 16_000,
        suffixes: frozenset[str] = _DEFAULT_INDEX_SUFFIXES,
    ) -> dict[str, int]:
        """Incrementally index repo files using pruned `os.walk` and `(mtime_ns, size)` skip checks."""
        known = {
            str(r["path"]): (int(r["mtime_ns"]), int(r["size"]))
            for r in self._conn.execute("SELECT path, mtime_ns, size FROM embeddings").fetchall()
        }
        seen: set[str] = set()
        indexed = 0
        skipped = 0
        truncated = False
        with self._conn:
            for dirpath, dirnames, filenames in os.walk(repo_root):
                dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
                for fname in sorted(filenames):
                    fp = Path(dirpath) / fname
                    if fp.suffix.lower() not in suffixes:
                        continue
                    if len(seen) >= max_files:
                        truncated = True
                        break
                    try:
                        rel = fp.relative_to(repo_root).as_posix()
                        st = fp.stat()
                    except OSError:
                        continue
                    seen.add(rel)
                    prev = known.get(rel)
                    if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                        skipped += 1
                        continue
                    with contextlib.suppress(OSError):
                        text = fp.read_text(encoding="utf-8", errors="replace")[:max_bytes_per_file]
                        self.index_text(
                            rel, text, mtime_ns=st.st_mtime_ns, size=st.st_size, _commit=False
                        )
                        indexed += 1
                if truncated:
                    break
            removed = [] if truncated else [p for p in known if p not in seen]
            if removed:
                self._conn.executemany(
                    "DELETE FROM embeddings WHERE path = ?", [(p,) for p in removed]
                )
                self._conn.executemany(
                    "DELETE FROM embedding_terms WHERE path = ?", [(p,) for p in removed]
                )
        for p in removed:
            self._vec_cache.pop(p, None)
        if removed:
            self._np_matrix_cache.clear()
        return {"indexed": indexed, "skipped": skipped, "removed": len(removed)}

    def search(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        """Return top-`limit` most similar indexed files using inverted pre-filter + unit dot product."""
        q_backend, q_raw = self._embed(query)
        q_vec = _normalize(q_raw)
        rows: list[sqlite3.Row]
        is_full_scan = False
        if q_backend == "local-hash-tf":
            q_terms = [
                _term_id(t) for t, _ in _extract_tokens(query).most_common(_QUERY_TERM_LIMIT)
            ]
            if q_terms:
                placeholders = ",".join("?" for _ in q_terms)
                rows = self._conn.execute(
                    f"""
                    SELECT e.path, e.content_hash, e.backend, e.vector_blob, e.vector_json
                    FROM embedding_terms t
                    JOIN embeddings e ON e.path = t.path
                    WHERE t.term_id IN ({placeholders}) AND e.backend = 'local-hash-tf'
                    GROUP BY e.path
                    ORDER BY COUNT(*) DESC
                    LIMIT 400
                    """,  # nosec B608
                    q_terms,
                ).fetchall()
                if not rows:
                    # Fallback to full scan for legacy DBs built before `embedding_terms`.
                    has_terms = self._conn.execute(
                        "SELECT 1 FROM embedding_terms LIMIT 1"
                    ).fetchone()
                    if has_terms is None:
                        is_full_scan = True
                        rows = self._conn.execute(
                            "SELECT path, content_hash, backend, vector_blob, vector_json FROM embeddings"
                        ).fetchall()
            else:
                return []
        else:
            is_full_scan = True
            rows = self._conn.execute(
                "SELECT path, content_hash, backend, vector_blob, vector_json FROM embeddings"
            ).fetchall()
        if is_full_scan:
            cache_key = (q_backend, len(q_vec))
            mat_entry = self._np_matrix_cache.get(cache_key)
            if mat_entry is not None:
                scored = _batch_score_vectors(q_vec, mat_entry[0], matrix=mat_entry[1])
                top = heapq.nsmallest(max(1, limit), scored, key=lambda item: (-item[0], item[1]))
                return [{"path": p, "score": round(s, 4), "backend": b} for s, p, b in top]
        candidates: list[tuple[str, str, tuple[float, ...]]] = []
        for row in rows:
            path = str(row["path"])
            chash = str(row["content_hash"])
            backend = str(row["backend"])
            if backend != q_backend:
                continue
            cached = self._vec_cache.get(path)
            if cached is not None and cached[0] == chash and cached[1] == backend:
                vec = cached[2]
            else:
                blob = row["vector_blob"]
                if blob:
                    vec = _normalize(_unpack_vector(bytes(blob)))
                else:
                    try:
                        vec = _normalize([float(x) for x in json.loads(str(row["vector_json"]))])
                    except Exception:
                        continue
                if len(self._vec_cache) >= 2048:
                    self._vec_cache.pop(next(iter(self._vec_cache)), None)
                self._vec_cache[path] = (chash, backend, vec)
            candidates.append((path, backend, vec))
        matrix: Any | None = None
        if is_full_scan and len(candidates) >= 64:
            same_dim = [c for c in candidates if len(c[2]) == len(q_vec)]
            if same_dim:
                with contextlib.suppress(Exception):
                    import numpy as np

                    matrix = np.asarray([c[2] for c in same_dim], dtype=np.float32)
                    candidates = same_dim
                    self._np_matrix_cache[(q_backend, len(q_vec))] = (candidates, matrix)
        scored = _batch_score_vectors(q_vec, candidates, matrix=matrix)
        top = heapq.nsmallest(max(1, limit), scored, key=lambda item: (-item[0], item[1]))
        return [{"path": p, "score": round(s, 4), "backend": b} for s, p, b in top]
