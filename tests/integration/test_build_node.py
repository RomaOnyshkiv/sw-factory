"""BUILD stage end to end: real Engine + Mongo + PLAN/BUILD stages, fake goose, real checks.

The ``toy`` stack keeps the checks deterministic and fast: its build check needs ``app.py`` and
its unit check runs ``unit_check.py``, which the fake goose writes to pass or fail. One scenario
at the end uses the real python profile (uv + pytest).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.domain.models import Destination, InteractionKind, Source, Stage, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine, RunOutcome
from fab.engine.nodes.build import BuildStage
from fab.engine.nodes.intake import Intake
from fab.engine.nodes.plan import PlanStage
from fab.engine.results import Done, NeedInput, StageContext, StageFailed, VerifyReport
from fab.engine.workspace import ScratchWorkspaces, run_dir
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.sources import SourceLoader
from fab.stacks.base import CheckSpec, DoctorReport, StackProfile, doctor
from fab.stacks.python import PythonProfile
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.fixtures.stages import ScriptedStages

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "python"

PLAN_FILES = {
    "SPEC.md": "# Spec\n\nStack: toy\n",
    "tasks/plan.md": "# Plan\n\nOne module.\n",
    "tasks/todo.md": "- [ ] T1: add()\n",
}


class ToyProfile:
    """build = ``app.py`` exists; unit = ``unit_check.py`` exits 0; integration always fails."""

    id = "toy"
    toolchain: tuple[str, ...] = ()

    def __init__(self, *, with_unit: bool = True) -> None:
        self.with_unit = with_unit

    def detect(self, workspace: Path) -> bool:
        return False

    def checks(self, workspace: Path) -> list[CheckSpec]:
        py = sys.executable
        specs = [
            CheckSpec(
                name="compile",
                kind=CheckKind.BUILD,
                command=(
                    py,
                    "-c",
                    "import pathlib, sys; sys.exit(not pathlib.Path('app.py').is_file())",
                ),
            ),
            CheckSpec(name="unit", kind=CheckKind.UNIT, command=(py, "unit_check.py")),
            CheckSpec(
                name="integration",
                kind=CheckKind.INTEGRATION,
                command=(py, "-c", "raise SystemExit(1)"),
            ),
        ]
        return [s for s in specs if self.with_unit or s.kind is not CheckKind.UNIT]

    def prompt_context(self) -> str:
        return "toy stack rules"


# --- fake goose turns ---------------------------------------------------------------------------


def plan_turn(stack: str = "toy") -> dict[str, Any]:
    signal = {"stage": "plan", "summary": "planned", "stack": stack}
    return {"write": {**PLAN_FILES, ".fab/stage_done.json": signal}}


def unit_check(passing: bool) -> str:
    if passing:
        return "print('ok: add(2, 3) == 5')\n"
    return "print('FAIL: expected 5, got 6')\nraise SystemExit(1)\n"


def build_turn(
    *, passing: bool = True, app: bool = True, summary: str = "T1 done", **expect: Any
) -> dict[str, Any]:
    write: dict[str, Any] = {
        "unit_check.py": unit_check(passing),
        ".fab/stage_done.json": {"stage": "build", "summary": summary},
    }
    if app:
        write["app.py"] = "def add(a, b):\n    return a + b\n"
    turn: dict[str, Any] = {"write": write}
    if expect:
        turn["expect"] = expect
    return turn


def ask(*questions: str, **expect: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {"write": {".fab/questions.json": {"questions": list(questions)}}}
    if expect:
        turn["expect"] = expect
    return turn


def toolchain_ok(profile: StackProfile) -> DoctorReport:
    return DoctorReport(profile.id, profile.toolchain, ())


# --- harness ------------------------------------------------------------------------------------


@dataclass
class Wired(ScriptedStages):
    """Real PLAN and BUILD stages, scripted VERIFY/FIX/DELIVER."""

    real_plan: Any = None
    real_build: Any = None
    build_outcomes: list[Done | NeedInput] = field(default_factory=list)

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["plan"].append(ctx)
        result: Done | NeedInput = await self.real_plan(ctx)
        return result

    async def build(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["build"].append(ctx)
        result: Done | NeedInput = await self.real_build(ctx)
        self.build_outcomes.append(result)
        return result


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@dataclass
class Harness:
    db: Db
    engine: Engine
    stages: Wired
    build: BuildStage
    goose: FakeGoose
    root: Path

    @property
    def repos(self) -> Repos:
        return Repos(self.db)

    async def new_task(self, stack: str | None = None) -> Task:
        task = Task.new(
            source=Source.prompt("Add an add() function"),
            destination=Destination.local("/srv/app"),
            owner="roma",
            stack=stack,
        )
        await self.repos.tasks.insert(task)
        return task

    async def approved(self, stack: str | None = None) -> tuple[Task, RunOutcome]:
        """A task whose plan was written and approved, so BUILD has already run once."""
        task = await self.new_task(stack)
        out = await self.engine.start(task.id)
        assert out.status is Status.AWAITING_APPROVAL, out
        return task, await self.engine.decide(task.id, approved=True, by="roma")

    def build_calls(self) -> list[dict[str, Any]]:
        return self.goose.calls()[1:]  # turn 0 is the plan


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path) -> Any:
    def make(
        *,
        max_fix_attempts: int = 3,
        profiles: list[StackProfile] | None = None,
        verify: list[VerifyReport] | None = None,
        toolchain: Any = toolchain_ok,
    ) -> Harness:
        root = tmp_path / "workspaces"
        goose = make_fake_goose(tmp_path / "goose")
        repos = Repos(db)
        registry = Registry(profiles or [ToyProfile(), PythonProfile()])
        intake = Intake(
            repos, SourceLoader(), ScratchWorkspaces(root), registry, toolchain_check=toolchain
        )
        executor = LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1)
        build = BuildStage(
            repos,
            intake,
            executor,
            max_fix_attempts=max_fix_attempts,
            checks=LocalCheckRunner(default_timeout_s=600, kill_grace_s=1),
        )
        stages = Wired(real_plan=PlanStage(repos, intake, executor, registry), real_build=build)
        if verify is not None:
            stages.verify_results = verify
        stages.fix_results = [Done("fixed")] * 5
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=max_fix_attempts)
        return Harness(db, engine, stages, build, goose, root)

    return make


# --- scenarios ----------------------------------------------------------------------------------


async def test_green_build_goes_to_verify_and_completes(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), build_turn(resume=False, prompt_contains="build stage"))

    task, out = await h.approved()

    assert out.status is Status.COMPLETED
    assert len(h.stages.calls["verify"]) == 1
    [call] = h.build_calls()
    assert call["opts"]["name"] == f"fab-{out.run_id}-build"
    assert call["cwd"] == str(run_dir(h.root, task.id, out.run_id))
    prompt = call["prompt"]
    assert "# Stack: toy" in prompt and "toy stack rules" in prompt
    assert "tasks/todo.md" in prompt and "Do not commit, push" in prompt
    assert "fab protocol (mandatory)" in prompt

    run = await h.repos.runs.get(out.run_id)
    assert [(c.name, c.kind, c.passed) for c in run.checks] == [
        ("compile", CheckKind.BUILD, True),
        ("unit", CheckKind.UNIT, True),
    ]  # integration belongs to VERIFY, not the gate
    assert "ok: add(2, 3) == 5" in run.checks[1].log_tail
    assert run.fix_attempts == 0
    assert run.goose_sessions == [f"fab-{out.run_id}-plan", f"fab-{out.run_id}-build"]
    build = next(r for r in run.stage_history if r.stage is Stage.BUILD)
    assert build.outcome.value == "succeeded"
    [result] = h.stages.build_outcomes
    assert isinstance(result, Done)
    assert result.summary == "T1 done\n\nGate passed: compile, unit"


async def test_failing_unit_tests_are_fixed_in_the_same_session(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(passing=False),
        build_turn(resume=True, prompt_contains="fix attempt 1 of 3"),
    )

    _, out = await h.approved()

    assert out.status is Status.COMPLETED
    fix_prompt = h.build_calls()[1]["prompt"]
    assert "FAIL: expected 5, got 6" in fix_prompt
    assert "### unit: unit (exit 1)" in fix_prompt
    assert "Never delete, skip or weaken a test" in fix_prompt
    assert "# Role" not in fix_prompt  # resumed session: no full brief again
    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 1
    assert [(c.name, c.passed) for c in run.checks] == [
        ("compile", True),
        ("unit", False),
        ("compile", True),
        ("unit", True),
    ]
    assert len(h.stages.calls["build"]) == 1  # the retry loop stays inside one BUILD node


async def test_failed_build_check_skips_unit_tests(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(), build_turn(app=False), build_turn(prompt_contains="### build: compile")
    )

    _, out = await h.approved()

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    assert [(c.name, c.passed) for c in run.checks] == [
        ("compile", False),
        ("compile", True),
        ("unit", True),
    ]


@pytest.mark.parametrize("budget", [3, 1])
async def test_budget_exhausted_fails_the_run_before_verify(make_harness: Any, budget: int) -> None:
    h: Harness = make_harness(max_fix_attempts=budget)
    h.goose.set_turns(plan_turn(), *[build_turn(passing=False) for _ in range(budget + 1)])

    _, out = await h.approved()

    assert out.status is Status.FAILED
    assert h.stages.calls["verify"] == []
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None
    assert run.error.startswith(
        f"build failed: unit tests still failing after {budget} fix attempts"
    )
    assert "FAIL: expected 5, got 6" in run.error
    assert len(h.build_calls()) == budget + 1
    assert h.build_calls()[-1]["prompt"].count(f"fix attempt {budget} of {budget}") == 1
    build = next(r for r in run.stage_history if r.stage is Stage.BUILD)
    assert build.outcome.value == "failed"


async def test_question_mid_build_resumes_the_session(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        ask("Should add() accept floats?"),
        build_turn(resume=True, prompt_contains="Yes, floats too"),
    )

    task, out = await h.approved()

    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None
    assert out.interaction.kind is InteractionKind.CLARIFICATION
    assert out.interaction.stage is Stage.BUILD
    assert out.interaction.questions == ["Should add() accept floats?"]
    assert (await h.repos.runs.get(out.run_id)).checks == []  # no gate on a question

    out = await h.engine.answer(task.id, "Yes, floats too", by="roma")

    assert out.status is Status.COMPLETED
    assert h.stages.calls["build"][1].answer == "Yes, floats too"
    answer_prompt = h.build_calls()[1]["prompt"]
    assert answer_prompt.startswith("The human answered your questions")


async def test_question_during_a_fix_turn_then_checks_run_again(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        build_turn(passing=False),
        ask("The test expects 6; is that right?", prompt_contains="fix attempt 1 of 3"),
        build_turn(resume=True, prompt_contains="No, 5 is right"),
    )

    task, out = await h.approved()
    assert out.status is Status.AWAITING_INPUT

    out = await h.engine.answer(task.id, "No, 5 is right", by="roma")

    assert out.status is Status.COMPLETED
    run = await h.repos.runs.get(out.run_id)
    assert run.fix_attempts == 1  # the answer turn is not another fix attempt
    assert [c.passed for c in run.checks] == [True, False, True, True]


async def test_build_and_verify_share_the_fix_budget(make_harness: Any) -> None:
    failing = VerifyReport(False, "integration failed")
    h: Harness = make_harness(verify=[failing, failing])
    h.goose.set_turns(
        plan_turn(), build_turn(passing=False), build_turn(passing=False), build_turn()
    )

    _, out = await h.approved()

    # BUILD used 2 of 3 attempts; VERIFY's first failure takes the 3rd, the second exhausts it.
    assert out.status is Status.FAILED
    assert len(h.stages.calls["verify"]) == 2
    assert len(h.stages.calls["fix"]) == 1
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None and "after 3 fix attempts" in run.error


async def test_goose_failure_fails_the_build(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(), {"exit_code": 3})

    _, out = await h.approved()

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None and run.error.startswith("build failed: goose failed")
    assert run.checks == []


async def test_missing_toolchain_fails_before_goose_builds(make_harness: Any) -> None:
    calls: list[str] = []

    def toolchain(profile: StackProfile) -> DoctorReport:
        calls.append(profile.id)
        ok = len(calls) == 1  # present while planning, gone by the time BUILD starts
        return DoctorReport(profile.id, (), () if ok else ("toy-cc",))

    h: Harness = make_harness(toolchain=toolchain)
    h.goose.set_turns(plan_turn())

    _, out = await h.approved()

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error == (
        "build failed: stack 'toy' needs toy-cc, which is not installed; see `fab --doctor`"
    )
    assert h.build_calls() == []


# --- preconditions, called directly -------------------------------------------------------------


async def test_profile_without_unit_check_is_rejected(make_harness: Any) -> None:
    h: Harness = make_harness(profiles=[ToyProfile(with_unit=False)])
    h.goose.set_turns(plan_turn(), build_turn())

    _, out = await h.approved()

    run = await h.repos.runs.get(out.run_id)
    assert run.error == "build failed: stack 'toy' defines no unit check for this workspace"


async def test_build_needs_a_workspace_and_a_stack(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn())
    task = await h.new_task()
    out = await h.engine.start(task.id)
    ctx = StageContext(task_id=task.id, run_id=out.run_id)

    await h.repos.tasks.update(task.id, stack=None)
    with pytest.raises(StageFailed, match="the task has no stack"):
        await h.build(ctx)

    await h.repos.tasks.update(task.id, stack="toy")
    workspace = run_dir(h.root, task.id, out.run_id)
    await h.repos.runs.update(out.run_id, workspace_path=None)
    with pytest.raises(StageFailed, match="the run has no workspace"):
        await h.build(ctx)

    gone = workspace.parent / "gone"
    await h.repos.runs.update(out.run_id, workspace_path=gone)
    with pytest.raises(StageFailed, match="no longer exists"):
        await h.build(ctx)


async def test_rerun_after_crash_continues_the_session(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(), build_turn(resume=True, prompt_contains="The build was interrupted")
    )
    task = await h.new_task()
    out = await h.engine.start(task.id)
    await h.repos.runs.add_goose_session(out.run_id, f"fab-{out.run_id}-build")

    result = await h.build(StageContext(task_id=task.id, run_id=out.run_id))

    assert isinstance(result, Done)


# --- real python toolchain ----------------------------------------------------------------------


def _sample_files(name: str) -> dict[str, str]:
    root = SAMPLES / name
    return {
        str(p.relative_to(root)): p.read_text()
        for p in root.rglob("*")
        if p.is_file()
        and not {".venv", "__pycache__", ".pytest_cache"} & set(p.parts)
        and p.name != "uv.lock"
    }


@pytest.mark.stack_python
@pytest.mark.skipif(not doctor(PythonProfile()).ok, reason="python toolchain (uv) not installed")
async def test_python_project_gate_with_real_uv(make_harness: Any) -> None:
    h: Harness = make_harness()
    done = {".fab/stage_done.json": {"stage": "build", "summary": "add() done"}}
    h.goose.set_turns(
        plan_turn(stack="python"),
        {"write": {**_sample_files("failing"), **done}},
        {"write": {**_sample_files("passing"), **done}, "expect": {"resume": True}},
    )

    _, out = await h.approved()

    assert out.status is Status.COMPLETED, (await h.repos.runs.get(out.run_id)).error
    run = await h.repos.runs.get(out.run_id)
    assert [(c.kind, c.passed) for c in run.checks] == [
        (CheckKind.BUILD, True),
        (CheckKind.UNIT, False),
        (CheckKind.BUILD, True),
        (CheckKind.UNIT, True),
    ]
    assert "assert 5 == 6" in h.build_calls()[1]["prompt"]
