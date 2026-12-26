from sample import add


def test_add_roundtrip() -> None:
    assert add(add(1, 2), -3) == 0
