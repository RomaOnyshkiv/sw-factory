"""The ``esp32-circuitpython`` stack profile (SPEC §2a, T28): CircuitPython for ESP32 boards.

Detected by ``.fab/stack`` (handled by the registry), or by ``code.py`` with a ``lib/`` folder,
``boot.py``, ``settings.toml`` or an ``import board``. It supersedes the ``python`` profile.

Checks: CircuitPython's ``mpy-cross`` compile, pytest on the host (required: CircuitPython has no
unix port), ruff, and mypy with ``circuitpython-stubs``. Host tests import from ``lib/`` only:
the root's ``code.py`` would shadow the standard library's ``code`` module.
"""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks import _board_python as board
from fab.stacks.base import CheckSpec, HilSteps

STUBS = "circuitpython-stubs==11.0.1"
CIRCUITPYTHON_SIGNS = ("lib", "boot.py", "settings.toml")

PROMPT_CONTEXT = """\
ESP32 CircuitPython stack rules (CircuitPython 11):
- Layout: `code.py` (start-up only), optional `boot.py`, `settings.toml` without secrets, and the
  modules in `lib/` (your own and Adafruit libraries, pinned in a `requirements.txt` for circup).
  Put the logic in `lib/` modules that take pins/peripherals as arguments.
- Tests: `tests/test_*.py`, pytest on host CPython, importing from `lib/` (it is on the path) and
  passing fakes for `board`, `digitalio`, ... objects. `tests/hil/test_*.py` holds on-board
  tests: plain `test_*` functions that raise on failure, run only with hardware-in-the-loop and
  a human's approval.
- Code must compile with CircuitPython's `mpy-cross` (no CPython-only syntax or modules).
- mypy runs with the generic circuitpython-stubs: pin names (`board.LED`, `board.IO13`) are per
  board and not in them, so keep pin lookups in one place and mark those lines
  `# type: ignore[attr-defined]`. ruff must pass.
- The fabric runs: `fab-mpy-compile mpy-cross-circuitpython .`, pytest on `tests/` (host),
  `ruff check .`, `mypy .` with circuitpython-stubs.
- Never flash or write to a device yourself. Never delete, skip or weaken existing tests.
"""


class Esp32CircuitpythonProfile:
    id = "esp32-circuitpython"
    toolchain: tuple[str, ...] = ("mpy-cross-circuitpython", "fab-mpy-compile", "uv")
    supersedes: tuple[str, ...] = ("python",)

    def detect(self, workspace: Path) -> bool:
        if not (workspace / "code.py").is_file():
            return False
        return any((workspace / name).exists() for name in CIRCUITPYTHON_SIGNS) or board.mentions(
            workspace, ("code.py",), ("import board",)
        )

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return [
            board.compile_check("mpy-cross-circuitpython"),
            board.host_tests("lib", optional=False),
            board.ruff_check(),
            CheckSpec(
                name="mypy",
                kind=CheckKind.STATIC,
                command=(
                    *board.uv_tool("mypy", STUBS),
                    "mypy",
                    "--exclude",
                    "^tests/hil/",
                    ".",
                ),
            ),
        ]

    def hil(self, workspace: Path, port: str) -> HilSteps:
        return board.board_hil(workspace, port, circuitpython=True)

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT
