"""Opt-in, versioned local model pricing table (USD per 1M tokens).

Only returns a numeric estimate when a model is explicitly listed below; returns
None for all unknown models so cost is never fabricated.
"""

from __future__ import annotations

PRICING_TABLE_VERSION = "2026-01"

# Map of normalized model ID -> (input_usd_per_1m, output_usd_per_1m).
# Keep strictly conservative and explicitly documented; update with PRICING_TABLE_VERSION.
_MODEL_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.0-flash": (0.10, 0.40),
}


def estimate_cost_usd(
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
) -> float | None:
    """Return estimated USD cost if model is in the versioned table, else None."""
    key = model.strip().lower()
    rates = _MODEL_RATES_PER_1M.get(key)
    if rates is None:
        return None
    in_rate, out_rate = rates
    return round(
        (max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1_000_000, 8
    )
