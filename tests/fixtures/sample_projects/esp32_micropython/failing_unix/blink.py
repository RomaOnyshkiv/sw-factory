"""Blink logic, kept apart from the hardware so it runs on the host too."""


class Blinker:
    """Toggles a pin-like object (anything with ``value()``) and counts the toggles."""

    def __init__(self, pin: object, period_ms: int = 500) -> None:
        self.pin = pin
        self.period_ms = period_ms
        self.toggles = 0

    def tick(self) -> None:
        self.pin.value(not self.pin.value())  # type: ignore[attr-defined]
        self.toggles += 1
