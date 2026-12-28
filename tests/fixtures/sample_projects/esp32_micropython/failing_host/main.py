import time

import machine

from blink import Blinker

blinker = Blinker(machine.Pin(2, machine.Pin.OUT))
while True:
    blinker.tick()
    time.sleep_ms(blinker.period_ms)
