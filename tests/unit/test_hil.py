"""HIL flash plans and the eFuse / secure-boot guard (T31)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.engine import hil
from fab.stacks.base import CheckSpec, HilSteps
from fab.stacks.esp32_circuitpython import Esp32CircuitpythonProfile
from fab.stacks.esp32_idf import Esp32IdfProfile
from fab.stacks.esp32_micropython import Esp32MicropythonProfile
from fab.stacks.esp32_platformio import Esp32PlatformioProfile
from fab.stacks.python import PythonProfile

PORT = "/dev/ttyUSB0"


def spec(*command: str) -> CheckSpec:
    return CheckSpec(name="hil", kind=CheckKind.HIL, command=command)


@pytest.mark.parametrize(
    "command",
    [
        ("espefuse.py", "--port", PORT, "burn_efuse", "X"),
        ("idf.py", "efuse-burn"),
        ("idf.py", "secure-encrypt-flash-data"),
        ("espsecure.py", "sign_data"),
        ("esptool.py", "write_flash", "--encrypt", "0x0", "a.bin"),
        ("idf.py", "-D", "CONFIG_SECURE_BOOT=y", "build"),
        ("espefuse", "burn-key", "BLOCK_KEY0", "k.bin"),
        ("x", "flash_encryption"),
        ("espefuse.py", "write_protect_efuse", "X"),
    ],
)
def test_guard_refuses_efuse_secure_boot_and_encryption(command: tuple[str, ...]) -> None:
    with pytest.raises(hil.HilRefused, match="never does"):
        hil.guard(spec(*command))


@pytest.mark.parametrize(
    "command",
    [
        ("idf.py", "-p", PORT, "flash"),
        ("fab-mpy-hil", "rfc2217://host.docker.internal:4000", "--circuitpython"),
        ("pio", "test", "-e", "esp32dev", "--upload-port", PORT),
    ],
)
def test_guard_lets_normal_flashing_through(command: tuple[str, ...]) -> None:
    assert hil.guard(spec(*command)).command == command


class Fake:
    id = "fake"
    toolchain: tuple[str, ...] = ()

    def __init__(self, steps: HilSteps) -> None:
        self.steps = steps

    def detect(self, workspace: Path) -> bool:
        return True

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return []

    def prompt_context(self) -> str:
        return ""

    def hil(self, workspace: Path, port: str) -> HilSteps:
        return self.steps


def test_plan_lists_files_with_hashes_and_changes_with_them(tmp_path: Path) -> None:
    (tmp_path / "fw.bin").write_bytes(b"\xe9one")
    outside = tmp_path.parent / "outside.bin"
    outside.write_bytes(b"x")
    steps = HilSteps([spec("flash", PORT)], [tmp_path / "fw.bin", outside, tmp_path / "gone"])
    plan = hil.plan_for(Fake(steps), tmp_path, PORT)  # type: ignore[arg-type]
    assert plan is not None
    assert [f.name for f in plan.files] == ["fw.bin"]  # outside the workspace / missing: dropped
    text = plan.describe()
    assert (
        text.startswith(f"flash plan {plan.id}: ") and PORT in text and "flash /dev/ttyUSB0" in text
    )
    assert hil.approved_plan_id(text) == plan.id
    assert hil.approved_plan_id("something else") is None

    same = hil.plan_for(Fake(steps), tmp_path, PORT)  # type: ignore[arg-type]
    assert same is not None and same.id == plan.id
    (tmp_path / "fw.bin").write_bytes(b"\xe9two")
    changed = hil.plan_for(Fake(steps), tmp_path, PORT)  # type: ignore[arg-type]
    assert changed is not None and changed.id != plan.id
    other_port = hil.plan_for(Fake(steps), tmp_path, "/dev/ttyUSB1")  # type: ignore[arg-type]
    assert other_port is not None and other_port.id != changed.id


def test_no_plan_without_a_hook_or_steps(tmp_path: Path) -> None:
    assert hil.plan_for(PythonProfile(), tmp_path, PORT) is None
    assert hil.plan_for(Fake(HilSteps([], [])), tmp_path, PORT) is None  # type: ignore[arg-type]
    refused = Fake(HilSteps([spec("espefuse.py", "summary")], []))
    with pytest.raises(hil.HilRefused):
        hil.plan_for(refused, tmp_path, PORT)  # type: ignore[arg-type]


def files(root: Path, *paths: str) -> Path:
    for rel in paths:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    return root


def test_idf_hook_flashes_or_runs_pytest_embedded(tmp_path: Path) -> None:
    ws = files(tmp_path, "build/app.bin", "sdkconfig")
    (ws / "sdkconfig").write_text('CONFIG_IDF_TARGET="esp32s3"\n')
    steps = Esp32IdfProfile().hil(ws, PORT)
    assert [c.command for c in steps.checks] == [("idf.py", "-p", PORT, "flash")]
    assert ws / "build" / "app.bin" in steps.files
    files(ws, "tests/hil/test_board.py")
    [check] = Esp32IdfProfile().hil(ws, PORT).checks
    assert check.command == ("fab-idf-hil", PORT, "esp32s3")


def test_platformio_hook_tests_on_the_first_device_env(tmp_path: Path) -> None:
    (tmp_path / "platformio.ini").write_text(
        "[env:esp32dev]\nplatform = espressif32\n[env:native]\nplatform = native\n"
    )
    [check] = Esp32PlatformioProfile().hil(tmp_path, PORT).checks
    assert check.command == (
        "pio", "test", "-e", "esp32dev", "--upload-port", PORT, "--test-port", PORT,
    )  # fmt: skip


def test_board_python_hooks_copy_app_and_tests(tmp_path: Path) -> None:
    mp = files(tmp_path / "mp", "main.py", "blink.py", "lib/x.py", "tests/test_host.py")
    assert Esp32MicropythonProfile().hil(mp, PORT).checks == []  # no tests/hil: no HIL
    files(mp, "tests/hil/test_led.py")
    steps = Esp32MicropythonProfile().hil(mp, PORT)
    assert [c.command for c in steps.checks] == [("fab-mpy-hil", PORT)]
    names = sorted(p.relative_to(mp).as_posix() for p in steps.files)
    assert names == ["blink.py", "lib/x.py", "main.py", "tests/hil/test_led.py"]

    cp = files(tmp_path / "cp", "code.py", "helper.py", "lib/blink.py", "tests/hil/test_led.py")
    steps = Esp32CircuitpythonProfile().hil(cp, PORT)
    assert [c.command for c in steps.checks] == [("fab-mpy-hil", PORT, "--circuitpython")]
    assert "helper.py" not in [p.name for p in steps.files]  # CircuitPython runs code.py only
