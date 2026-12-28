"""The esp32-platformio profile: environments, planned checks, artifacts, supersession."""

from __future__ import annotations

from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.esp32_idf import Esp32IdfProfile
from fab.stacks.esp32_platformio import Esp32PlatformioProfile, device_envs
from fab.stacks.registry import Registry

PROFILE = Esp32PlatformioProfile()
INI = """[platformio]
default_envs = esp32dev

[env]
lib_deps = foo@1.0.0

[env:esp32dev]
platform = espressif32@9.0.0
board = esp32dev
build_flags = ${env.build_flags} -DX=1

[env:s3]
platform = espressif32@9.0.0
board = esp32-s3-devkitc-1

[env:native]
platform = native
"""


def ini(root: Path, text: str = INI) -> Path:
    (root / "platformio.ini").write_text(text)
    return root


def test_detects_platformio_and_supersedes_esp_idf(tmp_path: Path) -> None:
    assert not PROFILE.detect(tmp_path)
    ini(tmp_path)
    (tmp_path / "CMakeLists.txt").write_text("include($ENV{IDF_PATH}/tools/cmake/project.cmake)\n")
    registry = Registry([Esp32IdfProfile(), PROFILE])
    assert registry.detect(tmp_path) == ["esp32-platformio"]


def test_checks_cover_every_device_env(tmp_path: Path) -> None:
    specs = PROFILE.checks(ini(tmp_path))
    assert [(s.name, s.kind) for s in specs] == [
        ("pio run", CheckKind.BUILD), ("pio test native", CheckKind.UNIT),
        ("pio check", CheckKind.STATIC),
    ]  # fmt: skip
    assert specs[0].command == ("pio", "run", "-e", "esp32dev", "-e", "s3")
    assert specs[1].command == ("pio", "test", "-e", "native")
    assert specs[2].command == (
        "pio", "check", "-e", "esp32dev", "--fail-on-defect", "high", "--fail-on-defect",
        "medium", "--skip-packages", "--src-filters=+<src/> +<lib/> +<include/>",
    )  # fmt: skip
    ini(tmp_path, INI + "check_src_filters = +<src/>\n")  # the project's own filters win
    assert PROFILE.checks(tmp_path)[2].command[-1] == "--skip-packages"


def test_env_fallbacks(tmp_path: Path) -> None:
    ini(
        tmp_path,
        "[env:board]\nplatform = https://example.com/p.zip\n[env:native]\nplatform = native\n",
    )
    assert device_envs(tmp_path) == ["board"]  # no espressif32 platform: every non-native env
    ini(tmp_path, "[env]\nplatform = espressif32\n[env:a]\n[env:b]\n")
    assert device_envs(tmp_path) == ["a", "b"]  # inherited from [env]
    ini(tmp_path, "not an ini [[")
    assert device_envs(tmp_path) == []
    assert PROFILE.checks(tmp_path)[0].command == ("pio", "run")


def test_artifacts_per_device_env(tmp_path: Path) -> None:
    rel = [p.relative_to(tmp_path).as_posix() for p in PROFILE.artifacts(ini(tmp_path))]
    assert rel[:4] == [
        ".pio/build/esp32dev/firmware.bin", ".pio/build/esp32dev/firmware.elf",
        ".pio/build/esp32dev/bootloader.bin", ".pio/build/esp32dev/partitions.bin",
    ]  # fmt: skip
    assert len(rel) == 8 and not any("native" in p for p in rel)
