"""Tests for real_mini_pkg."""

from __future__ import annotations

import pytest
from billing import apply_discount, cart_total
from utils import clamp, parse_kv_pairs


def test_clamp() -> None:
    assert clamp(5, 0, 10) == 5
    assert clamp(-1, 0, 10) == 0
    assert clamp(99, 0, 10) == 10
    with pytest.raises(ValueError):
        clamp(1, 5, 2)


def test_parse_kv_pairs() -> None:
    assert parse_kv_pairs("a=1, b=2 , , bad") == {"a": "1", "b": "2"}


def test_billing() -> None:
    assert apply_discount(100.0, 10.0) == 90.0
    assert apply_discount(100.0, 150.0) == 0.0
    assert cart_total([20.0, 30.0], 20.0) == 40.0
    with pytest.raises(ValueError):
        apply_discount(-5.0, 10.0)
