"""The esp32-micropython and esp32-circuitpython profiles on real samples (SPEC §7, T28).

Runs in the goose image (`scripts/stack-tests.sh "stack_esp32_micropython or
stack_esp32_circuitpython"`): mpy-cross for both ports, the MicroPython unix port, and uv for
pytest/ruff/mypy (the first run fetches them and circuitpython-stubs into the uv cache).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import StackProfile, doctor
from fab.stacks.esp32_circuitpython import Esp32CircuitpythonProfile
from fab.stacks.esp32_micropython import Esp32MicropythonProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects"
MICROPYTHON = Esp32MicropythonProfile()
CIRCUITPYTHON = Esp32CircuitpythonProfile()


def needs(profile: StackProfile) -> pytest.MarkDecorator:
    return pytest.mark.skipif(not doctor(profile).ok, reason=f"{profile.id} toolchain missing")


def copy(tmp_path: Path, port: str, name: str) -> Path:
    workspace = tmp_path / name
    shutil.copytree(SAMPLES / port / name, workspace)
    return workspace


async def run(profile: StackProfile, workspace: Path) -> dict[str, str]:
    """Failed check name -> log tail. A failed build stops the rest (the runner's rule)."""
    specs = profile.checks(workspace)
    results = await LocalCheckRunner(default_timeout_s=600).run_all(specs, workspace)
    names = [c.name for c in results]
    assert names == [s.name for s in specs] or names == ["mpy-cross"]
    return {c.name: c.log_tail for c in results if not c.passed}


@pytest.mark.stack_esp32_micropython
@needs(MICROPYTHON)
class TestMicropython:
    async def test_passing_sample_is_all_green(self, tmp_path: Path) -> None:
        workspace = copy(tmp_path, "esp32_micropython", "passing")
        assert MICROPYTHON.detect(workspace)
        assert [s.name for s in MICROPYTHON.checks(workspace)] == [
            "mpy-cross", "pytest host", "micropython unix", "ruff check", "mypy",
        ]  # fmt: skip
        assert await run(MICROPYTHON, workspace) == {}

    @pytest.mark.parametrize(
        ("name", "check", "evidence"),
        [
            ("failing_syntax", "mpy-cross", "SyntaxError"),
            ("failing_host", "pytest host", "assert (1, 3) == (0, 3)"),
            ("failing_unix", "micropython unix", "1 failed"),
        ],
    )
    async def test_failing_sample_is_caught_by_the_right_check(
        self, tmp_path: Path, name: str, check: str, evidence: str
    ) -> None:
        failed = await run(MICROPYTHON, copy(tmp_path, "esp32_micropython", name))
        assert list(failed) == [check]
        assert evidence in failed[check]


@pytest.mark.stack_esp32_circuitpython
@needs(CIRCUITPYTHON)
class TestCircuitpython:
    async def test_passing_sample_is_all_green(self, tmp_path: Path) -> None:
        workspace = copy(tmp_path, "esp32_circuitpython", "passing")
        assert CIRCUITPYTHON.detect(workspace) and not MICROPYTHON.detect(workspace)
        assert await run(CIRCUITPYTHON, workspace) == {}

    @pytest.mark.parametrize(
        ("name", "check", "evidence"),
        [
            ("failing_syntax", "mpy-cross", "SyntaxError"),
            ("failing_host", "pytest host", "assert True is False"),
        ],
    )
    async def test_failing_sample_is_caught_by_the_right_check(
        self, tmp_path: Path, name: str, check: str, evidence: str
    ) -> None:
        failed = await run(CIRCUITPYTHON, copy(tmp_path, "esp32_circuitpython", name))
        assert list(failed) == [check]
        assert evidence in failed[check]
