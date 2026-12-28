"""The node profile on real sample projects with the real toolchain (SPEC §7 "Stack profiles", T26).

Runs in the goose image (`scripts/stack-tests.sh stack_node`): Node 24 with npm and corepack
(pnpm and yarn at the versions pinned in each sample's packageManager). The installs and the
audit need the npm registry.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.node import NodeProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "node"
PROFILE = NodeProfile()

pytestmark = [
    pytest.mark.stack_node,
    pytest.mark.skipif(
        not doctor(PROFILE).ok, reason="node toolchain (node, npm, corepack) missing"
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
        ("npm_passing", ["npm install", "build", "test", "tsc", "lint", "audit"]),
        ("pnpm_passing", ["pnpm install", "test", "test:integration", "lint", "audit"]),
        ("yarn_passing", ["yarn install", "test", "lint", "audit"]),
    ],
    indirect=["sample"],
)
async def test_each_package_manager_is_detected_and_green(sample: Path, checks: list[str]) -> None:
    assert [s.name for s in PROFILE.checks(sample)] == checks
    assert await run(sample) == {}


@pytest.mark.parametrize(
    ("sample", "failing", "evidence"),
    [
        ("npm_failing_unit", ["test"], "expected 5 to be 6"),
        ("npm_failing_tsc", ["tsc"], "TS2345"),  # no build script: tsc is the static check
        ("npm_failing_lint", ["lint"], "no-unused-vars"),
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, failing: list[str], evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == failing
    assert evidence in failed[failing[-1]]
