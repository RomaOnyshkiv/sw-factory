"""The rust profile on real sample projects with the real toolchain (SPEC §7 "Stack profiles", T27).

Runs in the goose image (`scripts/stack-tests.sh stack_rust`). `cargo audit` fetches the RustSec
advisory database, so the network is needed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fab.engine.checks import LocalCheckRunner
from fab.stacks.base import doctor
from fab.stacks.rust import RustProfile

SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "rust"
PROFILE = RustProfile()

pytestmark = [
    pytest.mark.stack_rust,
    pytest.mark.skipif(
        not doctor(PROFILE).ok, reason="rust toolchain (cargo, clippy, audit) missing"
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
        ("passing", ["cargo build", "cargo test", "cargo test integration", "rustfmt", "clippy",
                     "cargo audit"]),
        # binary-only member, no tests/, no Cargo.lock: unlocked build, which also writes the lock
        ("workspace_passing", ["cargo build", "cargo test", "rustfmt", "clippy", "cargo audit"]),
    ],
    indirect=["sample"],
)  # fmt: skip
async def test_passing_projects_are_all_green(sample: Path, checks: list[str]) -> None:
    assert [s.name for s in PROFILE.checks(sample)] == checks
    assert await run(sample) == {}


@pytest.mark.parametrize(
    ("sample", "check", "evidence"),
    [
        ("failing_unit", "cargo test", "left: 5"),
        ("failing_clippy", "clippy", "needless_return"),
        ("failing_fmt", "rustfmt", "Diff in"),
    ],
    indirect=["sample"],
)
async def test_failing_project_is_caught_by_the_right_check(
    sample: Path, check: str, evidence: str
) -> None:
    failed = await run(sample)
    assert list(failed) == [check]
    assert evidence in failed[check]
