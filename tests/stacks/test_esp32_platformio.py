"""The esp32-platformio profile on real PlatformIO samples (SPEC §7, T30).

Runs in the goose image (`scripts/stack-tests.sh stack_esp32_platformio`). The first run
downloads the espressif32 platform, the toolchain and the Arduino framework into
/cache/platformio, so it takes minutes and needs the network.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine import artifacts
from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.esp32_platformio import Esp32PlatformioProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "esp32_platformio"
PROFILE = Esp32PlatformioProfile()

pytestmark = [
    pytest.mark.stack_esp32_platformio,
    pytest.mark.skipif(not doctor(PROFILE).ok, reason="PlatformIO (pio) missing"),
]


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    workspace = tmp_path / request.param
    shutil.copytree(SAMPLES / request.param, workspace)
    return workspace


async def run(workspace: Path) -> dict[str, str]:
    specs = PROFILE.checks(workspace)
    results = await LocalCheckRunner(default_timeout_s=1800).run_all(specs, workspace)
    assert [c.name for c in results] == [s.name for s in specs]
    return {c.name: c.log_tail for c in results if not c.passed}


@pytest.mark.parametrize("sample", ["passing"], indirect=True)
async def test_passing_project_builds_firmware_and_passes(sample: Path, tmp_path: Path) -> None:
    assert await run(sample) == {}
    kept = artifacts.collect(artifacts.wanted(PROFILE, sample), tmp_path / "kept")
    names = {a.name for a in kept}
    assert {"firmware.bin", "firmware.elf", "bootloader.bin", "partitions.bin"} <= names
    firmware = next(a for a in kept if a.name == "firmware.bin")
    assert Path(firmware.path).read_bytes()[:1] == b"\xe9"  # ESP image magic


@pytest.mark.parametrize(
    ("sample", "check", "evidence"),
    [
        ("failing_unit", "pio test native", "FAILED"),
        ("failing_check", "pio check", "memleak"),
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, check: str, evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == [check]
    assert evidence in failed[check]
