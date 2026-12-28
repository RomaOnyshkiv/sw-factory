"""The ``esp32-platformio`` stack profile (SPEC §2a, T30): PlatformIO, Arduino or ESP-IDF.

Detected by ``platformio.ini``. It supersedes ``esp32-idf`` (a PlatformIO project on the ESP-IDF
framework also has ESP-IDF's ``CMakeLists.txt``).

Environments come from ``platformio.ini``: the device environments are those on the
``espressif32`` platform (all non-native ones if none is), the host one is ``native``.

Checks:

- build: ``pio run -e <device env> ...`` (every device environment);
- unit: ``pio test -e native``: Unity tests compiled and run on the host. Required: a project
  without a ``native`` environment fails it;
- static: ``pio check -e <first device env>`` failing on high and medium defects (cppcheck on
  ``src/``, ``lib/`` and ``include/`` unless the project sets ``check_src_filters``; framework
  packages skipped).

PlatformIO downloads each project's pinned platform, toolchain and libraries on first use into
``PLATFORMIO_CORE_DIR`` (``/cache/platformio`` in the goose image). Artifacts (kept after a
passing verify): ``firmware.bin``/``firmware.elf``, ``bootloader.bin`` and ``partitions.bin`` of
each device environment, named ``<env>-<file>``.
"""

from __future__ import annotations

import configparser
from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec, HilSteps

NATIVE_ENV = "native"
BUILD_TIMEOUT_S = 1800.0  # the first run downloads the platform, toolchain and framework
CHECK_SRC_FILTERS = "--src-filters=+<src/> +<lib/> +<include/>"
ARTIFACT_FILES = ("firmware.bin", "firmware.elf", "bootloader.bin", "partitions.bin")

PROMPT_CONTEXT = """\
ESP32 PlatformIO stack rules:
- `platformio.ini` with pinned versions: `platform = espressif32@<version>`, library versions
  in `lib_deps`. One device environment per board (e.g. `[env:esp32dev]`, `board = esp32dev`)
  and a host environment `[env:native]` with `platform = native` and `test_framework = unity`.
- Put the logic in libraries under `lib/<name>/src/` (plain C/C++, no Arduino or ESP-IDF
  headers) and keep `src/main.cpp` to wiring (setup/loop or app_main).
- Host tests are required: `test/test_<name>/test_main.cpp` with Unity, `setUp`/`tearDown`, and a
  `main()` that returns `UNITY_END()`; they run with `pio test -e native` (the device sources are
  not built for them).
- Commit `platformio.ini` and the sources, never `.pio/`.
- The fabric runs: `pio run -e <each esp32 env>`, `pio test -e native`,
  `pio check -e <esp32 env>` (cppcheck on src/, lib/, include/): leave no medium or high defects.
- Never upload/flash to a device, change eFuses, or enable flash encryption / secure boot.
  Never delete, skip or weaken existing tests.
"""


class Esp32PlatformioProfile:
    id = "esp32-platformio"
    toolchain: tuple[str, ...] = ("pio",)
    supersedes: tuple[str, ...] = ("esp32-idf",)

    def detect(self, workspace: Path) -> bool:
        return (workspace / "platformio.ini").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        devices = device_envs(workspace)
        env_args = [arg for env in devices for arg in ("-e", env)]
        specs = [
            CheckSpec(
                name="pio run",
                kind=CheckKind.BUILD,
                command=("pio", "run", *env_args),
                timeout_s=BUILD_TIMEOUT_S,
            ),
            CheckSpec(
                name="pio test native",
                kind=CheckKind.UNIT,
                command=("pio", "test", "-e", NATIVE_ENV),
                timeout_s=BUILD_TIMEOUT_S,
            ),
        ]
        check_env = ("-e", devices[0]) if devices else ()
        # pio checks only src/ by default; the logic lives in lib/ (unless the project says)
        filters = () if _sets_option(workspace, "check_src_filters") else (CHECK_SRC_FILTERS,)
        specs.append(
            CheckSpec(
                name="pio check",
                kind=CheckKind.STATIC,
                # --fail-on-defect matches one severity exactly, so both are named
                command=(
                    "pio",
                    "check",
                    *check_env,
                    "--fail-on-defect",
                    "high",
                    "--fail-on-defect",
                    "medium",
                    "--skip-packages",
                    *filters,
                ),
                timeout_s=BUILD_TIMEOUT_S,
            )
        )
        return specs

    def artifacts(self, workspace: Path) -> list[Path]:
        build = workspace / ".pio" / "build"
        return [build / env / name for env in device_envs(workspace) for name in ARTIFACT_FILES]

    def hil(self, workspace: Path, port: str) -> HilSteps:
        """``pio test`` on the first device environment: builds the tests for the board,
        uploads them and reads the results over serial."""
        devices = device_envs(workspace)
        if not devices:
            return HilSteps(checks=[], files=[])
        env = devices[0]
        check = CheckSpec(
            name=f"hil pio test {env}",
            kind=CheckKind.HIL,
            command=("pio", "test", "-e", env, "--upload-port", port, "--test-port", port),
            timeout_s=BUILD_TIMEOUT_S,
        )
        return HilSteps(checks=[check], files=self.artifacts(workspace))

    def prompt_context(self) -> str:
        return PROMPT_CONTEXT


def environments(workspace: Path) -> dict[str, str]:
    """``[env:<name>]`` sections of ``platformio.ini`` -> their ``platform`` (may be empty)."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string((workspace / "platformio.ini").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, configparser.Error):
        return {}  # `pio run` reports the broken file
    common = parser.get("env", "platform", fallback="")
    return {
        section.removeprefix("env:").strip(): parser.get(section, "platform", fallback=common)
        for section in parser.sections()
        if section.startswith("env:")
    }


def device_envs(workspace: Path) -> list[str]:
    """The ESP32 environments; all non-native ones if none names the espressif32 platform.
    Empty means "let ``pio run`` use its defaults"."""
    envs = {name: platform for name, platform in environments(workspace).items() if name}
    esp32 = [name for name, platform in envs.items() if "espressif32" in platform]
    if esp32:
        return esp32
    return [name for name, platform in envs.items() if platform.strip() != NATIVE_ENV]


def _sets_option(workspace: Path, option: str) -> bool:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string((workspace / "platformio.ini").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, configparser.Error):
        return False
    return any(parser.has_option(section, option) for section in parser.sections())
