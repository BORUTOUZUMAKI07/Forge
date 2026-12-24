"""Service façade connecting pricing, auth, and store."""

from __future__ import annotations

from service.auth import is_admin, parse_bearer
from service.models import Order, User
from service.pricing import order_total
from service.store import OrderStore


class ServiceAPI:
    def __init__(self, store: OrderStore | None = None) -> None:
        self.store = store or OrderStore()

    def submit_order(self, order: Order) -> float:
        total = order_total(order)
        self.store.save(order)
        return total

    def admin_list_orders(
        self, user: User, auth_header: str, *, offset: int = 0, limit: int = 10
    ) -> list[Order]:
        parse_bearer(auth_header)
        if not is_admin(user):
            raise PermissionError("admin role required")
        return self.store.list_page(offset=offset, limit=limit)
