"""Baseline unit tests for real_service_pkg fixture."""

from __future__ import annotations

import pytest
from service.api import ServiceAPI
from service.auth import parse_bearer
from service.models import Order, OrderItem, User
from service.pricing import order_total, subtotal


def test_order_pricing() -> None:
    order = Order(
        order_id="o1",
        user_id="u1",
        items=(
            OrderItem(sku="A", unit_price=10.0, qty=2),
            OrderItem(sku="B", unit_price=5.0, qty=1),
        ),
        discount_rate=0.2,
    )
    assert subtotal(order) == 25.0
    assert order_total(order) == 20.0


def test_api_submit_and_admin_list() -> None:
    api = ServiceAPI()
    order = Order(order_id="o1", user_id="u1", items=(OrderItem(sku="A", unit_price=12.0, qty=1),))
    assert api.submit_order(order) == 12.0
    admin = User(user_id="admin1", email="admin@example.local", role="admin")
    assert len(api.admin_list_orders(admin, "Bearer tok123")) == 1
    member = User(user_id="m1", email="m@example.local", role="member")
    with pytest.raises(PermissionError):
        api.admin_list_orders(member, "Bearer tok123")


def test_invalid_bearer_rejected() -> None:
    with pytest.raises(ValueError):
        parse_bearer("Basic abc")
