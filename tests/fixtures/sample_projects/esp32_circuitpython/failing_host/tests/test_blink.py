from blink import Blinker


class FakeLed:
    value = False


def test_tick_toggles_the_led() -> None:
    led = FakeLed()
    blinker = Blinker(led)
    blinker.tick()
    assert led.value is False
