from blink import Blinker


class FakePin:
    def __init__(self) -> None:
        self.state = 0

    def value(self, new: int | None = None) -> int:
        if new is not None:
            self.state = int(new)
        return self.state


def test_tick_toggles_the_pin() -> None:
    pin = FakePin()
    blinker = Blinker(pin)
    blinker.tick()
    blinker.tick()
    blinker.tick()
    assert (pin.state, blinker.toggles) == (0, 3)
