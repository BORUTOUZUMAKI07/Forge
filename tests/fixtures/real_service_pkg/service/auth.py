"""Simple token parsing and role checks."""

from __future__ import annotations

from service.models import User


def parse_bearer(header: str) -> str:
    parts = header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise ValueError("Invalid bearer header")
    return parts[1]


def is_admin(user: User) -> bool:
    return user.role.strip().lower() == "admin"
