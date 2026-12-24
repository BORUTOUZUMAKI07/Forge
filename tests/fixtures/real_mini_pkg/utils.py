"""Mini package utilities for multi-file Forge evaluation benchmarks."""

from __future__ import annotations


def clamp(value: float, low: float, high: float) -> float:
    """Clamp value into the inclusive range [low, high]."""
    if low > high:
        raise ValueError("low must be <= high")
    if value < low:
        return low
    if value > high:
        return high
    return value


def parse_kv_pairs(raw: str) -> dict[str, str]:
    """Parse comma-separated `key=value` pairs into a dictionary."""
    result: dict[str, str] = {}
    for item in raw.split(","):
        cleaned = item.strip()
        if not cleaned or "=" not in cleaned:
            continue
        k, v = cleaned.split("=", 1)
        result[k.strip()] = v.strip()
    return result
