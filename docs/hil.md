# Hardware-in-the-loop (ESP32)

HIL is off by default. When it is on, VERIFY first runs every other check. If they all pass,
it stops and asks for a `hil_flash` approval, showing a **flash plan**: the port, every build
file with its size and sha256, and every command.

- Approving runs exactly that plan, then records `hil` checks.
- Rejecting finishes verification without the board.
- A fix that changes the firmware changes the plan's id, so you are asked again.
- Any command argument that mentions eFuses, `espsecure`, secure boot or flash encryption is
  refused before anything runs.

Per stack:
- `esp32-idf`: pytest-embedded runs `tests/hil/`, or `idf.py flash` when that folder doesn't
  exist.
- `esp32-platformio`: `pio test` on the first ESP32 environment.
- `esp32-micropython` and `esp32-circuitpython`: `fab-mpy-hil` copies the app and `tests/hil/`
  to the board with mpremote and runs the `test_*` functions there.

## Settings

```bash
FAB_HIL_ENABLED=true
FAB_HIL_PORT=/dev/ttyUSB0       # or an rfc2217:// URL, see below
FAB_ESP32_TARGET=esp32          # the chip, if not a classic ESP32
```

## Where the board is plugged in

| fab runs in | Board on | How |
|---|---|---|
| local mode | the same machine | `FAB_HIL_PORT=/dev/ttyUSB0` (or `/dev/cu.usbserial-*` on macOS). The tools (ESP-IDF, mpremote, PlatformIO) must be installed on the host. |
| docker, Linux host (the Pi) | the host | `fab --deploy docker` adds `deploy/docker/compose.hil.yaml` for a `/dev/...` port: the device is passed into the goose container, and its user joins group `FAB_HIL_GID` (default 20, `dialout`). |
| docker, macOS (Docker Desktop) | the Mac | Docker Desktop cannot pass USB through. Run a serial bridge on the Mac (below). |
| k3d | the host | Experimental: `deploy/k8s/overlays/hil`, a kustomize component that makes the goose pod privileged and mounts the device. Apply it by hand; `fab --deploy k8s` never does. |

### macOS: the RFC 2217 serial bridge

```bash
uvx --from esptool esp_rfc2217_server -p 4000 /dev/cu.usbserial-0001
FAB_HIL_PORT='rfc2217://host.docker.internal:4000?ign_set_control'
```

`?ign_set_control` lets esptool's reset sequence work over the bridge. This route was used for
the SC-17 acceptance run.

**The bridge listens on every network interface, with no authentication.** While it runs,
anyone on your network can reach the board through port 4000: read its serial output, reset it,
or flash it. So:
- start it only for a HIL run and stop it right after;
- or block port 4000 for everything but the local machine in the macOS firewall (or `pf`).

fab never starts the bridge itself.

## Writing on-board tests

- ESP-IDF: pytest-embedded tests in `tests/hil/`, for example
  `dut.expect('boot ok', timeout=30)`.
- MicroPython / CircuitPython: `tests/hil/test_*.py`, with plain `test_*` functions that raise
  on failure. There is no unittest on the board.
- They run only on a board that someone approved flashing. Keep them short, and never touch
  eFuses, secure boot or flash encryption.
