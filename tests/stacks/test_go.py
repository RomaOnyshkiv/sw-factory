"""The go profile on real sample projects with the real toolchain (SPEC §7 "Stack profiles", T34).

Runs in the goose image (`scripts/stack-tests.sh stack_go`). `govulncheck` fetches the Go
vulnerability database and the samples download modules, so the network is needed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.go import GoProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "go"
PROFILE = GoProfile()
STATIC = ["gofmt", "go vet", "staticcheck", "govulncheck"]

pytestmark = [
    pytest.mark.stack_go,
    pytest.mark.skipif(
        not doctor(PROFILE).ok, reason="go toolchain (go, staticcheck, govulncheck) missing"
    ),
]


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    workspace = tmp_path / request.param
    shutil.copytree(SAMPLES / request.param, workspace)
    return workspace


async def run(workspace: Path) -> dict[str, str]:
    specs = PROFILE.checks(workspace)
    results = await LocalCheckRunner(default_timeout_s=900).run_all(specs, workspace)
    assert [c.name for c in results] == [s.name for s in specs]
    return {c.name: c.log_tail for c in results if not c.passed}


@pytest.mark.parametrize(
    ("sample", "checks"),
    [
        ("passing", ["go build", "go test", "go test integration", *STATIC]),
        # go.work with two modules: the patterns are its `use` directories
        ("workspace_passing", ["go build", "go test", *STATIC[:3], "govulncheck greet",
                               "govulncheck app"]),
    ],
    indirect=["sample"],
)  # fmt: skip
async def test_passing_projects_are_all_green(sample: Path, checks: list[str]) -> None:
    assert [s.name for s in PROFILE.checks(sample)] == checks
    assert await run(sample) == {}


async def test_integration_tests_really_run(tmp_path: Path) -> None:
    workspace = tmp_path / "passing"
    shutil.copytree(SAMPLES / "passing", workspace)
    test = workspace / "calc" / "integration_test.go"
    test.write_text(test.read_text().replace("got != 2", "got != 3"))
    assert list(await run(workspace)) == ["go test integration"]


@pytest.mark.parametrize(
    ("sample", "check", "evidence"),
    [
        ("failing_unit", "go test", "Add(2, 2) = 4, want 5"),
        ("failing_fmt", "gofmt", "gofmt would reformat"),
        ("failing_vet", "go vet", "passes lock by value"),
        ("failing_staticcheck", "staticcheck", "U1000"),
        ("failing_govulncheck", "govulncheck", "GO-2020-0015"),
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, check: str, evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == [check]
    assert evidence in failed[check]
