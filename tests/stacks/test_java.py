"""The java profile on real sample projects with the real toolchain (SPEC §7 "Stack profiles", T25).

Runs in the goose image (`scripts/stack-tests.sh stack_java`): JDK 21, Maven, Gradle. Skipped
where they are missing. The first run downloads the plugins and JUnit into the Maven/Gradle caches.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.domain.enums import CheckKind
from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.java import JavaProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "java"
PROFILE = JavaProfile()

pytestmark = [
    pytest.mark.stack_java,
    pytest.mark.skipif(not doctor(PROFILE).ok, reason="java toolchain (java, mvn, gradle) missing"),
]


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    workspace = tmp_path / request.param
    shutil.copytree(SAMPLES / request.param, workspace)
    return workspace


async def run(workspace: Path) -> dict[str, str]:
    """Every check's name -> its log tail, for the checks that failed."""
    specs = PROFILE.checks(workspace)
    results = await LocalCheckRunner(default_timeout_s=900).run_all(specs, workspace)
    assert [c.name for c in results] == [s.name for s in specs]
    return {c.name: c.log_tail for c in results if not c.passed}


@pytest.mark.parametrize("sample", ["maven_passing"], indirect=True)
async def test_maven_project_is_all_green(sample: Path) -> None:
    assert [s.kind for s in PROFILE.checks(sample)] == [
        CheckKind.BUILD, CheckKind.UNIT, CheckKind.INTEGRATION, CheckKind.STATIC, CheckKind.STATIC,
    ]  # fmt: skip
    assert await run(sample) == {}


@pytest.mark.parametrize("sample", ["gradle_passing"], indirect=True)
async def test_gradle_project_is_all_green(sample: Path) -> None:
    assert await run(sample) == {}


@pytest.mark.parametrize(
    ("sample", "check", "evidence"),
    [
        ("maven_failing_unit", "mvn test", "expected: <6> but was: <5>"),
        ("maven_failing_checkstyle", "checkstyle", "Add_Numbers"),
        ("maven_failing_spotbugs", "spotbugs", "NP_"),
        ("gradle_failing_unit", "gradle test", "CalcTest"),
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, check: str, evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == [check]
    assert evidence in failed[check]
