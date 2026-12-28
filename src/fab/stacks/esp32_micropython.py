"""The ``esp32-micropython`` stack profile (SPEC §2a, T28): MicroPython firmware for the ESP32.

Detected by ``.fab/stack`` (handled by the registry), or by ``boot.py`` / ``main.py`` with a sign
of MicroPython: an import of ``machine`` (or ``network``, ``esp32``) in them, or ``micropython`` in
a requirements file. It supersedes the ``python`` profile when both match.

Checks: ``mpy-cross`` compile, pytest on the host, the ``tests/unix`` suite on the MicroPython
unix port (``fab-mpy-test``) when present, ruff, and mypy against the ESP32 stubs (the image's
``/opt/micropython/mypy.ini``). On-device tests (``tests/hil``) belong to HIL (T31).
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks import _board_python as board
from fab.stacks.base import CheckSpec, HilSteps

MYPY_CONFIG = "/opt/micropython/mypy.ini"
ENTRY_FILES = ("boot.py", "main.py")
MICROPYTHON_IMPORTS = ("import machine", "from machine", "import network", "import esp32")

PROMPT_CONTEXT = """\
ESP32 MicroPython stack rules (MicroPython 1.29, board target from FAB_ESP32_TARGET):
- Layout: `boot.py` (minimal), `main.py` (start-up only), modules at the root or in `lib/`.
  Keep hardware access (`machine`, `network`, ...) thin and in few places; put the logic in plain
  modules that take pins/peripherals as arguments, so it runs on the host too.
- Tests:
  - `tests/test_*.py`: pytest on host CPython. Pass fake pins/peripherals; never import
    `machine` in code under test without a fake (`sys.modules` in a conftest is fine).
  - `tests/unix/test_*.py`: `unittest` tests run on the MicroPython unix port (no hardware
    modules there either), for behaviour that must hold on MicroPython itself.
  - `tests/hil/test_*.py`: on-board tests, plain `test_*` functions that raise on failure
    (no unittest on the board); run only with hardware-in-the-loop and a human's approval.
- Code must compile with MicroPython's `mpy-cross` (no CPython-only syntax or modules such as
  `dataclasses`, `typing` at runtime, or `pathlib`); use `time.sleep_ms`, `micropython.const`, ...
- Type hints are checked by mypy against micropython-esp32-stubs; ruff must pass.
- The fabric runs: `fab-mpy-compile mpy-cross .`, pytest on `tests/` (host), `fab-mpy-test`
  (`tests/unix`, if present), `ruff check .`, `mypy --config-file /opt/micropython/mypy.ini .`.
- Never flash or write to a device yourself. Never delete, skip or weaken existing tests.
"""


class Esp32MicropythonProfile:
    id = "esp32-micropython"
    toolchain: tuple[str, ...] = (
        "mpy-cross",
        "micropython",
        "fab-mpy-compile",
        "fab-mpy-test",
        "uv",
    )
    supersedes: tuple[str, ...] = ("python",)

    def detect(self, workspace: Path) -> bool:
        if not any((workspace / name).is_file() for name in ENTRY_FILES):
            return False
        return board.mentions(workspace, ENTRY_FILES, MICROPYTHON_IMPORTS) or board.mentions(
            workspace, ("requirements*.txt",), ("micropython",)
        )

    def checks(self, workspace: Path) -> list[CheckSpec]:
        unix = board.has_tests(workspace, "tests/unix")
        specs = [
            board.compile_check("mpy-cross"),
            board.host_tests(". lib", optional=unix),
        ]
        if unix:
            specs.append(
                CheckSpec(name="micropython unix", kind=CheckKind.UNIT, command=("fab-mpy-test",))
            )
        specs += [
            board.ruff_check(),
            CheckSpec(
                name="mypy",
                kind=CheckKind.STATIC,
                command=(*board.uv_tool("mypy"), "mypy", "--config-file", MYPY_CONFIG, "."),
            ),
        ]
        return specs

    def hil(self, workspace: Path, port: str) -> HilSteps:
        return board.board_hil(workspace, port, circuitpython=False)

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT
