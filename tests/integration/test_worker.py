"""Worker, queue, cancel and retry with scripted stages (real Engine + Mongo)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.models import (
    Destination,
    InteractionKind,
    Source,
    StageOutcome,
    Status,
    Task,
    utc_now,
)
from fab.engine.cancel import CancelBoard
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine
from fab.engine.results import Done, NeedInput, StageContext, StageFailed
from fab.engine.worker import Worker
from fab.services.tasks import TaskError, TaskService
from fab.stacks.registry import Registry
from tests.fixtures.stages import ScriptedStages
from tests.unit.test_stacks_registry import DummyProfile

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]


@dataclass
class GatedStages(ScriptedStages):
    """PLAN waits for ``gate``, or until the run is cancelled (like a long goose turn)."""

    gate: asyncio.Event = field(default_factory=asyncio.Event)
    entered: int = 0

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        self.calls["plan"].append(ctx)
        self.entered += 1
        assert ctx.cancel is not None
        gate = asyncio.ensure_future(self.gate.wait())
        cancel = asyncio.ensure_future(ctx.cancel.wait())
        await asyncio.wait({gate, cancel}, return_when=asyncio.FIRST_COMPLETED)
        gate.cancel()
        cancel.cancel()
        if ctx.cancel.is_set():
            raise StageFailed("goose cancelled: killed")
        return Done("plan ok")


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@dataclass
class Harness:
    repos: Repos
    engine: Engine
    stages: ScriptedStages
    service: TaskService
    cancels: CancelBoard
    saver: MongoDBSaver

    def worker(self, max_concurrent: int = 1, name: str = "w1") -> Worker:
        return Worker(
            self.repos,
            self.engine,
            self.cancels,
            worker_id=name,
            max_concurrent=max_concurrent,
            lease_s=5,
            heartbeat_s=0.05,
            poll_s=0.05,
        )

    async def submit(self, n: int = 0) -> Task:
        return await self.service.submit(
            Source.prompt(f"Task number {n}"), Destination.local("/srv/app"), owner="roma"
        )

    async def status(self, task: Task) -> Status:
        return (await self.repos.tasks.get(task.id)).status


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver) -> Any:
    def make(stages: ScriptedStages | None = None) -> Harness:
        repos = Repos(db)
        stages = stages or ScriptedStages(plan_results=[Done("plan ok")] * 10)
        cancels = CancelBoard()
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=3, cancels=cancels)
        registry = Registry([DummyProfile()])
        return Harness(
            repos,
            engine,
            stages,
            TaskService(repos, engine, registry=registry),
            cancels,
            checkpointer,
        )

    return make


async def wait_for(predicate: Any, limit_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("condition not met")
        await asyncio.sleep(0.02)


# --- claiming and concurrency -------------------------------------------------------------------


async def test_claim_is_atomic(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()

    claims = await asyncio.gather(*(h.repos.tasks.claim(f"w{i}", lease_s=30) for i in range(8)))

    winners = [c for c in claims if c is not None]
    assert len(winners) == 1 and winners[0].id == task.id
    stored = await h.repos.tasks.get(task.id)
    assert stored.claimed_by == winners[0].claimed_by
    assert await h.repos.tasks.claim("late", lease_s=30) is None  # live lease: not claimable
    later = utc_now() + timedelta(seconds=31)
    assert (await h.repos.tasks.claim("late", lease_s=30, now=later)) is not None  # expired


async def test_tasks_are_claimed_oldest_first(make_harness: Any) -> None:
    h: Harness = make_harness()
    t0 = utc_now()
    second, first = (
        Task.new(
            source=Source.prompt(f"task {n}"),
            destination=Destination.local("/srv/app"),
            owner="roma",
            now=t0 + timedelta(seconds=n),
        )
        for n in (2, 1)
    )
    for task in (second, first):  # inserted newest first: the claim still takes the oldest
        await h.repos.tasks.insert(task)
    claimed = [await h.repos.tasks.claim("w", lease_s=30) for _ in range(2)]
    assert [t.id for t in claimed if t] == [first.id, second.id]


async def test_worker_respects_max_concurrent_runs(make_harness: Any) -> None:
    stages = GatedStages()
    h: Harness = make_harness(stages)
    tasks = [await h.submit(i) for i in range(3)]
    worker = h.worker(max_concurrent=2)

    assert await worker.tick() == 2
    await wait_for(lambda: _true(stages.entered == 2))
    assert await worker.tick() == 0  # both slots busy
    statuses = sorted([(await h.status(t)).value for t in tasks])
    assert statuses == ["planning", "planning", "queued"]  # same-millisecond tasks: any two

    stages.gate.set()
    await worker.drain()

    assert [await h.status(t) for t in tasks] == [Status.AWAITING_APPROVAL] * 3
    assert [(await h.repos.tasks.get(t.id)).claimed_by for t in tasks] == [None] * 3  # released


async def _true(value: bool) -> bool:
    return value


async def test_task_waiting_for_a_human_frees_its_slot(make_harness: Any) -> None:
    h: Harness = make_harness()
    first, second = await h.submit(1), await h.submit(2)

    await h.worker(max_concurrent=1).drain()

    assert await h.status(first) is Status.AWAITING_APPROVAL
    assert await h.status(second) is Status.AWAITING_APPROVAL


async def test_answers_and_decisions_are_resumed_by_the_worker(make_harness: Any) -> None:
    h: Harness = make_harness(
        ScriptedStages(plan_results=[NeedInput(["CSV or JSON?"]), Done("ok")])
    )
    task = await h.submit()
    worker = h.worker()
    await worker.drain()
    assert await h.status(task) is Status.AWAITING_INPUT

    with pytest.raises(TaskError, match="waits for an answer to its questions"):
        await h.service.decide(task.id, approved=True, by="roma")
    with pytest.raises(TaskError):
        await h.service.answer(task.id, "   ", by="roma")  # answers are never empty
    answered = await h.service.answer(task.id, "CSV", by="roma")
    assert answered.pending_resume and answered.status is Status.AWAITING_INPUT  # not driven here
    with pytest.raises(TaskError, match="has no open question"):
        await h.service.answer(task.id, "again", by="roma")

    await worker.drain()
    assert await h.status(task) is Status.AWAITING_APPROVAL
    assert h.stages.calls["plan"][1].answer == "CSV"
    with pytest.raises(TaskError, match="waits for a decision"):
        await h.service.answer(task.id, "yes", by="roma")

    await h.service.decide(task.id, approved=True, by="roma")
    await worker.drain()
    assert await h.status(task) is Status.COMPLETED


# --- cancel -------------------------------------------------------------------------------------


async def test_cancel_queued_task_never_starts(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()

    out = await h.service.cancel(task.id, by="roma")
    await h.worker().drain()

    assert out.status is Status.CANCELLED
    assert h.stages.calls["plan"] == []
    with pytest.raises(TaskError, match="already cancelled"):
        await h.service.cancel(task.id, by="roma")


async def test_cancel_waiting_task_closes_its_interaction(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    await h.worker().drain()

    out = await h.service.cancel(task.id, by="roma")

    assert out.status is Status.CANCELLED
    assert await h.repos.interactions.open_for_task(task.id) is None
    assert len(h.stages.calls["cleanup"]) == 1


async def test_cancel_running_task_stops_the_stage(make_harness: Any) -> None:
    stages = GatedStages()
    h: Harness = make_harness(stages)
    task = await h.submit()
    worker = h.worker()
    await worker.tick()
    await wait_for(lambda: _true(stages.entered == 1))

    out = await h.service.cancel(task.id, by="alice")
    assert out.status is Status.PLANNING  # the worker stops it, not the caller
    await worker.drain()

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.CANCELLED and stored.claimed_by is None
    run = await h.repos.runs.get(out.current_run_id or "")
    assert run.error == "cancelled by alice"
    assert run.stage_history[-1].outcome is StageOutcome.CANCELLED
    assert len(stages.calls["cleanup"]) == 1


async def test_cancel_that_lands_while_the_run_pauses_is_honoured(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    worker = h.worker()
    claimed = await h.repos.tasks.claim(worker.worker_id, lease_s=5)
    assert claimed is not None
    await h.repos.tasks.request_cancel(task.id, "bob")  # lands right after the claim

    await worker._drive(claimed)  # noqa: SLF001 - drive one task synchronously

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.CANCELLED  # stopped before PLAN ran
    assert h.stages.calls["plan"] == []


# --- retry and recovery -------------------------------------------------------------------------


async def test_retry_queues_a_new_run(make_harness: Any) -> None:
    h: Harness = make_harness(ScriptedStages(plan_results=[]))  # PLAN crashes: run fails
    task = await h.submit()
    worker = h.worker()
    await worker.drain()
    first = await h.repos.tasks.get(task.id)
    assert first.status is Status.FAILED

    with pytest.raises(TaskError, match="only failed or cancelled"):
        await h.service.retry((await h.submit(9)).id, by="roma")
    h.stages.plan_results.append(Done("ok"))
    queued = await h.service.retry(task.id, by="roma")
    assert queued.status is Status.QUEUED
    await worker.drain()

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.AWAITING_APPROVAL
    assert stored.current_run_id != first.current_run_id
    assert [r.attempt_no for r in await h.repos.runs.list_for_task(task.id)] == [1, 2]


async def test_retry_after_cancel_clears_the_request(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    await h.service.cancel(task.id, by="roma")

    queued = await h.service.retry(task.id, by="roma")

    assert queued.cancel_requested_by is None
    await h.worker().drain()
    assert await h.status(task) is Status.AWAITING_APPROVAL


async def test_recover_ends_orphaned_runs_and_flags_lost_answers(make_harness: Any) -> None:
    h: Harness = make_harness(ScriptedStages(plan_results=[Done("a"), Done("b")]))
    orphan, waiting = await h.submit(1), await h.submit(2)
    worker = h.worker(max_concurrent=2)
    await worker.drain()
    # orphan: pretend a worker died in BUILD; waiting: its answer was stored but not flagged
    await h.repos.tasks.transition(orphan.id, Status.AWAITING_APPROVAL, Status.BUILDING)
    it = await h.repos.interactions.open_for_task(orphan.id)
    assert it is not None
    await h.repos.interactions.answer(it.id, "approve", by="roma")
    it = await h.repos.interactions.open_for_task(waiting.id)
    assert it is not None
    await h.repos.interactions.answer(it.id, "approve", by="roma")

    await worker.recover()

    run = await h.repos.runs.get((await h.repos.tasks.get(orphan.id)).current_run_id or "")
    assert await h.status(orphan) is Status.FAILED
    assert run.error == "the worker stopped while the task was building; retry the task"
    assert (await h.repos.tasks.get(waiting.id)).pending_resume
    await worker.drain()
    assert await h.status(waiting) is Status.COMPLETED


async def test_engine_crash_in_the_worker_fails_the_task(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()

    async def boom(task_id: str) -> Any:
        raise RuntimeError("checkpoint store unreachable")

    h.engine.start = boom  # type: ignore[method-assign]
    await h.worker().drain()

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.FAILED and stored.claimed_by is None


async def test_bogus_resume_is_skipped(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    await h.worker().drain()
    await h.repos.tasks.request_resume(task.id)  # flagged, but the approval is still open

    await h.worker().drain()

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.AWAITING_APPROVAL and stored.claimed_by is None
    open_it = await h.repos.interactions.open_for_task(task.id)
    assert open_it is not None and open_it.kind is InteractionKind.PLAN_APPROVAL


async def test_run_stops_when_asked(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    worker = h.worker()
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run(stop))
    await wait_for(lambda: _status_is(h, task, Status.AWAITING_APPROVAL))
    stop.set()
    await asyncio.wait_for(loop, timeout=5)


async def _status_is(h: Harness, task: Task, status: Status) -> bool:
    return await h.status(task) is status


# --- service validation -------------------------------------------------------------------------


async def test_service_rejects_bad_requests(make_harness: Any) -> None:
    h: Harness = make_harness()
    with pytest.raises(TaskError, match="no task t_missing0"):
        await h.service.get("t_missing0")
    with pytest.raises(TaskError, match="stack 'cobol' is not enabled"):
        await h.service.submit(
            Source.prompt("x"), Destination.local("/srv/app"), owner="roma", stack="cobol"
        )
    task = await h.service.submit(
        Source.prompt("x"), Destination.local("/srv/app"), owner="roma", stack="dummy"
    )
    assert task.stack_forced and [t.id for t in await h.service.list()] == [task.id]


def test_worker_settings_are_validated(make_harness: Any) -> None:
    h: Harness = make_harness()
    with pytest.raises(ValueError, match="at least 1"):
        Worker(h.repos, h.engine, h.cancels, max_concurrent=0)
    with pytest.raises(ValueError, match="shorter than the lease"):
        Worker(h.repos, h.engine, h.cancels, lease_s=1, heartbeat_s=1)
    assert ":" in Worker(h.repos, h.engine, h.cancels).worker_id


# --- edges ---------------------------------------------------------------------------------------


async def test_drain_gives_up_on_a_run_that_does_not_finish(make_harness: Any) -> None:
    stages = GatedStages()
    h: Harness = make_harness(stages)
    task = await h.submit()
    worker = h.worker()

    with pytest.raises(TimeoutError, match="worker still busy with"):
        await worker.drain(timeout_s=0.1)

    stages.gate.set()
    await worker.drain()
    assert await h.status(task) is Status.AWAITING_APPROVAL


async def test_stop_without_a_force_signal_lets_a_finished_loop_end(make_harness: Any) -> None:
    h: Harness = make_harness()
    task = await h.submit()
    worker = h.worker()
    stop = asyncio.Event()
    runner = asyncio.create_task(worker.run(stop))
    await wait_for(lambda: _status_is(h, task, Status.AWAITING_APPROVAL))

    await worker.stop(stop, runner, grace_s=5)

    assert runner.done() and stop.is_set()


async def test_recover_leaves_unanswered_and_already_flagged_tasks_alone(make_harness: Any) -> None:
    h: Harness = make_harness()
    open_one, flagged = await h.submit(1), await h.submit(2)
    worker = h.worker(max_concurrent=2)
    await worker.drain()
    it = await h.repos.interactions.open_for_task(flagged.id)
    assert it is not None
    await h.repos.interactions.answer(it.id, "approve", by="roma")
    await h.repos.tasks.request_resume(flagged.id)

    await worker.recover()

    assert not (await h.repos.tasks.get(open_one.id)).pending_resume  # still waits for a human
    assert (await h.repos.tasks.get(flagged.id)).pending_resume  # flagged once, not again
    assert await h.status(open_one) is Status.AWAITING_APPROVAL


@dataclass
class CancelDuringPlan(ScriptedStages):
    """PLAN succeeds, but a cancel request lands while it runs (after the heartbeat looked)."""

    repos: Repos | None = None

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        assert self.repos is not None
        await self.repos.tasks.request_cancel(ctx.task_id, "bob")
        return await super().plan(ctx)


async def test_a_cancel_that_lands_as_the_run_pauses_is_applied_on_release(
    make_harness: Any, db: Db
) -> None:
    stages = CancelDuringPlan(repos=Repos(db))
    h: Harness = make_harness(stages)
    task = await h.submit()

    await h.worker().drain()

    stored = await h.repos.tasks.get(task.id)
    assert stored.status is Status.CANCELLED  # not left waiting for a plan approval
    assert stored.claimed_by is None
