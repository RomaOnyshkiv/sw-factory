"""The ``esp32-idf`` stack profile (SPEC §2a, T29): ESP-IDF v5.5 C/C++ firmware, the default for
ESP32 C/C++.

Detected by a top-level ``CMakeLists.txt`` that includes ESP-IDF's ``project.cmake``.

Checks:

- build: ``idf.py build`` for the chip. The project's ``sdkconfig`` decides the target when there
  is one; otherwise ``CONFIG_IDF_TARGET`` in ``sdkconfig.defaults``, else ``FAB_ESP32_TARGET``
  (default ``esp32``) is passed as ``-D IDF_TARGET``. ESP-IDF compiles with ``-Werror=all``.
- unit: ``fab-idf-host-test host_test``: the ``host_test/`` app, built for ESP-IDF's ``linux``
  target and run on the host; its Unity tests must all pass. A project without it fails this
  check: firmware logic needs host tests too.
- static: cppcheck over ``main/``, ``components/`` and the host tests; then clang-tidy
  (``fab-idf-clang-tidy``: Espressif's clang-tidy over the firmware build's own sources,
  clang-analyzer, bugprone and performance checks, or the project's ``.clang-tidy``).

Artifacts (kept after a passing verify): the app ``.bin`` and ``.elf``, the bootloader, the
partition table and ``flasher_args.json`` (what ``esptool`` needs to flash them).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec, HilSteps

DEFAULT_TARGET = "esp32"
BUILD_TIMEOUT_S = 1800.0  # the first build compiles all of ESP-IDF's components
SOURCE_DIRS = ("main", "components", "host_test/main")
_TARGET = re.compile(r'^CONFIG_IDF_TARGET="([a-z0-9]+)"', re.MULTILINE)

PROMPT_CONTEXT = """\
ESP-IDF stack rules (ESP-IDF v5.5, C11/C++17, chip from sdkconfig or FAB_ESP32_TARGET):
- Standard layout: top-level `CMakeLists.txt` including `$ENV{IDF_PATH}/tools/cmake/project.cmake`,
  `main/` (app_main, start-up only), and the logic in components under `components/<name>/`
  (`idf_component_register`, public headers in `include/`). Keep hardware access (drivers,
  GPIO, Wi-Fi) behind small interfaces so the logic builds for the host.
- Host tests are required: an ESP-IDF app in `host_test/` (its own CMakeLists.txt with
  `set(EXTRA_COMPONENT_DIRS "../components")`, `set(COMPONENTS main)`) whose `main/` has Unity
  tests and an `app_main` that ends with `exit(UNITY_END());`. The fabric builds it for the
  `linux` target and runs it; every test must pass.
- Commit `sdkconfig.defaults` (not `build/`, `managed_components/` or `host_test/build-linux/`).
  Component Manager dependencies go in `idf_component.yml` with pinned versions.
- No warnings (ESP-IDF builds with -Werror=all), no cppcheck and no clang-tidy findings
  (clang-analyzer-*, bugprone-*, performance-*; a project `.clang-tidy` replaces that set).
- The fabric runs: `idf.py build` (with `-D IDF_TARGET=<chip>` when there is no sdkconfig),
  `fab-idf-host-test host_test`, `cppcheck` on main/, components/, host_test/main/, then
  `fab-idf-clang-tidy` on the firmware's own sources.
- On-board tests (optional) go in `tests/hil/` as pytest-embedded tests (`dut.expect(...)`); the
  fabric runs them only with hardware-in-the-loop enabled and a human's flash approval.
- Never flash a device, change eFuses, or enable flash encryption / secure boot.
  Never delete, skip or weaken existing tests.
"""


class Esp32IdfProfile:
    id = "esp32-idf"
    noise = ("build/**", "sdkconfig.old")  # idf.py outputs
    toolchain: tuple[str, ...] = ("idf.py", "fab-idf-host-test", "cppcheck", "fab-idf-clang-tidy")

    def detect(self, workspace: Path) -> bool:
        return _includes_project_cmake(workspace / "CMakeLists.txt")

    def checks(self, workspace: Path) -> list[CheckSpec]:
        target = (
            ()
            if (workspace / "sdkconfig").is_file()
            else ("-D", f"IDF_TARGET={_target(workspace)}")
        )
        sources = [d for d in SOURCE_DIRS if (workspace / d).is_dir()] or ["."]
        return [
            CheckSpec(
                name="idf.py build",
                kind=CheckKind.BUILD,
                command=("idf.py", *target, "build"),
                timeout_s=BUILD_TIMEOUT_S,
            ),
            CheckSpec(
                name="unity host",
                kind=CheckKind.UNIT,
                command=("fab-idf-host-test", "host_test"),
                timeout_s=BUILD_TIMEOUT_S,
            ),
            CheckSpec(
                name="cppcheck",
                kind=CheckKind.STATIC,
                command=(
                    "cppcheck",
                    "--quiet",
                    "--error-exitcode=1",
                    "--inline-suppr",
                    "--enable=warning,performance,portability",
                    "--std=c11",
                    "--suppress=missingIncludeSystem",
                    "--suppress=unmatchedSuppression",
                    *sources,
                ),  # fmt: skip
            ),
            CheckSpec(
                name="clang-tidy",
                kind=CheckKind.STATIC,
                command=("fab-idf-clang-tidy",),  # reads build/compile_commands.json
            ),
        ]

    def artifacts(self, workspace: Path) -> list[Path]:
        build = workspace / "build"
        return [
            *sorted(build.glob("*.bin")),
            *sorted(build.glob("*.elf")),
            build / "bootloader" / "bootloader.bin",
            build / "partition_table" / "partition-table.bin",
            build / "flasher_args.json",
        ]

    def hil(self, workspace: Path, port: str) -> HilSteps:
        """Flash the built app; with ``tests/hil/``, pytest-embedded flashes it and tests it."""
        if (workspace / "tests" / "hil").is_dir():
            check = CheckSpec(
                name="hil pytest-embedded",
                kind=CheckKind.HIL,
                command=("fab-idf-hil", port, _chip(workspace)),
                timeout_s=BUILD_TIMEOUT_S,
            )
        else:
            check = CheckSpec(
                name="hil flash", kind=CheckKind.HIL, command=("idf.py", "-p", port, "flash")
            )
        return HilSteps(checks=[check], files=self.artifacts(workspace))

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def _chip(workspace: Path) -> str:
    """The chip the app was built for: the generated ``sdkconfig`` first."""
    try:
        found = _TARGET.search((workspace / "sdkconfig").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        found = None
    return found.group(1) if found else _target(workspace)


def _target(workspace: Path) -> str:
    try:
        found = _TARGET.search((workspace / "sdkconfig.defaults").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        found = None
    if found:
        return found.group(1)
    return os.environ.get("FAB_ESP32_TARGET") or DEFAULT_TARGET


def _includes_project_cmake(path: Path) -> bool:
    try:
        return "tools/cmake/project.cmake" in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
