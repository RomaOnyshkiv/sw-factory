"""PLAN stage end to end: real Engine + Mongo + LocalGooseExecutor, with the fake goose."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.models import Destination, InteractionKind, Run, Source, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine
from fab.engine.nodes.intake import Intake
from fab.engine.nodes.plan import PlanStage
from fab.engine.results import Done, NeedInput, StageContext
from fab.engine.workspace import ScratchWorkspaces, Workspace, run_dir
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.sources import SourceLoader
from fab.stacks.base import DoctorReport, StackProfile
from fab.stacks.python import PythonProfile
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.fixtures.stages import ScriptedStages
from tests.unit.test_stacks_registry import DummyProfile

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
SAMPLES = Path(__file__).parents[1] / "fixtures" / "sample_projects" / "python"

SPEC = "# Spec\n\nStack: python\n"
PLAN = "# Plan\n\nOne module.\n"
TODO = "- [ ] T1: add CSV export\n  - Verify: pytest\n"
PLAN_FILES = {"SPEC.md": SPEC, "tasks/plan.md": PLAN, "tasks/todo.md": TODO}


def done(stack: str | None = "python", summary: str = "3 docs written") -> dict[str, Any]:
    signal: dict[str, Any] = {"stage": "plan", "summary": summary}
    if stack is not None:
        signal["stack"] = stack
    return {".fab/stage_done.json": signal}


def plan_turn(stack: str | None = "python", **expect: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {"write": {**PLAN_FILES, **done(stack)}}
    if expect:
        turn["expect"] = expect
    return turn


def ask(*questions: str) -> dict[str, Any]:
    return {"write": {".fab/questions.json": {"questions": list(questions)}}}


def toolchain_ok(profile: StackProfile) -> DoctorReport:
    return DoctorReport(profile.id, profile.toolchain, ())


def toolchain_missing(profile: StackProfile) -> DoctorReport:
    return DoctorReport(profile.id, (), profile.toolchain)


@dataclass
class PlanWired(ScriptedStages):
    """Real PLAN stage, scripted BUILD/VERIFY/FIX/DELIVER."""

    real_plan: Any = None
    plan_outcomes: list[Done | NeedInput] = field(default_factory=list)

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["plan"].append(ctx)
        result: Done | NeedInput = await self.real_plan(ctx)
        self.plan_outcomes.append(result)
        return result


class SampleWorkspaces(ScratchWorkspaces):
    """A workspace that already holds an existing project (stack detection)."""

    def __init__(self, root: Path, sample: Path) -> None:
        super().__init__(root)
        self.sample = sample

    async def prepare(self, task: Task, run: Run, *, title: str) -> Workspace:
        path = run_dir(self.root, task.id, run.id)
        if not path.exists():
            shutil.copytree(self.sample, path)
        return await super().prepare(task, run, title=title)


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@pytest.fixture
def goose(tmp_path: Path) -> FakeGoose:
    return make_fake_goose(tmp_path / "goose")


@dataclass
class Harness:
    db: Db
    engine: Engine
    stages: PlanWired
    goose: FakeGoose
    root: Path

    @property
    def repos(self) -> Repos:
        return Repos(self.db)

    async def new_task(self, source: Source | None = None, stack: str | None = None) -> Task:
        task = Task.new(
            source=source or Source.prompt("Add CSV export to the reports page"),
            destination=Destination.local("/srv/app"),
            owner="roma",
            stack=stack,
        )
        await self.repos.tasks.insert(task)
        return task

    def workspace(self, task: Task, run_id: str) -> Path:
        return run_dir(self.root, task.id, run_id)


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver, goose: FakeGoose, tmp_path: Path) -> Any:
    def build(
        *,
        workspaces: ScratchWorkspaces | None = None,
        toolchain: Any = toolchain_ok,
        registry: Registry | None = None,
    ) -> Harness:
        root = tmp_path / "workspaces"
        repos = Repos(db)
        registry = registry or Registry([PythonProfile(), DummyProfile()])
        intake = Intake(
            repos,
            SourceLoader(),
            workspaces or ScratchWorkspaces(root),
            registry,
            toolchain_check=toolchain,
        )
        executor = LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=30, kill_grace_s=1)
        stages = PlanWired(real_plan=PlanStage(repos, intake, executor, registry))
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=3)
        return Harness(db, engine, stages, goose, root)

    return build


# --- scenarios ----------------------------------------------------------------------------------


async def test_plan_then_approve_builds_and_completes(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(resume=False, prompt_contains="Add CSV export to the reports page"))
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None and out.interaction.kind is InteractionKind.PLAN_APPROVAL
    context = out.interaction.context or ""
    assert context.startswith("Stack: python\n\n3 docs written")
    assert "T1: add CSV export" in context
    assert h.stages.calls["build"] == []  # nothing implemented before approval

    [call] = h.goose.calls()
    prompt = call["prompt"]
    assert "do not implement anything" in prompt
    assert "It must be one of: dummy, python" in prompt
    assert "fab protocol (mandatory)" in prompt
    workspace = h.workspace(task, out.run_id)
    assert call["cwd"] == str(workspace)
    assert call["opts"]["name"] == f"fab-{out.run_id}-plan"

    stored = await h.repos.tasks.get(task.id)
    assert stored.stack == "python" and not stored.stack_forced
    assert stored.source.content_hash is not None
    run = await h.repos.runs.get(out.run_id)
    assert str(run.workspace_path) == str(workspace)
    assert run.goose_sessions == [f"fab-{out.run_id}-plan"]
    assert (workspace / ".fab" / "requirements.md").read_text().startswith("Add CSV export")
    assert (workspace / ".fab" / ".gitignore").read_text().endswith("*\n!stack\n")

    out = await h.engine.decide(task.id, approved=True, by="roma")
    assert out.status is Status.COMPLETED
    assert len(h.stages.calls["build"]) == 1
    assert len(h.goose.calls()) == 1


async def test_clarification_resumes_the_same_goose_session(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        ask("CSV or XLSX?", "Which reports?"),
        plan_turn(resume=True, prompt_contains="CSV only, all reports"),
    )
    task = await h.new_task()

    out = await h.engine.start(task.id)
    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None
    assert out.interaction.questions == ["CSV or XLSX?", "Which reports?"]

    out = await h.engine.answer(task.id, "CSV only, all reports", by="roma")

    assert out.status is Status.AWAITING_APPROVAL, h.goose.calls()
    first, second = h.goose.calls()
    assert first["opts"]["name"] == second["opts"]["name"]
    assert (first["opts"]["resume"], second["opts"]["resume"]) == (False, True)
    assert "The human answered your questions" in second["prompt"]
    assert "Add CSV export" not in second["prompt"]  # resumed: no need to repeat the brief
    ctx = h.stages.calls["plan"][1]
    assert ctx.answer == "CSV only, all reports"


async def test_reject_with_feedback_revises_the_plan(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(),
        plan_turn(resume=True, prompt_contains="use SQLite, not Postgres"),
    )
    task = await h.new_task()
    await h.engine.start(task.id)

    out = await h.engine.decide(
        task.id, approved=False, by="roma", comment="use SQLite, not Postgres"
    )

    assert out.status is Status.AWAITING_APPROVAL
    assert "REJECTED" in h.goose.calls()[1]["prompt"]
    assert h.stages.calls["build"] == []
    out = await h.engine.decide(task.id, approved=True, by="roma")
    assert out.status is Status.COMPLETED
    events = await h.repos.events.list_for_task(task.id)
    assert [e.payload["to"] for e in events if e.type == "status_changed"][:5] == [
        "planning",
        "awaiting_approval",
        "planning",
        "awaiting_approval",
        "building",
    ]


async def test_missing_plan_file_gets_one_corrective_turn(make_harness: Any) -> None:
    h: Harness = make_harness()
    incomplete = {"write": {"SPEC.md": SPEC, "tasks/plan.md": PLAN, **done()}}
    fixed = {
        "expect": {"resume": True, "prompt_contains": "`tasks/todo.md` is missing or empty"},
        "write": {"tasks/todo.md": TODO, **done()},
    }
    h.goose.set_turns(incomplete, fixed)
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.AWAITING_APPROVAL, h.goose.calls()
    assert len(h.goose.calls()) == 2


async def test_plan_still_incomplete_after_correction_fails(make_harness: Any) -> None:
    h: Harness = make_harness()
    empty_todo = {"write": {**PLAN_FILES, "tasks/todo.md": "  \n", **done(stack=None)}}
    h.goose.set_turns(empty_todo, {"write": done(stack=None)})
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None
    assert run.error.startswith("plan failed: the plan is incomplete: `tasks/todo.md`")
    assert "no stack was reported" in run.error


async def test_unsupported_stack_is_corrected(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(
        plan_turn(stack="cobol"),
        {
            "expect": {"prompt_contains": "stack 'cobol' is not supported"},
            "write": done(stack="dummy"),
        },
    )
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.AWAITING_APPROVAL
    assert (await h.repos.tasks.get(task.id)).stack == "dummy"


async def test_questions_during_correction_pause_for_input(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(stack="cobol"), ask("Is COBOL a must?"))
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None and out.interaction.questions == ["Is COBOL a must?"]


async def test_forced_stack_is_kept_and_its_rules_are_in_the_prompt(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns(plan_turn(stack="dummy", prompt_contains="fixed by the human: **python**"))
    task = await h.new_task(stack="python")

    out = await h.engine.start(task.id)

    assert out.interaction is not None
    context = out.interaction.context or ""
    assert context.startswith("Stack: python\n(goose suggested dummy; the forced stack python")
    assert "Python stack rules" in h.goose.calls()[0]["prompt"]
    assert (await h.repos.tasks.get(task.id)).stack == "python"


async def test_existing_project_is_detected_and_used(make_harness: Any, tmp_path: Path) -> None:
    h: Harness = make_harness(
        workspaces=SampleWorkspaces(tmp_path / "workspaces", SAMPLES / "passing")
    )
    h.goose.set_turns(plan_turn(stack=None, prompt_contains="detected as: python"))
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.AWAITING_APPROVAL, h.goose.calls()
    prompt = h.goose.calls()[0]["prompt"]
    assert "The existing project is a **python** project" in prompt
    assert "Python stack rules" in prompt
    assert (await h.repos.tasks.get(task.id)).stack == "python"


async def test_forced_stack_without_toolchain_fails_before_goose(make_harness: Any) -> None:
    h: Harness = make_harness(toolchain=toolchain_missing)
    task = await h.new_task(stack="python")

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    assert h.goose.calls() == []
    run = await h.repos.runs.get(out.run_id)
    assert (
        run.error
        == "plan failed: stack 'python' needs uv, which is not installed; see `fab --doctor`"
    )


async def test_forced_stack_that_is_not_enabled_fails_before_goose(make_harness: Any) -> None:
    h: Harness = make_harness(registry=Registry([DummyProfile()]))
    task = await h.new_task(stack="python")

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    assert h.goose.calls() == []
    run = await h.repos.runs.get(out.run_id)
    assert run.error == "plan failed: stack 'python' is not enabled; enabled: dummy"


async def test_chosen_stack_without_toolchain_fails_after_planning(make_harness: Any) -> None:
    h: Harness = make_harness(toolchain=toolchain_missing)
    h.goose.set_turns(plan_turn(stack="dummy"))
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None and "stack 'dummy' needs dummy-cc, dummy-ld" in run.error


async def test_goose_failure_fails_the_run(make_harness: Any) -> None:
    h: Harness = make_harness()
    h.goose.set_turns({"exit_code": 3})
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    run = await h.repos.runs.get(out.run_id)
    assert run.error == "plan failed: goose failed: goose failed with exit code 3"
    assert run.goose_sessions == [f"fab-{out.run_id}-plan"]


async def test_unreadable_requirements_fail_before_goose(make_harness: Any, tmp_path: Path) -> None:
    h: Harness = make_harness()
    task = await h.new_task(source=Source.file(str(tmp_path / "missing.md")))

    out = await h.engine.start(task.id)

    assert out.status is Status.FAILED
    assert h.goose.calls() == []
    run = await h.repos.runs.get(out.run_id)
    assert run.error is not None and run.error.startswith(
        "plan failed: requirements file not found"
    )


async def test_resumed_plan_reuses_stored_requirements(make_harness: Any, tmp_path: Path) -> None:
    """The plan is re-entered after an answer; the source file may have changed meanwhile."""
    source = tmp_path / "req.md"
    source.write_text("# Payments\n\nCard payments only.\n")
    h: Harness = make_harness()
    h.goose.set_turns(ask("Which provider?"), plan_turn())
    task = await h.new_task(source=Source.file(str(source)))
    out = await h.engine.start(task.id)
    first_hash = (await h.repos.tasks.get(task.id)).source.content_hash

    source.write_text("# Something else entirely\n")
    await h.engine.answer(task.id, "Stripe", by="roma")

    workspace = h.workspace(task, out.run_id)
    assert (workspace / ".fab" / "requirements.md").read_text().startswith("# Payments")
    assert (await h.repos.tasks.get(task.id)).source.content_hash == first_hash
    run = await h.repos.runs.get(out.run_id)
    assert run.goose_sessions == [f"fab-{out.run_id}-plan"]


async def test_long_todo_is_truncated_in_the_approval_context(make_harness: Any) -> None:
    h: Harness = make_harness()
    long_todo = "".join(f"- [ ] T{i}: step number {i}\n" for i in range(1, 400))
    h.goose.set_turns({"write": {**PLAN_FILES, "tasks/todo.md": long_todo, **done()}})
    task = await h.new_task()

    out = await h.engine.start(task.id)

    assert out.interaction is not None
    context = out.interaction.context or ""
    assert context.endswith("\n…")
    assert "T1: step number 1" in context
    assert "T399" not in context
