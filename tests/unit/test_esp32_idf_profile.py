"""The esp32-idf profile: detection, the chip target, planned checks and artifacts."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.stacks.esp32_idf import Esp32IdfProfile
from fab.stacks.registry import Registry

PROFILE = Esp32IdfProfile()
IDF_CMAKE = "include($ENV{IDF_PATH}/tools/cmake/project.cmake)\nproject(x)\n"


def project(root: Path, **files: str) -> Path:
    for rel, text in {"CMakeLists.txt": IDF_CMAKE, **files}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_detects_only_esp_idf_cmake_projects(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text("project(plain C)\n")
    assert not PROFILE.detect(tmp_path)
    assert PROFILE.detect(project(tmp_path))


def test_checks_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FAB_ESP32_TARGET", raising=False)
    specs = PROFILE.checks(project(tmp_path, **{"main/main.c": "", "host_test/main/t.c": ""}))
    assert [(s.name, s.kind) for s in specs] == [
        ("idf.py build", CheckKind.BUILD), ("unity host", CheckKind.UNIT),
        ("cppcheck", CheckKind.STATIC), ("clang-tidy", CheckKind.STATIC),
    ]  # fmt: skip
    assert specs[0].command == ("idf.py", "-D", "IDF_TARGET=esp32", "build")
    assert specs[0].timeout_s == specs[1].timeout_s == 1800
    assert specs[1].command == ("fab-idf-host-test", "host_test")
    assert specs[2].command[-2:] == ("main", "host_test/main")  # components/ absent
    assert "--error-exitcode=1" in specs[2].command
    assert specs[3].command == ("fab-idf-clang-tidy",)


def test_target_comes_from_the_project_then_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAB_ESP32_TARGET", "esp32c3")
    ws = project(tmp_path)
    assert PROFILE.checks(ws)[0].command[:3] == ("idf.py", "-D", "IDF_TARGET=esp32c3")
    (ws / "sdkconfig.defaults").write_text('CONFIG_FOO=y\nCONFIG_IDF_TARGET="esp32s3"\n')
    assert PROFILE.checks(ws)[0].command[2] == "IDF_TARGET=esp32s3"
    (ws / "sdkconfig").write_text('CONFIG_IDF_TARGET="esp32"\n')
    assert PROFILE.checks(ws)[0].command == ("idf.py", "build")  # sdkconfig decides


def test_artifacts_point_into_build(tmp_path: Path) -> None:
    ws = project(tmp_path, **{"build/calc.bin": "", "build/calc.elf": ""})
    rel = [p.relative_to(ws).as_posix() for p in PROFILE.artifacts(ws)]
    assert rel == [
        "build/calc.bin", "build/calc.elf", "build/bootloader/bootloader.bin",
        "build/partition_table/partition-table.bin", "build/flasher_args.json",
    ]  # fmt: skip


def test_registered() -> None:
    assert "esp32-idf" in Registry.from_entry_points().ids
    assert "exit(UNITY_END())" in PROFILE.prompt_context()
