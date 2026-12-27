import time

import board
import digitalio
from blink import Blinker  # lib/ is on the board's path

led = digitalio.DigitalInOut(board.LED)  # type: ignore[attr-defined]  # pin names are per board
led.direction = digitalio.Direction.OUTPUT
blinker = Blinker(led)
while True:
    blinker.tick()
    time.sleep(blinker.period_ms / 1000)
