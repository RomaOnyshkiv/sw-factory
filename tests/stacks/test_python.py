"""The python profile on real sample projects with the real toolchain (SPEC §7 "Stack profiles").

Skipped when ``uv`` is missing. The first run downloads pytest/ruff/mypy/bandit into the uv cache.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.python import PythonProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "python"
PROFILE = PythonProfile()

pytestmark = [
    pytest.mark.stack_python,
    pytest.mark.skipif(not doctor(PROFILE).ok, reason="python toolchain (uv) not installed"),
]


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    workspace = tmp_path / request.param
    shutil.copytree(SAMPLES / request.param, workspace)
    return workspace


@pytest.mark.parametrize("sample", ["passing", "failing", "venv_passing"], indirect=True)
def test_sample_projects_are_detected(sample: Path) -> None:
    assert PROFILE.detect(sample)


@pytest.mark.parametrize("sample", ["passing"], indirect=True)
async def test_passing_project_is_all_green(sample: Path) -> None:
    results = await LocalCheckRunner(default_timeout_s=600).run_all(PROFILE.checks(sample), sample)
    failed = {c.name: c.log_tail for c in results if not c.passed}
    assert failed == {}
    assert [c.name for c in results] == [s.name for s in PROFILE.checks(sample)]
    e2e = next(c for c in results if c.kind is CheckKind.E2E)
    assert e2e.exit_code == 5  # no e2e tests: optional suite, still a pass


@pytest.mark.parametrize("sample", ["failing"], indirect=True)
async def test_failing_project_fails_exactly_the_unit_check(sample: Path) -> None:
    results = await LocalCheckRunner(default_timeout_s=600).run_all(PROFILE.checks(sample), sample)
    assert [c.name for c in results if not c.passed] == ["pytest unit"]
    unit = next(c for c in results if c.kind is CheckKind.UNIT)
    assert "assert 5 == 6" in unit.log_tail


@pytest.mark.parametrize("sample", ["venv_passing"], indirect=True)
async def test_plain_venv_project_is_all_green(sample: Path) -> None:
    specs = PROFILE.checks(sample)
    assert specs[0].name == "create venv"
    results = await LocalCheckRunner(default_timeout_s=600).run_all(specs, sample)
    assert {c.name: c.log_tail for c in results if not c.passed} == {}
    assert len(results) == len(specs)
