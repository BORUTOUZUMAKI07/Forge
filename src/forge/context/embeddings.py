"""Local-first semantic embeddings store backed by SQLite (zero cloud vector DB).

Uses optional local Ollama `/api/embeddings` when `ollama_base_url` + `embed_model`
are configured; otherwise falls back cleanly to a pure-Python hashed token TF vector
index so semantic similarity ranking works offline with zero extra dependencies.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,40}")
_HASH_DIM = 192


def _hash_embed(text: str, *, dim: int = _HASH_DIM) -> list[float]:
    """Deterministic pure-Python signed-hash TF embedding normalized to unit L2 length."""
    counts = Counter(tok.lower() for tok in _TOKEN_RE.findall(text))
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


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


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


class LocalEmbeddingStore:
    """SQLite-backed local embedding index for code chunks."""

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
        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS embeddings (
                path TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                backend TEXT NOT NULL,
                vector_json TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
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

    def index_text(self, rel_path: str, text: str) -> str:
        """Index or refresh one repo-relative file's embedding vector."""
        chash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
        row = self._conn.execute(
            "SELECT content_hash, backend FROM embeddings WHERE path = ?", (rel_path,)
        ).fetchone()
        if row is not None and str(row["content_hash"]) == chash:
            return str(row["backend"])
        backend, vec = self._embed(text)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO embeddings (path, content_hash, backend, vector_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    backend = excluded.backend,
                    vector_json = excluded.vector_json
                """,
                (rel_path, chash, backend, json.dumps(vec)),
            )
        return backend

    def search(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        """Return top-`limit` most similar indexed files ordered by cosine score."""
        q_backend, q_vec = self._embed(query)
        rows = self._conn.execute("SELECT path, backend, vector_json FROM embeddings").fetchall()
        scored: list[tuple[float, str, str]] = []
        for row in rows:
            backend = str(row["backend"])
            if backend != q_backend:
                continue
            try:
                vec = [float(x) for x in json.loads(str(row["vector_json"]))]
            except Exception:
                continue
            score = _cosine(q_vec, vec)
            if score > 0.0:
                scored.append((score, str(row["path"]), backend))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            {"path": p, "score": round(s, 4), "backend": b} for s, p, b in scored[: max(1, limit)]
        ]
