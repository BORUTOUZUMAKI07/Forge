"""Discount and subtotal calculator used in multi-file eval tasks."""

from __future__ import annotations

from utils import clamp


def apply_discount(subtotal: float, percent: float) -> float:
    """Apply a percentage discount clamped to [0, 100]."""
    if subtotal < 0:
        raise ValueError("subtotal must be non-negative")
    pct = clamp(percent, 0.0, 100.0)
    return round(subtotal * (1.0 - pct / 100.0), 2)


def cart_total(prices: list[float], discount_percent: float = 0.0) -> float:
    """Compute final total for a cart of item prices."""
    subtotal = sum(prices)
    return apply_discount(subtotal, discount_percent)
