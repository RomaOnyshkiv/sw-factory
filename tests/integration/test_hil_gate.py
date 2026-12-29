"""Hardware-in-the-loop gate (SPEC §2a, T31), mocked: real Engine + Mongo + stages, fake goose,
and a "board" that is a log file the HIL commands append to.

Nothing reaches the board before a ``hil_flash`` approval of the exact flash plan; a rejection
finishes without the board; a fix that changes the firmware asks again; eFuse / secure-boot
commands are refused before anything runs.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver

from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.domain.models import Destination, InteractionKind, Source, Status, Task
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine, RunOutcome
from fab.engine.nodes.build import BuildStage
from fab.engine.nodes.fix import FixStage
from fab.engine.nodes.intake import Intake
from fab.engine.nodes.plan import PlanStage
from fab.engine.nodes.verify import VerifyStage
from fab.engine.workspace import ScratchWorkspaces
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.sources import SourceLoader
from fab.stacks.base import CheckSpec, HilSteps
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.integration.test_verify_fix import (
    Db,
    ToyProfile,
    Wired,
    apply,
    build_turn,
    checkpointer,  # noqa: F401 - fixture
    plan_turn,
    propose,
    toolchain_ok,
)

pytestmark = pytest.mark.integration
PY = sys.executable
PORT = "/dev/ttyUSB-fake"
BOARD_OK = "import pathlib, sys; sys.exit(not pathlib.Path('hil_ok').exists())"


class BoardProfile(ToyProfile):
    """The toy stack plus HIL steps: "flash" app.py by logging it, then test on the "board"."""

    def __init__(self, board: Path, *, extra: tuple[str, ...] = ()) -> None:
        self.board = board
        self.extra = extra

    def hil(self, workspace: Path, port: str) -> HilSteps:
        write = (
            "import pathlib, sys; "
            "pathlib.Path(sys.argv[1]).open('a').write(sys.argv[2] + ' ' + "
            "pathlib.Path('app.py').read_text().splitlines()[1].strip() + '\\n')"
        )
        return HilSteps(
            checks=[
                CheckSpec(
                    name="flash",
                    kind=CheckKind.HIL,
                    command=(PY, "-c", write, str(self.board), port, *self.extra),
                ),
                CheckSpec(name="board tests", kind=CheckKind.HIL, command=(PY, "-c", BOARD_OK)),
            ],
            files=[workspace / "app.py", workspace / "missing.bin"],
        )


class NoBoard(ToyProfile):
    """A stack with no HIL hook and no build artifacts."""

    def artifacts(self, workspace: Path) -> list[Path]:
        return []


@dataclass
class Harness:
    db: Db
    engine: Engine
    goose: FakeGoose
    board: Path

    @property
    def repos(self) -> Repos:
        return Repos(self.db)

    async def until_flash_approval(self) -> tuple[Task, RunOutcome]:
        task = Task.new(
            source=Source.prompt("Blink the LED"),
            destination=Destination.local("/srv/fw"),
            owner="roma",
        )
        await self.repos.tasks.insert(task)
        out = await self.engine.start(task.id)
        assert out.status is Status.AWAITING_APPROVAL  # the plan
        out = await self.engine.decide(task.id, approved=True, by="roma")
        return task, out

    def flashed(self) -> list[str]:
        return self.board.read_text().splitlines() if self.board.exists() else []


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path) -> Any:  # noqa: F811
    def make(
        *, hil_port: str | None = PORT, extra: tuple[str, ...] = (), board_steps: bool = True
    ) -> Harness:
        board = tmp_path / "board.log"
        goose = make_fake_goose(tmp_path / "goose")
        repos = Repos(db)
        profile = BoardProfile(board, extra=extra) if board_steps else NoBoard()
        registry = Registry([profile])
        intake = Intake(
            repos,
            SourceLoader(),
            ScratchWorkspaces(tmp_path / "workspaces"),
            registry,
            toolchain_check=toolchain_ok,
        )
        executor = LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1)
        runner = LocalCheckRunner(default_timeout_s=120, kill_grace_s=1)
        stages = Wired(
            real={
                "plan": PlanStage(repos, intake, executor, registry),
                "build": BuildStage(repos, intake, executor, max_fix_attempts=3, checks=runner),
                "verify": VerifyStage(
                    repos,
                    intake,
                    checks=runner,
                    hil_port=hil_port,
                    workspace_root=tmp_path / "kept",
                ),
                "fix": FixStage(repos, intake, executor, max_fix_attempts=3),
            }
        )
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=3)
        return Harness(db, engine, goose, board)

    return make


def built(*, board_ok: bool = True) -> dict[str, Any]:
    turn = build_turn()
    if board_ok:
        turn["write"]["hil_ok"] = "1"
    return turn


async def test_nothing_is_flashed_before_approval_then_it_is(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), built())

    task, out = await h.until_flash_approval()

    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None and out.interaction.kind is InteractionKind.HIL_FLASH
    plan = out.interaction.context or ""
    assert plan.startswith("flash plan ") and PORT in plan
    assert "- app.py (" in plan and "sha256 " in plan and "missing.bin" not in plan
    assert "board tests:" in plan and "never touched" in plan
    assert h.flashed() == []  # the board is untouched while the human decides
    run = await h.repos.runs.get(out.run_id)
    assert not [c for c in run.checks if c.kind is CheckKind.HIL]

    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    assert h.flashed() == [f"{PORT} return a + b"]
    run = await h.repos.runs.get(out.run_id)
    hil = [(c.name, c.passed) for c in run.checks if c.kind is CheckKind.HIL]
    assert hil == [("flash", True), ("board tests", True)]
    # back from the answer on an unchanged tree, VERIFY did not run its checks a second time
    # (BUILD records its own compile/unit results; integration and static are VERIFY's alone)
    names = [c.name for c in run.checks]
    assert names.count("integration") == names.count("static") == 1
    assert run.verified_tree is not None


async def test_rejecting_the_flash_finishes_without_the_board(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), built())
    task, _ = await h.until_flash_approval()

    out = await h.engine.decide(task.id, approved=False, by="roma", comment="board busy")

    assert out.status is Status.COMPLETED
    assert h.flashed() == []
    run = await h.repos.runs.get(out.run_id)
    assert not [c for c in run.checks if c.kind is CheckKind.HIL]


async def test_a_fix_that_changes_the_firmware_asks_again(make_harness: Any) -> None:
    h: Harness = make_harness()
    fixed_app = "def add(a, b):\n    return b + a\n"
    h.goose.set_turns(
        plan_turn(),
        built(board_ok=False),
        propose(files=["app.py", "hil_ok"]),
        apply(write={"app.py": fixed_app, "hil_ok": "1"}),
    )
    task, first = await h.until_flash_approval()

    out = await h.engine.decide(task.id, approved=True, by="roma")  # board tests fail -> FIX

    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None and out.interaction.kind is InteractionKind.HIL_FLASH
    assert first.interaction is not None
    assert out.interaction.context != first.interaction.context  # new firmware, new plan
    assert h.flashed() == [f"{PORT} return a + b"]  # only the approved image so far

    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    assert h.flashed() == [f"{PORT} return a + b", f"{PORT} return b + a"]
    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 1
    assert [c.passed for c in run.checks if c.name == "board tests"] == [False, True]
    # the fix changed the tree, so VERIFY ran its checks again before the second flash
    names = [c.name for c in run.checks]
    assert names.count("integration") == names.count("static") == 2


async def test_efuse_and_secure_boot_commands_are_refused(make_harness: Any) -> None:
    h: Harness = make_harness(extra=("espefuse.py", "burn_efuse"))
    h.goose.set_turns(plan_turn(), built())

    _, out = await h.until_flash_approval()

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None and "touches eFuses" in run.error
    assert h.flashed() == []


async def test_without_hil_there_is_no_flash_approval(make_harness: Any) -> None:
    h: Harness = make_harness(hil_port=None)
    h.goose.set_turns(plan_turn(), built())

    _, out = await h.until_flash_approval()

    assert out.status is Status.COMPLETED
    assert h.flashed() == []


async def test_hil_on_but_a_stack_without_board_steps_just_verifies(make_harness: Any) -> None:
    h: Harness = make_harness(board_steps=False)
    h.goose.set_turns(plan_turn(), built())

    _, out = await h.until_flash_approval()

    assert out.status is Status.COMPLETED  # no flash plan, so nothing to approve
    run = await h.repos.runs.get(out.run_id)
    assert run.artifacts == [] and not [c for c in run.checks if c.kind is CheckKind.HIL]
