"""Simple math helpers with an intentional subtraction bug for Forge tests."""


def add(a: int, b: int) -> int:
    # Intentional bug: subtracts instead of adding.
    return a - b


def multiply(a: int, b: int) -> int:
    return a * b
