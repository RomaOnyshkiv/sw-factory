"""VERIFY + FIX loop end to end: real Engine + Mongo + PLAN/BUILD/VERIFY/FIX, fake goose.

The ``toy`` stack's checks are tiny scripts the fake goose writes: ``app.py`` must exist (build),
``unit_check.py`` / ``integ_check.py`` exit 0 or 1, and the static check parses ``app.py``.
``tests/test_app.py`` is never run; it exists so the test guard has tests to protect.
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.domain.models import (
    Destination,
    InteractionKind,
    Source,
    Stage,
    StageOutcome,
    Status,
    Task,
)
from fab.engine.checkpointer import create_checkpointer
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine, RunOutcome
from fab.engine.nodes.build import BuildStage
from fab.engine.nodes.fix import FixStage
from fab.engine.nodes.intake import Intake
from fab.engine.nodes.plan import PlanStage
from fab.engine.nodes.verify import VerifyStage
from fab.engine.results import (
    Done,
    NeedInput,
    NeedScopeApproval,
    StageContext,
    StageFailed,
    VerifyReport,
)
from fab.engine.workspace import ScratchWorkspaces
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.sources import SourceLoader
from fab.stacks.base import CheckSpec, DoctorReport, StackProfile
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.fixtures.stages import ScriptedStages

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
PY = sys.executable

TESTS = "def test_add():\n    assert True\n\n\ndef test_sub():\n    assert True\n"
SKIPPED_TESTS = "import pytest\n\n\n@pytest.mark.skip\n" + TESTS


class ToyProfile:
    id = "toy"
    noise = ("out/**",)  # the toy stack's build outputs
    toolchain: tuple[str, ...] = ()

    def detect(self, workspace: Path) -> bool:
        return False

    def checks(self, workspace: Path) -> list[CheckSpec]:
        exists = "import pathlib, sys; sys.exit(not pathlib.Path('app.py').is_file())"
        return [
            CheckSpec(
                name="static", kind=CheckKind.STATIC, command=(PY, "-m", "py_compile", "app.py")
            ),
            CheckSpec(name="compile", kind=CheckKind.BUILD, command=(PY, "-c", exists)),
            CheckSpec(name="hil", kind=CheckKind.HIL, command=(PY, "-c", "raise SystemExit(1)")),
            CheckSpec(
                name="integration", kind=CheckKind.INTEGRATION, command=(PY, "integ_check.py")
            ),
            CheckSpec(name="unit", kind=CheckKind.UNIT, command=(PY, "unit_check.py")),
        ]  # deliberately out of order: VERIFY sorts them

    def prompt_context(self) -> str:
        return "toy stack rules"

    def artifacts(self, workspace: Path) -> list[Path]:
        return [workspace / "app.py", workspace / "dist" / "missing.bin"]  # "firmware" (T29)


def script(passing: bool, what: str) -> str:
    if passing:
        return f"print('ok: {what}')\n"
    return f"print('FAIL: {what} returned 6, expected 5')\nraise SystemExit(1)\n"


# --- fake goose turns ---------------------------------------------------------------------------


def plan_turn() -> dict[str, Any]:
    return {
        "write": {
            "SPEC.md": "# Spec\n\nStack: toy\n",
            "tasks/plan.md": "# Plan\n",
            "tasks/todo.md": "- [ ] T1: add()\n",
            ".fab/stage_done.json": {"stage": "plan", "summary": "planned", "stack": "toy"},
        }
    }


def build_turn(
    *, integ: bool = True, unit: bool = True, delete: list[str] | None = None, **expect: Any
) -> dict[str, Any]:
    write = {
        "app.py": "def add(a, b):\n    return a + b\n",
        "unit_check.py": script(unit, "unit add"),
        "integ_check.py": script(integ, "integration add"),
        "tests/test_app.py": TESTS,
        ".fab/stage_done.json": {"stage": "build", "summary": "built"},
    }
    turn: dict[str, Any] = {"write": write, "delete": delete or []}
    if expect:
        turn["expect"] = expect
    return turn


def propose(in_scope: bool = True, files: list[str] | None = None, **expect: Any) -> dict[str, Any]:
    files = files or ["app.py", "integ_check.py", "tests/"]
    signal = {"in_scope": in_scope, "files": files, "reason": "add() is off by one"}
    if not in_scope:
        signal = {
            "in_scope": False,
            "files": ["pyproject.toml", "./integ_check.py"],
            "reason": "needs numpy",
        }
    turn: dict[str, Any] = {"write": {".fab/fix_proposal.json": signal}}
    if expect:
        turn["expect"] = expect
    return turn


def apply(
    *, integ: bool = True, write: dict[str, Any] | None = None, delete: list[str] | None = None,
    **expect: Any,
) -> dict[str, Any]:  # fmt: skip
    files = {
        "integ_check.py": script(integ, "integration add"),
        ".fab/stage_done.json": {"stage": "fix", "summary": "fixed add()"},
        **(write or {}),
    }
    turn: dict[str, Any] = {"write": files, "delete": delete or []}
    if expect:
        turn["expect"] = expect
    return turn


def fix_done(**expect: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {"write": {".fab/stage_done.json": {"stage": "fix", "summary": "x"}}}
    if expect:
        turn["expect"] = expect
    return turn


def ask(question: str, **expect: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {"write": {".fab/questions.json": {"questions": [question]}}}
    if expect:
        turn["expect"] = expect
    return turn


def toolchain_ok(profile: StackProfile) -> DoctorReport:
    return DoctorReport(profile.id, profile.toolchain, ())


# --- harness ------------------------------------------------------------------------------------


@dataclass
class Wired(ScriptedStages):
    """Real PLAN/BUILD/VERIFY/FIX, scripted DELIVER."""

    real: dict[str, Any] | None = None

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["plan"].append(ctx)
        return await self._real("plan", ctx)

    async def build(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["build"].append(ctx)
        return await self._real("build", ctx)

    async def verify(self, ctx: StageContext) -> VerifyReport:
        self.calls["verify"].append(ctx)
        return await self._real("verify", ctx)

    async def fix(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        self.calls["fix"].append(ctx)
        return await self._real("fix", ctx)

    async def _real(self, stage: str, ctx: StageContext) -> Any:
        assert self.real is not None
        return await self.real[stage](ctx)


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@dataclass
class Harness:
    workspace_root: Path
    db: Db
    engine: Engine
    stages: Wired
    fix: FixStage
    goose: FakeGoose

    @property
    def repos(self) -> Repos:
        return Repos(self.db)

    async def run(self) -> tuple[Task, RunOutcome]:
        """Plan, approve, and drive the run until it waits or ends."""
        task = Task.new(
            source=Source.prompt("Add an add() function"),
            destination=Destination.local("/srv/app"),
            owner="roma",
        )
        await self.repos.tasks.insert(task)
        out = await self.engine.start(task.id)
        assert out.status is Status.AWAITING_APPROVAL, out
        return task, await self.engine.decide(task.id, approved=True, by="roma")

    def prompts(self, stage: str) -> list[str]:
        return [c["prompt"] for c in self.goose.calls() if c["opts"]["name"].endswith(f"-{stage}")]

    def turns(self, stage: str) -> list[dict[str, Any]]:
        return [c for c in self.goose.calls() if c["opts"]["name"].endswith(f"-{stage}")]


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path) -> Any:
    def make(*, max_fix_attempts: int = 3) -> Harness:
        goose = make_fake_goose(tmp_path / "goose")
        repos = Repos(db)
        registry = Registry([ToyProfile()])
        intake = Intake(
            repos,
            SourceLoader(),
            ScratchWorkspaces(tmp_path / "workspaces"),
            registry,
            toolchain_check=toolchain_ok,
        )
        executor = LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1)
        runner = LocalCheckRunner(default_timeout_s=120, kill_grace_s=1)
        fix = FixStage(repos, intake, executor, max_fix_attempts=max_fix_attempts)
        stages = Wired(
            real={
                "plan": PlanStage(repos, intake, executor, registry),
                "build": BuildStage(
                    repos, intake, executor, max_fix_attempts=max_fix_attempts, checks=runner
                ),
                "verify": VerifyStage(
                    repos, intake, checks=runner, workspace_root=tmp_path / "workspaces"
                ),
                "fix": fix,
            }
        )
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=max_fix_attempts)
        return Harness(tmp_path / "workspaces", db, engine, stages, fix, goose)

    return make


# --- scenarios ----------------------------------------------------------------------------------


async def test_passes_first_time(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn())

    _, out = await h.run()

    assert out.status is Status.COMPLETED
    assert h.stages.calls["fix"] == []
    assert len(h.stages.calls["deliver"]) == 1
    run = await h.repos.runs.get(out.run_id)
    verify = [(c.name, c.kind, c.passed) for c in run.checks[2:]]  # first two: the BUILD gate
    assert verify == [
        ("compile", CheckKind.BUILD, True),
        ("unit", CheckKind.UNIT, True),
        ("integration", CheckKind.INTEGRATION, True),
        ("static", CheckKind.STATIC, True),
    ]  # every check, in CHECK_ORDER; HIL stays off
    assert all(c.duration_s >= 0 and c.command for c in run.checks)
    # the profile's build artifacts are kept outside the workspace, where the API serves them
    [kept] = run.artifacts
    assert kept.name == "app.py" and kept.size > 0 and len(kept.sha256) == 64
    task = await h.repos.tasks.get(run.task_id)
    expected = (h.workspace_root / task.id / f"{run.id}.artifacts" / "app.py").resolve()
    assert Path(kept.path) == expected and expected.is_file()


async def test_build_outputs_made_during_a_fix_are_not_undeclared_changes(
    make_harness: Any,
) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(),
        apply(write={"out/app.o": "object code", "out/deep/app.map": "map"}),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    assert len(h.prompts("fix")) == 2  # propose + apply: no "undeclared files" correction turn


async def test_passes_on_the_second_attempt(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(resume=False, prompt_contains="fix attempt 1 of 3"),
        apply(resume=True, prompt_contains="stays within the approved plan"),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    first, second = h.prompts("fix")
    assert "FAIL: integration add returned 6, expected 5" in first
    assert "### integration: integration (exit 1)" in first
    assert "do not edit anything in this turn" in first.lower()
    assert "toy stack rules" in first
    assert second.startswith("Your proposal stays within the approved plan. Apply it now.")

    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 1
    [proposal] = run.fix_proposals
    assert (proposal.attempt, proposal.in_scope) == (1, True)
    assert proposal.files == ["app.py", "integ_check.py", "tests/"]
    assert not proposal.approved
    history = [(r.stage, r.outcome) for r in run.stage_history]
    assert history[-4:] == [
        (Stage.VERIFY, StageOutcome.FAILED),
        (Stage.FIX, StageOutcome.SUCCEEDED),
        (Stage.VERIFY, StageOutcome.SUCCEEDED),
        (Stage.DELIVER, StageOutcome.SUCCEEDED),
    ]


@pytest.mark.parametrize("budget", [3, 5])
async def test_budget_exhausted_fails_without_delivering(make_harness: Any, budget: int) -> None:
    h: Harness = make_harness(max_fix_attempts=budget)
    turns = [plan_turn(), build_turn(integ=False)]
    for attempt in range(1, budget + 1):
        turns += [propose(prompt_contains=f"fix attempt {attempt} of {budget}"), apply(integ=False)]
    h.goose.set_turns(*turns)

    _, out = await h.run()

    assert out.status is Status.FAILED
    assert h.stages.calls["deliver"] == []
    assert len(h.stages.calls["verify"]) == budget + 1
    assert [c.fix_attempt for c in h.stages.calls["fix"]] == list(range(1, budget + 1))
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None
    assert run.error.startswith(f"verification still failing after {budget} fix attempts")
    assert "FAIL: integration add" in run.error
    assert h.prompts("fix")[2].startswith(f"Verification FAILED again (fix attempt 2 of {budget})")
    assert len(run.fix_proposals) == budget


async def test_scope_expansion_denied_fails_the_run(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(integ=False), propose(in_scope=False))

    task, out = await h.run()

    assert out.status is Status.AWAITING_APPROVAL
    it = out.interaction
    assert it is not None and it.kind is InteractionKind.SCOPE_EXPANSION and it.stage is Stage.FIX
    context = it.context or ""
    assert "outside the approved plan" in context
    assert "Reason: needs numpy" in context and "- pyproject.toml" in context
    assert "FAIL: integration add" in context

    out = await h.engine.decide(task.id, approved=False, by="roma", comment="no new dependencies")

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error == "scope expansion denied: no new dependencies"
    assert len(h.turns("fix")) == 1  # nothing applied
    assert not run.fix_proposals[0].approved


async def test_scope_expansion_approved_applies_the_fix(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(in_scope=False),
        apply(resume=True, prompt_contains="The human APPROVED your proposal"),
    )

    task, out = await h.run()
    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    [proposal] = run.fix_proposals
    assert proposal.approved and not proposal.in_scope


async def test_deleted_test_counts_as_a_failure(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(),
        apply(delete=["tests/test_app.py"]),  # checks pass now, but a test file is gone
        propose(prompt_contains="`tests/test_app.py` was deleted (it had 2 tests)"),
        apply(write={"tests/test_app.py": TESTS}),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 2
    second_verify = run.checks[6:10]
    assert all(c.passed for c in second_verify)  # every check passed; the guard failed it


async def test_newly_skipped_test_counts_as_a_failure(make_harness: Any) -> None:
    h: Harness = make_harness(max_fix_attempts=1)
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(),
        apply(write={"tests/test_app.py": SKIPPED_TESTS}),
    )

    _, out = await h.run()

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None
    assert "`tests/test_app.py` gained 1 skip marker" in run.error


async def test_deleted_test_in_a_build_fix_turn_is_caught(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(unit=False),
        build_turn(delete=["tests/test_app.py"]),  # unit passes now, but a test file is gone
        build_turn(prompt_contains="`tests/test_app.py` was deleted"),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 2  # unit failure + guard failure, both in BUILD


async def test_question_during_fix_then_continue(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        ask("Is 6 the right answer?"),
        propose(resume=True, prompt_contains="No, 5"),
        apply(),
    )

    task, out = await h.run()
    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None and out.interaction.stage is Stage.FIX

    out = await h.engine.answer(task.id, "No, 5", by="roma")

    assert out.status is Status.COMPLETED
    assert h.stages.calls["fix"][-1].answer == "No, 5"
    assert h.stages.calls["fix"][-1].fix_attempt == 1


async def test_done_without_proposal_gets_one_correction(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        fix_done(),
        propose(prompt_contains="You finished without a fix proposal"),
        apply(),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED


async def test_done_twice_without_proposal_fails(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(integ=False), fix_done(), fix_done())

    _, out = await h.run()

    run = await h.repos.runs.get(out.run_id)
    assert run.error == "fix failed: goose finished fix attempt 1 twice without a fix_proposal.json"


async def test_endless_proposals_are_cut_off(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(integ=False), *[propose() for _ in range(6)])

    _, out = await h.run()

    run = await h.repos.runs.get(out.run_id)
    assert run.error == "fix failed: fix attempt 1 did not finish within 6 goose turns"


async def test_second_out_of_scope_proposal_needs_its_own_approval(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(in_scope=False),
        propose(in_scope=False, prompt_contains="APPROVED"),  # wants even more while applying
        apply(prompt_contains="APPROVED"),
    )

    task, out = await h.run()
    out = await h.engine.decide(task.id, approved=True, by="roma")
    assert out.status is Status.AWAITING_APPROVAL  # asked again for the new proposal
    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    assert [p.approved for p in run.fix_proposals] == [True, True]


# --- FIX entry conditions, called directly ------------------------------------------------------


async def test_fix_without_a_failed_verify_is_refused(make_harness: Any) -> None:
    h: Harness = make_harness()
    with pytest.raises(StageFailed, match="without a failed verification"):
        await h.fix(StageContext(task_id="t_x", run_id="r_x"))


async def test_pending_proposal_is_asked_again_not_applied(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(integ=False), propose(in_scope=False))
    task, out = await h.run()
    assert out.status is Status.AWAITING_APPROVAL

    long_report = "x" * 5000
    ctx = StageContext(task_id=task.id, run_id=out.run_id, fix_attempt=1, verify_report=long_report)
    result = await h.fix(ctx)  # e.g. a re-run before the human answered

    assert isinstance(result, NeedScopeApproval)
    assert "Reason: needs numpy" in result.proposal
    assert result.proposal.endswith("x" * 10 + "\n…")  # long reports are cut for the human
    assert len(h.turns("fix")) == 1


# --- file check: every changed file needs an accepted proposal ---------------------------------


async def test_undeclared_change_is_reverted(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(files=["integ_check.py"]),
        apply(write={"README.md": "# docs\n", "lib/__pycache__/x.pyc": "noise"}),
        fix_done(prompt_contains="not in your accepted proposal") | {"delete": ["README.md"]},
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    prompt = h.prompts("fix")[-1]
    assert "- `README.md`" in prompt
    assert "pyc" not in prompt and "app.py" not in prompt  # noise and unchanged files ignored
    run = await h.repos.runs.get(out.run_id)
    assert set(run.fix_trees) == {"1"}


async def test_undeclared_change_can_be_proposed_in_scope(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(files=["./integ_check.py"]),
        apply(write={"docs/usage.md": "use add()\n"}),
        propose(files=["docs/"], prompt_contains="- `docs/usage.md`"),
        fix_done(prompt_contains="Apply it now"),
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    run = await h.repos.runs.get(out.run_id)
    assert [p.files for p in run.fix_proposals] == [["./integ_check.py"], ["docs/"]]


async def test_undeclared_out_of_scope_change_needs_the_human(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        propose(files=["integ_check.py"]),
        apply(write={"pyproject.toml": "[project]\n"}),
        propose(in_scope=False, prompt_contains="- `pyproject.toml`"),
    )

    task, out = await h.run()
    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None
    assert out.interaction.kind is InteractionKind.SCOPE_EXPANSION

    out = await h.engine.decide(task.id, approved=False, by="roma")

    assert out.status is Status.FAILED


async def test_edits_made_while_proposing_are_checked_too(make_harness: Any) -> None:
    h: Harness = make_harness()
    sneaky = propose(files=["integ_check.py"])
    sneaky["write"]["secret_feature.py"] = "x = 1\n"  # edited before any proposal was accepted
    h.goose.set_turns(
        plan_turn(),
        build_turn(integ=False),
        sneaky,
        apply(),
        fix_done(prompt_contains="- `secret_feature.py`") | {"delete": ["secret_feature.py"]},
    )

    _, out = await h.run()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error


async def test_lost_git_metadata_fails_the_fix_clearly(make_harness: Any, tmp_path: Path) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(integ=False), propose(in_scope=False), apply())
    task, out = await h.run()
    assert out.status is Status.AWAITING_APPROVAL
    run = await h.repos.runs.get(out.run_id)
    assert run.workspace_path is not None
    shutil.rmtree(Path(run.workspace_path) / ".git")

    ctx = StageContext(task_id=task.id, run_id=out.run_id, fix_attempt=2, verify_report="r")
    with pytest.raises(StageFailed, match="cannot track the fix's changes"):
        await h.fix(ctx)  # a new attempt cannot take its starting snapshot

    out = await h.engine.decide(task.id, approved=True, by="roma")  # apply, then the file check
    error = (await h.repos.runs.get(out.run_id)).error
    assert error is not None and error.startswith("fix failed: cannot track the fix's changes")
