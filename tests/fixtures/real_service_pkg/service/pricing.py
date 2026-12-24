"""Pricing calculations for orders."""

from __future__ import annotations

from service.models import Order


def subtotal(order: Order) -> float:
    total = 0.0
    for item in order.items:
        if item.unit_price < 0:
            raise ValueError("unit_price must be non-negative")
        if item.qty < 0:
            raise ValueError("qty must be non-negative")
        total += item.unit_price * item.qty
    return round(total, 2)


def compute_discount(amount: float, rate: float) -> float:
    if rate < 0 or rate > 1:
        raise ValueError("discount rate must be between 0 and 1")
    return round(amount * rate, 2)


def order_total(order: Order) -> float:
    sub = subtotal(order)
    disc = compute_discount(sub, order.discount_rate)
    return round(max(0.0, sub - disc), 2)
