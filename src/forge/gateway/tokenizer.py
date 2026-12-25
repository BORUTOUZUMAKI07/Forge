"""Pluggable token counter: optional tiktoken, calibrated pure-Python stdlib fallback."""

from __future__ import annotations

import importlib
import math
import re
from typing import Any

# Splits identifiers, numbers, punctuation runs, and whitespace blocks more accurately
# on source code than a flat `len(text) / 4` division.
_STDLIB_TOKEN_RE = re.compile(r"[A-Za-z]+|[0-9]+|[^\sA-Za-z0-9]|\n+")

_TIKTOKEN_CACHE: dict[str, Any] = {}
_TIKTOKEN_MISSING: bool = False


def _load_tiktoken_encoding(model: str) -> Any | None:
    global _TIKTOKEN_MISSING
    if _TIKTOKEN_MISSING:
        return None
    cache_key = model.strip().lower() or "cl100k_base"
    if cache_key in _TIKTOKEN_CACHE:
        return _TIKTOKEN_CACHE[cache_key]
    try:
        tiktoken = importlib.import_module("tiktoken")
    except ImportError:
        _TIKTOKEN_MISSING = True
        return None
    try:
        enc = tiktoken.encoding_for_model(model) if model.strip() else None
    except KeyError:
        enc = None
    if enc is None:
        try:
            enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TIKTOKEN_MISSING = True
            return None
    _TIKTOKEN_CACHE[cache_key] = enc
    return enc


def reset_tokenizer_cache() -> None:
    """Reset cached tokenizer state (intended for unit tests)."""
    global _TIKTOKEN_MISSING
    _TIKTOKEN_MISSING = False
    _TIKTOKEN_CACHE.clear()


def _estimate_tokens_stdlib(text: str) -> int:
    """Calibrated pure-Python token count heuristic for prose and source code."""
    if not text:
        return 0
    pieces = _STDLIB_TOKEN_RE.findall(text)
    if not pieces:
        return max(1, math.ceil(len(text) / 4))
    total = 0.0
    for tok in pieces:
        length = len(tok)
        if tok.startswith("\n"):
            total += max(1.0, length * 0.6)
        elif tok.isalpha():
            total += 1.0 if length <= 5 else math.ceil(length / 4.2)
        elif tok.isdigit():
            total += max(1.0, math.ceil(length / 3.0))
        else:
            total += 0.9 if length == 1 else math.ceil(length / 2.0)
    # Blend slightly with byte/char floor so degenerate inputs never undercount severely.
    char_floor = len(text) / 5.0
    return max(1, int(math.ceil(max(total, char_floor))))


def count_tokens(text: str, model: str = "") -> tuple[int, bool]:
    """Return `(token_count, is_estimated)` using tiktoken when installed, else stdlib fallback."""
    if not text:
        return 0, False
    enc = _load_tiktoken_encoding(model)
    if enc is not None:
        try:
            return len(enc.encode(text)), False
        except Exception:
            pass
    return _estimate_tokens_stdlib(text), True


def active_tokenizer_name(model: str = "") -> str:
    """Return the active tokenizer backend label for diagnostics."""
    return "tiktoken" if _load_tiktoken_encoding(model) is not None else "stdlib_estimate"
