from calculator import add, multiply


def test_add() -> None:
    assert add(2, 3) == 5
    assert add(-1, 4) == 3


def test_multiply() -> None:
    assert multiply(3, 4) == 12
