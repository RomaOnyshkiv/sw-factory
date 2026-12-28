"""Build artifacts: which files are kept, where, and how they are described (T29)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fab.engine import artifacts
from fab.stacks.python import PythonProfile


class Firmware:
    id = "fw"
    toolchain: tuple[str, ...] = ()

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths

    def detect(self, workspace: Path) -> bool:
        return True

    def checks(self, workspace: Path) -> list:  # type: ignore[type-arg]
        return []

    def prompt_context(self) -> str:
        return ""

    def artifacts(self, workspace: Path) -> list[Path]:
        return [workspace / p for p in self.paths]


def test_only_existing_files_inside_the_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "build").mkdir(parents=True)
    (ws / "build" / "app.bin").write_bytes(b"\x00fw")
    outside = tmp_path / "secret.txt"
    outside.write_text("no")
    (ws / "build" / "link.bin").symlink_to(outside)
    profile = Firmware(["build/app.bin", "build/missing.bin", "build/link.bin", "build/app.bin"])
    assert artifacts.wanted(profile, ws) == [(ws / "build" / "app.bin").resolve()]
    assert artifacts.wanted(PythonProfile(), ws) == []  # no hook, no artifacts


def test_collect_copies_hashes_and_keeps_names_unique(tmp_path: Path) -> None:
    src = tmp_path / "build"
    (src / "bootloader").mkdir(parents=True)
    (src / "app.bin").write_bytes(b"app")
    (src / "bootloader" / "app.bin").write_bytes(b"boot")
    (src / "flasher_args.json").write_text("{}")
    dest = artifacts.artifacts_dir(tmp_path / "root", "t_1", "r_1")
    got = artifacts.collect(
        [src / "app.bin", src / "bootloader" / "app.bin", src / "flasher_args.json"],
        dest,
        taken=["flasher_args.json"],
    )
    assert [(a.name, a.size) for a in got] == [("app.bin", 3), ("bootloader-app.bin", 4)]
    assert got[0].sha256 == hashlib.sha256(b"app").hexdigest()
    assert Path(got[1].path) == dest / "bootloader-app.bin"
    assert dest == (tmp_path / "root" / "t_1" / "r_1.artifacts").resolve()
    assert (dest / "bootloader-app.bin").read_bytes() == b"boot"
