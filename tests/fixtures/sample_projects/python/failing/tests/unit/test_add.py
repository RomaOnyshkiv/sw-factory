from sample import add


def test_add_is_wrong_on_purpose() -> None:
    # Deliberately failing: the stack profile test expects exactly the unit check to fail.
    assert add(2, 3) == 6
