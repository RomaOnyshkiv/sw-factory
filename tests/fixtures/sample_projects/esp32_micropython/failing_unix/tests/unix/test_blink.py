import unittest

from blink import Blinker


class FakePin:
    def __init__(self):
        self.state = 0

    def value(self, new=None):
        if new is not None:
            self.state = int(new)
        return self.state


class TestBlinker(unittest.TestCase):
    def test_tick_toggles_the_pin(self):
        pin = FakePin()
        blinker = Blinker(pin)
        blinker.tick()
        self.assertEqual(pin.state, 0)
