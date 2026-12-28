"""The esp32-idf profile on real ESP-IDF sample projects (SPEC §7, T29; part of SC-15).

Runs in the goose image (`scripts/stack-tests.sh stack_esp32_idf`). The first build of each
sample compiles ESP-IDF's components for the chip, so this suite takes minutes.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine import artifacts
from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.esp32_idf import Esp32IdfProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "esp32_idf"
PROFILE = Esp32IdfProfile()

pytestmark = [
    pytest.mark.stack_esp32_idf,
    pytest.mark.skipif(not doctor(PROFILE).ok, reason="ESP-IDF toolchain missing"),
]


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    workspace = tmp_path / request.param
    shutil.copytree(SAMPLES / request.param, workspace)
    return workspace


async def run(workspace: Path) -> dict[str, str]:
    specs = PROFILE.checks(workspace)
    results = await LocalCheckRunner(default_timeout_s=1800).run_all(specs, workspace)
    names = [c.name for c in results]
    assert names == [s.name for s in specs] or names == ["idf.py build"]  # a failed build stops
    return {c.name: c.log_tail for c in results if not c.passed}


@pytest.mark.parametrize("sample", ["passing"], indirect=True)
async def test_passing_project_builds_firmware_and_passes(sample: Path, tmp_path: Path) -> None:
    assert PROFILE.detect(sample)
    assert await run(sample) == {}
    kept = artifacts.collect(artifacts.wanted(PROFILE, sample), tmp_path / "kept")
    names = {a.name for a in kept}
    assert {"calc.bin", "calc.elf", "bootloader.bin", "partition-table.bin"} <= names
    assert "flasher_args.json" in names
    app = next(a for a in kept if a.name == "calc.bin")
    assert app.size > 10_000 and Path(app.path).read_bytes()[:1] == b"\xe9"  # ESP image magic


@pytest.mark.parametrize(
    ("sample", "checks", "evidence"),
    [
        ("failing_build", ["idf.py build"], "error"),
        ("failing_unit", ["unity host"], "1 Failures"),
        ("failing_cppcheck", ["cppcheck", "clang-tidy"], "memleak"),  # the analyzer finds it too
        ("failing_clang_tidy", ["clang-tidy"], "bugprone-implicit-widening"),  # cppcheck misses it
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, checks: list[str], evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == checks
    assert evidence in failed[checks[0]]
