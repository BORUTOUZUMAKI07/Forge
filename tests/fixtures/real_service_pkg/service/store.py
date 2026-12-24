"""In-memory order repository with pagination."""

from __future__ import annotations

from service.models import Order


class OrderStore:
    def __init__(self) -> None:
        self._orders: dict[str, Order] = {}

    def save(self, order: Order) -> None:
        self._orders[order.order_id] = order

    def get(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def list_page(self, *, offset: int = 0, limit: int = 10) -> list[Order]:
        if offset < 0 or limit < 1:
            raise ValueError("offset must be >= 0 and limit >= 1")
        ordered = [self._orders[k] for k in sorted(self._orders)]
        return ordered[offset : offset + limit]
