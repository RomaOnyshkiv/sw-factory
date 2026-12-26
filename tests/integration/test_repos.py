import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

import pytest
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from fab.db.repos import (
    AlreadyAnswered,
    ConcurrentUpdate,
    EventRepo,
    InteractionRepo,
    NotFound,
    Repos,
    RunRepo,
    TaskRepo,
)
from fab.domain.models import (
    Artifact,
    Check,
    CheckKind,
    Destination,
    FixProposalRecord,
    Interaction,
    InteractionKind,
    Run,
    Source,
    Stage,
    StageOutcome,
    Status,
    Task,
)
from fab.domain.transitions import InvalidTransition

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
Db = AsyncDatabase[dict[str, object]]


def make_task(n: int = 0, **kw: object) -> Task:
    return Task.new(
        source=Source.prompt(f"Add CSV export number {n}"),
        destination=Destination.local("/srv/app"),
        owner="roma",
        now=T0 + timedelta(seconds=n),
        **kw,  # type: ignore[arg-type]
    )


# --- tasks ------------------------------------------------------------------------------------


async def test_task_round_trip(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task(stack="esp32-idf")

    await repo.insert(task)

    assert await repo.get(task.id) == task


async def test_task_stored_with_native_types(db: Db) -> None:
    task = make_task()
    await TaskRepo(db).insert(task)

    raw = await db["tasks"].find_one({"_id": task.id})

    assert raw is not None
    assert "id" not in raw
    assert raw["status"] == "queued" and type(raw["status"]) is str
    assert isinstance(raw["created_at"], datetime)


async def test_get_missing_task_raises(db: Db) -> None:
    with pytest.raises(NotFound, match="t_missing0"):
        await TaskRepo(db).get("t_missing0")


async def test_duplicate_task_id_rejected(db: Db) -> None:
    task = make_task()
    await TaskRepo(db).insert(task)

    with pytest.raises(DuplicateKeyError):
        await TaskRepo(db).insert(task)


async def test_list_newest_first_with_status_filter_and_limit(db: Db) -> None:
    repo = TaskRepo(db)
    tasks = [make_task(n) for n in range(5)]
    for t in tasks:
        await repo.insert(t)
    await repo.transition(tasks[1].id, Status.QUEUED, Status.PLANNING, now=T0)

    assert [t.id for t in await repo.list()] == [t.id for t in reversed(tasks)]
    assert [t.id for t in await repo.list(limit=2)] == [tasks[4].id, tasks[3].id]
    assert [t.id for t in await repo.list(status=Status.PLANNING)] == [tasks[1].id]


async def test_transition_updates_status_and_writes_event(db: Db) -> None:
    repos = Repos(db)
    task = make_task()
    await repos.tasks.insert(task)
    later = T0 + timedelta(minutes=1)

    moved = await repos.tasks.transition(
        task.id, Status.QUEUED, Status.PLANNING, now=later, run_id="r_abcdefgh"
    )

    assert (moved.status, moved.updated_at) == (Status.PLANNING, later)
    assert (await repos.tasks.get(task.id)).status is Status.PLANNING
    [event] = await repos.events.list_for_task(task.id)
    assert (event.type, event.run_id, event.ts) == ("status_changed", "r_abcdefgh", later)
    assert event.payload == {"from": "queued", "to": "planning"}


async def test_transition_rejects_illegal_move_without_writing(db: Db) -> None:
    repos = Repos(db)
    task = make_task()
    await repos.tasks.insert(task)

    with pytest.raises(InvalidTransition):
        await repos.tasks.transition(task.id, Status.QUEUED, Status.COMPLETED)

    assert (await repos.tasks.get(task.id)).status is Status.QUEUED
    assert await repos.events.list_for_task(task.id) == []


async def test_transition_compare_and_set_detects_stale_status(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)
    await repo.transition(task.id, Status.QUEUED, Status.PLANNING)

    with pytest.raises(ConcurrentUpdate, match="planning"):
        await repo.transition(task.id, Status.QUEUED, Status.CANCELLED)


async def test_transition_on_missing_task_is_not_found(db: Db) -> None:
    with pytest.raises(NotFound):
        await TaskRepo(db).transition("t_missing0", Status.QUEUED, Status.PLANNING)


async def test_concurrent_transitions_only_one_wins(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)

    results = await asyncio.gather(
        *(repo.transition(task.id, Status.QUEUED, Status.PLANNING) for _ in range(10)),
        return_exceptions=True,
    )

    assert sum(isinstance(r, Task) for r in results) == 1
    assert all(isinstance(r, Task | ConcurrentUpdate) for r in results)
    assert len(await EventRepo(db).list_for_task(task.id)) == 1


async def test_transition_can_set_extra_fields(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)

    moved = await repo.transition(
        task.id, Status.QUEUED, Status.PLANNING, current_run_id="r_abcdefgh"
    )

    assert moved.current_run_id == "r_abcdefgh"


async def test_transition_refuses_status_or_id_in_extra_fields(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)

    with pytest.raises(ValueError, match="status"):
        await repo.transition(task.id, Status.QUEUED, Status.PLANNING, status="completed")


async def test_update_fields(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)
    later = T0 + timedelta(minutes=2)

    updated = await repo.update(
        task.id, now=later, branch="feature/x", pr_url="https://github.com/a/b/pull/1"
    )

    assert (updated.branch, updated.pr_url, updated.updated_at) == (
        "feature/x", "https://github.com/a/b/pull/1", later,
    )  # fmt: skip


async def test_update_refuses_status_changes(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)

    with pytest.raises(ValueError, match="transition"):
        await repo.update(task.id, status=Status.COMPLETED)


async def test_update_validates_values(db: Db) -> None:
    repo = TaskRepo(db)
    task = make_task()
    await repo.insert(task)

    with pytest.raises(ValueError):
        await repo.update(task.id, stack="Not Valid")
    assert (await repo.get(task.id)).stack is None


# --- runs -------------------------------------------------------------------------------------


async def test_run_round_trip_with_nested_values(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1, now=T0).model_copy(
        update={"workspace_path": PurePosixPath("/w/t_abcdefgh/r_1"), "goose_sessions": ["s1"]}
    )

    await repo.insert(run)

    assert await repo.get(run.id) == run


async def test_run_attempt_numbers_unique_per_task(db: Db) -> None:
    repo = RunRepo(db)
    await repo.insert(Run.new(task_id="t_abcdefgh", attempt_no=1))

    with pytest.raises(DuplicateKeyError):
        await repo.insert(Run.new(task_id="t_abcdefgh", attempt_no=1))


async def test_list_runs_for_task_in_attempt_order(db: Db) -> None:
    repo = RunRepo(db)
    for n in (2, 1, 3):
        await repo.insert(Run.new(task_id="t_abcdefgh", attempt_no=n))
    await repo.insert(Run.new(task_id="t_other000", attempt_no=1))

    assert [r.attempt_no for r in await repo.list_for_task("t_abcdefgh")] == [1, 2, 3]


async def test_add_check_and_artifact(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)
    check = Check(name="pytest", kind=CheckKind.UNIT, command=["pytest", "-q"], exit_code=1,
                  duration_s=2.5, log_tail="1 failed")  # fmt: skip
    artifact = Artifact(name="fw.bin", path="build/fw.bin", sha256="a" * 64, size=1024)

    await repo.add_check(run.id, check)
    await repo.add_artifact(run.id, artifact)

    stored = await repo.get(run.id)
    assert (stored.checks, stored.artifacts) == ([check], [artifact])


async def test_stage_start_and_end(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)

    await repo.start_stage(run.id, Stage.BUILD, now=T0)
    await repo.end_stage(run.id, Stage.BUILD, StageOutcome.FAILED, now=T0 + timedelta(minutes=3))
    await repo.start_stage(run.id, Stage.BUILD, now=T0 + timedelta(minutes=4))

    first, second = (await repo.get(run.id)).stage_history
    assert (first.outcome, first.ended_at) == (StageOutcome.FAILED, T0 + timedelta(minutes=3))
    assert (second.outcome, second.ended_at) == (StageOutcome.RUNNING, None)


async def test_start_stage_refuses_while_one_is_open(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)
    await repo.start_stage(run.id, Stage.PLAN)

    with pytest.raises(ConcurrentUpdate, match="open stage"):
        await repo.start_stage(run.id, Stage.BUILD)


async def test_end_stage_without_open_stage(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)

    with pytest.raises(ConcurrentUpdate, match="no open"):
        await repo.end_stage(run.id, Stage.PLAN, StageOutcome.SUCCEEDED)


async def test_end_stage_refuses_running_outcome(db: Db) -> None:
    with pytest.raises(ValueError, match="running"):
        await RunRepo(db).end_stage("r_abcdefgh", Stage.PLAN, StageOutcome.RUNNING)


async def test_increment_fix_attempts_is_atomic(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)

    values = await asyncio.gather(*(repo.increment_fix_attempts(run.id) for _ in range(5)))

    assert sorted(values) == [1, 2, 3, 4, 5]
    assert (await repo.get(run.id)).fix_attempts == 5


async def test_fix_proposals_are_stored_and_approved_per_attempt(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)

    def proposal(attempt: int, in_scope: bool) -> FixProposalRecord:
        return FixProposalRecord(
            attempt=attempt, in_scope=in_scope, files=["a.py"], reason="r", created_at=T0
        )

    await repo.add_fix_proposal(run.id, proposal(1, False))
    await repo.add_fix_proposal(run.id, proposal(2, True))
    await repo.add_fix_proposal(run.id, proposal(2, False))
    await repo.approve_fix_proposal(run.id, 2)

    stored = await repo.get(run.id)
    assert [(p.attempt, p.in_scope, p.approved) for p in stored.fix_proposals] == [
        (1, False, False),  # other attempts are untouched
        (2, True, False),  # in scope: needs no approval
        (2, False, True),
    ]
    latest = stored.fix_proposal(2)
    assert latest is not None and latest.accepted and not latest.in_scope
    assert stored.fix_proposal(3) is None

    with pytest.raises(NotFound):
        await repo.add_fix_proposal("r_missing0", proposal(1, True))
    with pytest.raises(NotFound):
        await repo.approve_fix_proposal("r_missing0", 1)


async def test_run_update_and_missing(db: Db) -> None:
    repo = RunRepo(db)
    run = Run.new(task_id="t_abcdefgh", attempt_no=1)
    await repo.insert(run)

    updated = await repo.update(run.id, error="boom", workspace_path=PurePosixPath("/w/x"))

    assert (updated.error, updated.workspace_path) == ("boom", PurePosixPath("/w/x"))
    for call in (
        repo.get("r_missing0"),
        repo.add_check("r_missing0", Check(name="x", kind=CheckKind.UNIT, command=["x"],
                                           exit_code=0, duration_s=0)),
        repo.increment_fix_attempts("r_missing0"),
        repo.update("r_missing0", error="x"),
    ):  # fmt: skip
        with pytest.raises(NotFound):
            await call


# --- interactions -----------------------------------------------------------------------------


def make_interaction(task_id: str = "t_abcdefgh") -> Interaction:
    return Interaction.new(
        task_id=task_id, run_id="r_abcdefgh", kind=InteractionKind.CLARIFICATION,
        stage=Stage.PLAN, questions=["Which DB?"], now=T0,
    )  # fmt: skip


async def test_interaction_round_trip_and_open_lookup(db: Db) -> None:
    repo = InteractionRepo(db)
    it = make_interaction()

    await repo.insert(it)

    assert await repo.get(it.id) == it
    assert await repo.open_for_task("t_abcdefgh") == it
    assert await repo.open_for_task("t_other000") is None


async def test_only_one_open_interaction_per_task(db: Db) -> None:
    repo = InteractionRepo(db)
    await repo.insert(make_interaction())

    with pytest.raises(DuplicateKeyError):
        await repo.insert(make_interaction())


async def test_answer_closes_interaction_once(db: Db) -> None:
    repos = Repos(db)
    it = make_interaction()
    await repos.interactions.insert(it)
    later = T0 + timedelta(minutes=5)

    answered = await repos.interactions.answer(it.id, "Postgres", by="roma", now=later)

    assert (answered.answer, answered.answered_by, answered.answered_at) == (
        "Postgres", "roma", later,
    )  # fmt: skip
    assert await repos.interactions.open_for_task("t_abcdefgh") is None
    with pytest.raises(AlreadyAnswered):
        await repos.interactions.answer(it.id, "MySQL", by="roma")
    [event] = await repos.events.list_for_task("t_abcdefgh")
    assert (event.type, event.payload) == (
        "interaction_answered", {"interaction_id": it.id, "kind": "clarification", "by": "roma"},
    )  # fmt: skip
    # a new question can be opened after the previous one is answered
    await repos.interactions.insert(make_interaction())


async def test_concurrent_answers_only_one_wins(db: Db) -> None:
    repo = InteractionRepo(db)
    it = make_interaction()
    await repo.insert(it)

    results = await asyncio.gather(
        *(repo.answer(it.id, f"answer {n}", by="roma") for n in range(8)), return_exceptions=True
    )

    assert sum(isinstance(r, Interaction) for r in results) == 1
    assert all(isinstance(r, Interaction | AlreadyAnswered) for r in results)


async def test_answer_validates_and_missing(db: Db) -> None:
    repo = InteractionRepo(db)
    it = make_interaction()
    await repo.insert(it)

    with pytest.raises(ValueError, match="empty"):
        await repo.answer(it.id, "   ", by="roma")
    with pytest.raises(NotFound):
        await repo.answer("i_missing0", "x", by="roma")


# --- events -----------------------------------------------------------------------------------


async def test_events_ordered_and_filtered_by_since(db: Db) -> None:
    from fab.domain.models import Event

    repo = EventRepo(db)
    events = [
        Event.new(task_id="t_abcdefgh", type=f"e{n}", now=T0 + timedelta(seconds=n))
        for n in (3, 1, 2)
    ]
    for e in events:
        await repo.insert(e)

    assert [e.type for e in await repo.list_for_task("t_abcdefgh")] == ["e1", "e2", "e3"]
    since = T0 + timedelta(seconds=1)
    assert [e.type for e in await repo.list_for_task("t_abcdefgh", since=since)] == ["e2", "e3"]


# --- indexes ----------------------------------------------------------------------------------


async def test_ensure_indexes_is_idempotent(db: Db) -> None:
    from fab.db.mongo import ensure_indexes

    await ensure_indexes(db)
    await ensure_indexes(db)

    names = {ix["name"] for ix in await (await db["tasks"].list_indexes()).to_list()}
    assert {"status_created", "created_desc"} <= names


async def test_database_name_comes_from_uri(mongo_url: str) -> None:
    from fab.db.mongo import DEFAULT_DB, create_client, get_database

    named, unnamed = (
        create_client(f"{mongo_url}/custom_db?authSource=admin"),
        create_client(mongo_url),
    )
    try:
        assert get_database(named).name == "custom_db"
        assert get_database(unnamed).name == DEFAULT_DB
    finally:
        await named.close()
        await unnamed.close()


async def test_stage_ops_on_missing_run_and_protected_ids(db: Db) -> None:
    runs = RunRepo(db)

    with pytest.raises(NotFound):
        await runs.start_stage("r_missing0", Stage.PLAN)
    with pytest.raises(NotFound):
        await runs.end_stage("r_missing0", Stage.PLAN, StageOutcome.SUCCEEDED)
    with pytest.raises(ValueError, match="immutable"):
        await runs.update("r_missing0", id="r_other000")
    with pytest.raises(NotFound):
        await InteractionRepo(db).get("i_missing0")
