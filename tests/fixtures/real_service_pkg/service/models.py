"""Domain models for the mini service fixture."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class User:
    user_id: str
    email: str
    role: str = "member"


@dataclass(frozen=True)
class OrderItem:
    sku: str
    unit_price: float
    qty: int


@dataclass(frozen=True)
class Order:
    order_id: str
    user_id: str
    items: tuple[OrderItem, ...]
    discount_rate: float = 0.0
