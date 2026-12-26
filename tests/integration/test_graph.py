from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.models import Destination, InteractionKind, Source, Stage, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine, EngineError
from fab.engine.results import Done, NeedInput, NeedScopeApproval, VerifyReport
from tests.fixtures.stages import ScriptedStages

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
FAIL = VerifyReport(False, "2 tests failed")
OK = VerifyReport(True, "all green")


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@pytest.fixture
async def task(db: Db) -> AsyncIterator[Task]:
    t = Task.new(
        source=Source.prompt("Add CSV export"), destination=Destination.local("/srv/app"),
        owner="roma", now=T0,
    )  # fmt: skip
    await Repos(db).tasks.insert(t)
    yield t


def engine(db: Db, saver: MongoDBSaver, stages: ScriptedStages, max_fix: int = 3) -> Engine:
    return Engine(Repos(db), saver, stages, max_fix_attempts=max_fix)


async def statuses(db: Db, task_id: str) -> list[str]:
    events = await Repos(db).events.list_for_task(task_id)
    return [e.payload["to"] for e in events if e.type == "status_changed"]


# --- happy path & plan gate -------------------------------------------------------------------


async def test_happy_path_pauses_for_plan_approval_then_completes(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    stages = ScriptedStages(plan_results=[Done("3 tasks, python")])
    eng = engine(db, checkpointer, stages)

    out = await eng.start(task.id)

    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None
    assert (out.interaction.kind, out.interaction.context) == (
        InteractionKind.PLAN_APPROVAL, "3 tasks, python",
    )  # fmt: skip
    assert stages.calls["build"] == []  # nothing is built before approval

    out = await eng.decide(task.id, approved=True, by="roma")

    assert (out.status, out.interaction) == (Status.COMPLETED, None)
    assert await statuses(db, task.id) == [
        "planning", "awaiting_approval", "building", "verifying", "delivering", "completed",
    ]  # fmt: skip
    repos = Repos(db)
    stored = await repos.tasks.get(task.id)
    run = await repos.runs.get(out.run_id)
    assert stored.current_run_id == run.id and run.attempt_no == 1
    assert [s.stage for s in run.stage_history] == [
        Stage.PLAN, Stage.BUILD, Stage.VERIFY, Stage.DELIVER,
    ]  # fmt: skip
    assert all(s.ended_at is not None for s in run.stage_history)


async def test_plan_rejection_feeds_back_into_plan(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    stages = ScriptedStages(plan_results=[Done("v1"), Done("v2")])
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=False, by="roma", comment="split the API")

    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None and out.interaction.context == "v2"
    assert stages.calls["plan"][1].feedback == "split the API"
    assert (await eng.decide(task.id, approved=True, by="roma")).status is Status.COMPLETED


# --- clarifications ---------------------------------------------------------------------------


async def test_clarification_during_plan(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(plan_results=[NeedInput(["Which DB?"]), Done("plan")])
    eng = engine(db, checkpointer, stages)

    out = await eng.start(task.id)

    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None
    assert (out.interaction.kind, out.interaction.stage, out.interaction.questions) == (
        InteractionKind.CLARIFICATION, Stage.PLAN, ["Which DB?"],
    )  # fmt: skip

    out = await eng.answer(task.id, "Postgres", by="roma")

    assert out.status is Status.AWAITING_APPROVAL
    assert stages.calls["plan"][1].answer == "Postgres"


async def test_clarification_during_build(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(build_results=[NeedInput(["Port?"]), Done("built")])
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")
    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None and out.interaction.stage is Stage.BUILD

    out = await eng.answer(task.id, "8080", by="roma")

    assert out.status is Status.COMPLETED
    assert stages.calls["build"][1].answer == "8080"


async def test_answer_and_decide_need_matching_open_interaction(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    eng = engine(db, checkpointer, ScriptedStages())

    with pytest.raises(EngineError, match="no open question"):
        await eng.answer(task.id, "x", by="roma")

    await eng.start(task.id)  # now waiting for plan approval
    with pytest.raises(EngineError, match="plan_approval"):
        await eng.answer(task.id, "x", by="roma")


async def test_cannot_start_a_task_that_is_running(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    eng = engine(db, checkpointer, ScriptedStages())
    await eng.start(task.id)

    with pytest.raises(EngineError, match="awaiting_approval"):
        await eng.start(task.id)


# --- verify / fix loop ------------------------------------------------------------------------


async def test_fix_loop_until_green(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(
        verify_results=[FAIL, FAIL, OK], fix_results=[Done("fix 1"), Done("fix 2")]
    )
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED
    assert [c.fix_attempt for c in stages.calls["fix"]] == [1, 2]
    assert stages.calls["fix"][0].verify_report == "2 tests failed"
    assert (await Repos(db).runs.get(out.run_id)).fix_attempts == 2


@pytest.mark.parametrize("max_fix", [3, 5])
async def test_fix_attempts_exhausted_fails_run(
    db: Db, checkpointer: MongoDBSaver, task: Task, max_fix: int
) -> None:
    stages = ScriptedStages(
        verify_results=[FAIL] * (max_fix + 1), fix_results=[Done("try")] * max_fix
    )
    eng = engine(db, checkpointer, stages, max_fix=max_fix)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.FAILED
    assert len(stages.calls["fix"]) == max_fix
    assert stages.calls["deliver"] == []
    run = await Repos(db).runs.get(out.run_id)
    assert run.error is not None and f"{max_fix} fix attempts" in run.error


async def test_scope_expansion_approved(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(
        verify_results=[FAIL, OK],
        fix_results=[NeedScopeApproval("also change src/db.py"), Done("fixed")],
    )
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")
    assert out.status is Status.AWAITING_APPROVAL
    assert out.interaction is not None
    assert (out.interaction.kind, out.interaction.context) == (
        InteractionKind.SCOPE_EXPANSION, "also change src/db.py",
    )  # fmt: skip

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED
    second = stages.calls["fix"][1]
    assert (second.scope_approved, second.fix_attempt) == (True, 1)  # same attempt resumed


async def test_scope_expansion_denied_fails(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(verify_results=[FAIL], fix_results=[NeedScopeApproval("db change")])
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)
    await eng.decide(task.id, approved=True, by="roma")

    out = await eng.decide(task.id, approved=False, by="roma", comment="no")

    assert out.status is Status.FAILED
    run = await Repos(db).runs.get(out.run_id)
    assert run.error is not None and "scope expansion denied" in run.error


# --- robustness -------------------------------------------------------------------------------


async def test_stage_exception_fails_run_and_is_recorded(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    class Boom(ScriptedStages):
        async def plan(self, ctx):  # type: ignore[no-untyped-def]
            raise RuntimeError("goose exploded")

    out = await engine(db, checkpointer, Boom()).start(task.id)

    assert out.status is Status.FAILED
    run = await Repos(db).runs.get(out.run_id)
    assert run.error is not None and "goose exploded" in run.error
    assert run.stage_history[-1].outcome.value == "failed"


async def test_resume_works_with_a_fresh_engine_instance(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    await engine(db, checkpointer, ScriptedStages()).start(task.id)

    out = await engine(db, checkpointer, ScriptedStages(plan_results=[])).decide(
        task.id, approved=True, by="roma"
    )

    assert out.status is Status.COMPLETED


async def test_retry_starts_new_run(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    repos = Repos(db)
    eng = engine(db, checkpointer, ScriptedStages(plan_results=[Done("a"), Done("b")]))
    first = await eng.start(task.id)
    await eng.cancel(task.id, by="roma")
    assert (await repos.tasks.get(task.id)).status is Status.CANCELLED

    await repos.tasks.transition(task.id, Status.CANCELLED, Status.QUEUED)
    second = await eng.start(task.id)

    assert second.run_id != first.run_id
    assert [r.attempt_no for r in await repos.runs.list_for_task(task.id)] == [1, 2]
    assert (await repos.interactions.open_for_task(task.id)) is not None


@pytest.mark.parametrize("stage", ["build", "verify", "fix", "deliver"])
async def test_crash_in_any_stage_fails_run(
    db: Db, checkpointer: MongoDBSaver, task: Task, stage: str
) -> None:
    stages = ScriptedStages(verify_results=[FAIL] if stage == "fix" else [OK])

    async def boom(ctx: object) -> None:
        raise RuntimeError(f"{stage} broke")

    setattr(stages, stage, boom)
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.FAILED
    run = await Repos(db).runs.get(out.run_id)
    assert run.error == f"{stage} stage crashed: {stage} broke"
    assert run.stage_history[-1].stage.value == stage
    assert run.stage_history[-1].outcome.value == "failed"


async def test_clarification_during_fix(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    stages = ScriptedStages(
        verify_results=[FAIL, OK], fix_results=[NeedInput(["Keep old API?"]), Done("fixed")]
    )
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")
    assert out.status is Status.AWAITING_INPUT
    assert out.interaction is not None and out.interaction.stage is Stage.FIX

    out = await eng.answer(task.id, "yes", by="roma")

    assert out.status is Status.COMPLETED
    assert (stages.calls["fix"][1].answer, stages.calls["fix"][1].fix_attempt) == ("yes", 1)


async def test_decide_on_clarification_is_rejected(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    eng = engine(db, checkpointer, ScriptedStages(plan_results=[NeedInput(["?"])]))
    await eng.start(task.id)

    with pytest.raises(EngineError, match="use answer"):
        await eng.decide(task.id, approved=True, by="roma")


async def test_cancel_rules(db: Db, checkpointer: MongoDBSaver, task: Task) -> None:
    repos = Repos(db)
    eng = engine(db, checkpointer, ScriptedStages())

    await eng.cancel(task.id, by="roma")  # queued, nothing open
    assert (await repos.tasks.get(task.id)).status is Status.CANCELLED
    with pytest.raises(EngineError, match="already cancelled"):
        await eng.cancel(task.id, by="roma")


async def test_resume_without_answer_is_refused(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    eng = engine(db, checkpointer, ScriptedStages())
    out = await eng.start(task.id)

    with pytest.raises(EngineError, match="still open"):
        await eng._resume(task.id, out.run_id)


def test_unknown_route_falls_back_to_fail() -> None:
    from fab.engine.graph import _route

    assert _route({"route": "bogus"}) == "fail"
    assert _route({}) == "fail"


async def test_nodes_are_idempotent_when_rerun(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    """LangGraph re-runs a node after a crash; request_human and _enter must not duplicate."""
    repos = Repos(db)
    eng = engine(db, checkpointer, ScriptedStages())
    out = await eng.start(task.id)
    it = await repos.interactions.open_for_task(task.id)
    assert it is not None
    state = {
        "task_id": task.id, "run_id": out.run_id,
        "request": {"kind": "plan_approval", "stage": "plan", "questions": [], "context": "x"},
    }  # fmt: skip
    events_before = len(await repos.events.list_for_task(task.id))

    again = await eng._request_human(state)  # type: ignore[arg-type]
    await eng._enter(state, Status.AWAITING_APPROVAL)  # type: ignore[arg-type]

    assert again["pending"] is not None and again["pending"]["interaction_id"] == it.id
    assert len(await repos.events.list_for_task(task.id)) == events_before


# --- workspace cleanup --------------------------------------------------------------------------


async def test_cleanup_runs_on_failure_and_cancel_but_not_on_success(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    ok = ScriptedStages()
    eng = engine(db, checkpointer, ok)
    await eng.start(task.id)
    await eng.decide(task.id, approved=True, by="roma")
    assert ok.calls["cleanup"] == []  # DELIVER releases its own workspace

    failing = ScriptedStages(build_results=[])  # build raises: no scripted result
    second = Task.new(
        source=Source.prompt("Other"), destination=Destination.local("/srv/app"), owner="roma"
    )
    await Repos(db).tasks.insert(second)
    eng = engine(db, checkpointer, failing)
    await eng.start(second.id)
    out = await eng.decide(second.id, approved=True, by="roma")
    assert out.status is Status.FAILED
    [ctx] = failing.calls["cleanup"]
    assert (ctx.task_id, ctx.run_id) == (second.id, out.run_id)

    third = Task.new(
        source=Source.prompt("Third"), destination=Destination.local("/srv/app"), owner="roma"
    )
    await Repos(db).tasks.insert(third)
    waiting = ScriptedStages()
    eng = engine(db, checkpointer, waiting)
    out = await eng.start(third.id)
    await eng.cancel(third.id, by="roma")
    [ctx] = waiting.calls["cleanup"]
    assert ctx.run_id == out.run_id


async def test_cleanup_failure_is_reported_not_raised(
    db: Db, checkpointer: MongoDBSaver, task: Task
) -> None:
    stages = ScriptedStages(build_results=[], cleanup_error=RuntimeError("worktree locked"))
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.FAILED
    run = await Repos(db).runs.get(out.run_id)
    assert run.error is not None and run.error.endswith("(cleanup failed: worktree locked)")
