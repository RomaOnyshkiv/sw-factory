"""Engine edge paths: a cancel noticed when the next stage starts, and resume/abandon guards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver

from fab.db.repos import Repos
from fab.domain.models import Stage, Status, Task
from fab.engine.graph import EngineError
from fab.engine.results import Done, NeedInput, NeedScopeApproval, StageContext, VerifyReport
from tests.fixtures.stages import ScriptedStages
from tests.integration.test_graph import FAIL, OK, Db, engine
from tests.integration.test_graph import checkpointer as checkpointer  # noqa: F401 - fixture
from tests.integration.test_graph import task as task  # noqa: F401 - fixture

pytestmark = pytest.mark.integration
Hook = Callable[[StageContext], Awaitable[None]]


@dataclass
class Hooked(ScriptedStages):
    """Scripted stages that run a hook (e.g. "someone asks to cancel") inside one stage."""

    hooks: dict[str, Hook] = field(default_factory=dict)

    async def _hook(self, stage: str, ctx: StageContext) -> None:
        if (hook := self.hooks.get(stage)) is not None:
            await hook(ctx)

    async def build(self, ctx: StageContext) -> Done | NeedInput:
        await self._hook("build", ctx)
        return await super().build(ctx)

    async def verify(self, ctx: StageContext) -> VerifyReport:
        await self._hook("verify", ctx)
        return await super().verify(ctx)

    async def fix(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        await self._hook("fix", ctx)
        return await super().fix(ctx)


def cancel_from(db: Db) -> Hook:
    async def hook(ctx: StageContext) -> None:  # a cancel that arrives while the stage runs
        await Repos(db).tasks.request_cancel(ctx.task_id, by="roma")

    return hook


@pytest.mark.parametrize(
    ("during", "verify", "stage", "runs"),
    [
        ("build", [OK], "verify", 0),  # VERIFY does not start
        ("verify", [OK], "deliver", 0),  # DELIVER does not start
        ("verify", [FAIL], "fix", 0),  # FIX does not start
        ("fix", [FAIL], "verify", 1),  # VERIFY is not run again after FIX
    ],
)
async def test_a_cancel_during_a_stage_stops_the_next_one(
    db: Db,
    checkpointer: MongoDBSaver,  # noqa: F811
    task: Task,  # noqa: F811
    during: str,
    verify: list[VerifyReport],
    stage: str,
    runs: int,
) -> None:
    stages = Hooked(
        verify_results=list(verify), fix_results=[Done("fixed")], hooks={during: cancel_from(db)}
    )
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.CANCELLED
    assert len(stages.calls[stage]) == runs


async def test_a_cancel_while_the_plan_waits_stops_build_after_approval(
    db: Db,
    checkpointer: MongoDBSaver,  # noqa: F811
    task: Task,  # noqa: F811
) -> None:
    stages = ScriptedStages()
    eng = engine(db, checkpointer, stages)
    await eng.start(task.id)
    await Repos(db).tasks.request_cancel(task.id, by="roma")  # not yet seen by any worker

    out = await eng.decide(task.id, approved=True, by="roma")

    assert out.status is Status.CANCELLED
    assert stages.calls["build"] == []
    run = await Repos(db).runs.get(out.run_id)
    assert [s.stage for s in run.stage_history] == [Stage.PLAN]


async def test_resume_needs_a_waiting_task_with_its_question_answered(
    db: Db,
    checkpointer: MongoDBSaver,  # noqa: F811
    task: Task,  # noqa: F811
) -> None:
    eng = engine(db, checkpointer, ScriptedStages())
    with pytest.raises(EngineError, match="queued; nothing to resume"):
        await eng.resume(task.id)
    await eng.start(task.id)
    with pytest.raises(EngineError, match="still waits for an answer"):
        await eng.resume(task.id)


async def test_abandon_leaves_a_finished_task_alone(
    db: Db,
    checkpointer: MongoDBSaver,  # noqa: F811
    task: Task,  # noqa: F811
) -> None:
    eng = engine(db, checkpointer, ScriptedStages())
    await eng.cancel(task.id, by="roma")

    await eng.abandon(task.id, "worker died")

    stored = await Repos(db).tasks.get(task.id)
    assert stored.status is Status.CANCELLED
