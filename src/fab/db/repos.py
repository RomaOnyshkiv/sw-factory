"""Repositories mapping domain models to MongoDB documents.

Rules:
- Domain ``id`` is stored as ``_id``. Enums and paths are stored as plain strings,
  datetimes natively.
- Status changes go only through :meth:`TaskRepo.transition`, a compare-and-set on the expected
  status that also records a ``status_changed`` event.
- Writes validate through the domain model first, so a bad value never reaches the database.
"""

from __future__ import annotations

import builtins
import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from enum import Enum
from pathlib import PurePath
from typing import Any

from pydantic import BaseModel
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.mongo import Doc
from fab.domain.models import (
    Artifact,
    Check,
    Event,
    FixProposalRecord,
    Interaction,
    InteractionKind,
    Run,
    Stage,
    StageOutcome,
    StageRecord,
    Status,
    Task,
    utc_now,
)
from fab.domain.transitions import HUMAN_WAIT, assert_transition
from fab.logging import Redactor

_log = logging.getLogger("fab.db")

_PROTECTED = frozenset({"id", "_id", "status"})
_HUMAN_WAIT = sorted(s.value for s in HUMAN_WAIT)


class RepoError(Exception):
    """Base class for persistence errors."""


class NotFound(RepoError, LookupError):
    def __init__(self, kind: str, id_: str) -> None:
        super().__init__(f"{kind} {id_} not found")


class ConcurrentUpdate(RepoError):
    """The document changed underneath us (lost a compare-and-set)."""


class AlreadyAnswered(ConcurrentUpdate):
    pass


# --- mapping ----------------------------------------------------------------------------------


def _bson(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _bson(value.model_dump())
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, PurePath):
        return str(value)
    if isinstance(value, dict):
        return {k: _bson(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_bson(v) for v in value]
    return value


def _to_doc(model: BaseModel) -> Doc:
    doc: Doc = _bson(model)
    doc["_id"] = doc.pop("id")
    return doc


def _from_doc[M: BaseModel](cls: type[M], doc: Doc) -> M:
    data = {k: v for k, v in doc.items() if k not in {"_id", "open_task_id"}}
    return cls.model_validate({"id": doc["_id"], **data})


def _validated_set[M: BaseModel](cls: type[M], current: M, fields: dict[str, Any]) -> Doc:
    """Validate ``fields`` merged into ``current``; return the ``$set`` payload."""
    merged = cls.model_validate({**current.model_dump(), **fields})
    return {name: _bson(getattr(merged, name)) for name in fields}


Redact = Callable[[str], str]


class _Repo:
    collection_name: str

    def __init__(self, db: AsyncDatabase[Doc], redact: Redact | None = None) -> None:
        self.db = db
        self.col: AsyncCollection[Doc] = db[self.collection_name]
        self.redact: Redact = redact or Redactor([])
        """Applied to produced text before it is stored (SPEC §8): everything that reads it
        back (API, CLI, TUI, notifications) then only sees masked secrets."""

    def _redact_tree(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {k: self._redact_tree(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact_tree(v) for v in value]
        return value

    async def _exists(self, id_: str) -> bool:
        return await self.col.count_documents({"_id": id_}, limit=1) > 0


# --- events -----------------------------------------------------------------------------------


class EventRepo(_Repo):
    collection_name = "events"

    async def insert(self, event: Event) -> None:
        clean = event.model_copy(update={"payload": self._redact_tree(event.payload)})
        await self.col.insert_one(_to_doc(clean))

    async def list_for_task(self, task_id: str, *, since: datetime | None = None) -> list[Event]:
        query: Doc = {"task_id": task_id}
        if since is not None:
            query["ts"] = {"$gt": since}
        cursor = self.col.find(query).sort([("ts", ASCENDING), ("_id", ASCENDING)])
        return [_from_doc(Event, d) async for d in cursor]


# --- tasks ------------------------------------------------------------------------------------


TransitionObserver = Callable[[Task, Status], None]
"""Called with the task after a committed transition and the status it left. It must not
block: the notifier only schedules its work."""


class TaskRepo(_Repo):
    collection_name = "tasks"

    def __init__(self, db: AsyncDatabase[Doc], redact: Redact | None = None) -> None:
        super().__init__(db, redact)
        self.events = EventRepo(db, redact)
        self.observers: list[TransitionObserver] = []

    async def insert(self, task: Task) -> None:
        await self.col.insert_one(_to_doc(task))

    async def get(self, task_id: str) -> Task:
        doc = await self.col.find_one({"_id": task_id})
        if doc is None:
            raise NotFound("task", task_id)
        return _from_doc(Task, doc)

    async def list(self, *, status: Status | None = None, limit: int = 100) -> list[Task]:
        query: Doc = {} if status is None else {"status": status.value}
        cursor = (
            self.col.find(query)
            .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
            .limit(limit)
        )
        return [_from_doc(Task, d) async for d in cursor]

    async def transition(
        self,
        task_id: str,
        expected: Status,
        new: Status,
        *,
        now: datetime | None = None,
        run_id: str | None = None,
        **fields: Any,
    ) -> Task:
        """Atomically move ``expected -> new`` (optionally setting ``fields``) and log an event."""
        if _PROTECTED & fields.keys():
            raise ValueError("status and id cannot be set as extra fields")
        assert_transition(expected, new)
        ts = now or utc_now()
        update: Doc = {"status": new.value, "updated_at": ts}
        if fields:
            update |= _validated_set(Task, await self.get(task_id), fields)
        doc = await self.col.find_one_and_update(
            {"_id": task_id, "status": expected.value},
            {"$set": update},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            current = await self.col.find_one({"_id": task_id}, {"status": 1})
            if current is None:
                raise NotFound("task", task_id)
            raise ConcurrentUpdate(
                f"task {task_id} is {current['status']}, expected {expected.value}"
            )
        await self.events.insert(
            Event.new(
                task_id=task_id,
                run_id=run_id,
                type="status_changed",
                payload={"from": expected.value, "to": new.value},
                now=ts,
            )
        )
        task = _from_doc(Task, doc)
        for observe in self.observers:
            try:
                observe(task, expected)
            except Exception:  # an observer must never undo or fail a committed transition
                _log.exception("transition observer failed for task %s", task_id)
        return task

    async def update(self, task_id: str, *, now: datetime | None = None, **fields: Any) -> Task:
        """Set non-status fields (branch, pr_url, stack, current_run_id, ...)."""
        if _PROTECTED & fields.keys():
            raise ValueError("use transition() to change status; id is immutable")
        update = _validated_set(Task, await self.get(task_id), fields)
        update["updated_at"] = now or utc_now()
        doc = await self.col.find_one_and_update(
            {"_id": task_id}, {"$set": update}, return_document=ReturnDocument.AFTER
        )
        if doc is None:  # deleted between get() and update
            raise NotFound("task", task_id)
        return _from_doc(Task, doc)

    # --- worker coordination ------------------------------------------------------------------

    async def claim(
        self, worker: str, *, lease_s: float, now: datetime | None = None
    ) -> Task | None:
        """Atomically take the oldest task that needs a worker: queued, or answered and waiting
        to be resumed. Tasks with a cancel request or a live lease are skipped."""
        ts = now or utc_now()
        doc = await self.col.find_one_and_update(
            {
                "$and": [
                    {
                        "$or": [
                            {"status": Status.QUEUED.value},
                            {"pending_resume": True, "status": {"$in": _HUMAN_WAIT}},
                        ]
                    },
                    {"$or": [{"claimed_until": None}, {"claimed_until": {"$lt": ts}}]},
                    {"cancel_requested_by": None},
                ]
            },
            {
                "$set": {
                    "claimed_by": worker,
                    "claimed_until": ts + timedelta(seconds=lease_s),
                    "pending_resume": False,
                }
            },
            sort=[("created_at", ASCENDING), ("_id", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        return None if doc is None else _from_doc(Task, doc)

    async def renew(
        self, task_id: str, worker: str, *, lease_s: float, now: datetime | None = None
    ) -> Task | None:
        """Extend ``worker``'s lease; ``None`` if the task is no longer claimed by it."""
        ts = now or utc_now()
        doc = await self.col.find_one_and_update(
            {"_id": task_id, "claimed_by": worker},
            {"$set": {"claimed_until": ts + timedelta(seconds=lease_s)}},
            return_document=ReturnDocument.AFTER,
        )
        return None if doc is None else _from_doc(Task, doc)

    async def release(self, task_id: str, worker: str) -> None:
        await self.col.update_one(
            {"_id": task_id, "claimed_by": worker},
            {"$set": {"claimed_by": None, "claimed_until": None}},
        )

    async def request_resume(self, task_id: str) -> None:
        result = await self.col.update_one({"_id": task_id}, {"$set": {"pending_resume": True}})
        if result.matched_count == 0:
            raise NotFound("task", task_id)

    async def request_cancel(self, task_id: str, by: str) -> Task:
        """Record a cancel request (first one wins) and return the task as it is now."""
        await self.col.update_one(
            {"_id": task_id, "cancel_requested_by": None}, {"$set": {"cancel_requested_by": by}}
        )
        return await self.get(task_id)

    async def unclaimed(
        self, statuses: Iterable[Status], *, now: datetime | None = None
    ) -> builtins.list[Task]:
        """Tasks in ``statuses`` that no live worker holds (for recovery after a crash)."""
        ts = now or utc_now()
        cursor = self.col.find(
            {
                "status": {"$in": [s.value for s in statuses]},
                "$or": [{"claimed_until": None}, {"claimed_until": {"$lt": ts}}],
            }
        ).sort([("created_at", ASCENDING), ("_id", ASCENDING)])
        return [_from_doc(Task, d) async for d in cursor]


# --- runs -------------------------------------------------------------------------------------


class RunRepo(_Repo):
    collection_name = "runs"

    async def insert(self, run: Run) -> None:
        await self.col.insert_one(_to_doc(run))

    async def get(self, run_id: str) -> Run:
        doc = await self.col.find_one({"_id": run_id})
        if doc is None:
            raise NotFound("run", run_id)
        return _from_doc(Run, doc)

    async def list_for_task(self, task_id: str) -> list[Run]:
        cursor = self.col.find({"task_id": task_id}).sort("attempt_no", ASCENDING)
        return [_from_doc(Run, d) async for d in cursor]

    async def _push(self, run_id: str, field: str, item: BaseModel) -> None:
        result = await self.col.update_one({"_id": run_id}, {"$push": {field: _bson(item)}})
        if result.matched_count == 0:
            raise NotFound("run", run_id)

    async def add_check(self, run_id: str, check: Check) -> None:
        await self._push(
            run_id, "checks", check.model_copy(update={"log_tail": self.redact(check.log_tail)})
        )

    async def add_artifact(self, run_id: str, artifact: Artifact) -> None:
        await self._push(run_id, "artifacts", artifact)

    async def add_fix_proposal(self, run_id: str, proposal: FixProposalRecord) -> None:
        await self._push(run_id, "fix_proposals", proposal)

    async def approve_fix_proposal(self, run_id: str, attempt: int) -> None:
        """Mark attempt ``attempt``'s pending out-of-scope proposal as approved by the human."""
        pending = {"p.attempt": attempt, "p.in_scope": False, "p.approved": False}
        result = await self.col.update_one(
            {"_id": run_id},
            {"$set": {"fix_proposals.$[p].approved": True}},
            array_filters=[pending],
        )
        if result.matched_count == 0:
            raise NotFound("run", run_id)

    async def set_fix_tree(self, run_id: str, attempt: int, tree: str) -> str:
        """Record the tree at the start of fix attempt ``attempt`` once; return the stored one."""
        key = f"fix_trees.{attempt}"
        doc = await self.col.find_one_and_update(
            {"_id": run_id, key: {"$exists": False}},
            {"$set": {key: tree}},
            projection={"fix_trees": 1},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            run = await self.get(run_id)  # raises NotFound for a missing run
            return run.fix_trees[str(attempt)]
        return str(doc["fix_trees"][str(attempt)])

    async def add_goose_session(self, run_id: str, session: str) -> None:
        """Remember a goose session name (idempotent), so the next turn can ``--resume`` it."""
        result = await self.col.update_one(
            {"_id": run_id}, {"$addToSet": {"goose_sessions": session}}
        )
        if result.matched_count == 0:
            raise NotFound("run", run_id)

    async def start_stage(self, run_id: str, stage: Stage, *, now: datetime | None = None) -> None:
        record = StageRecord(stage=stage, started_at=now or utc_now())
        result = await self.col.update_one(
            {
                "_id": run_id,
                "stage_history": {"$not": {"$elemMatch": {"outcome": StageOutcome.RUNNING.value}}},
            },
            {"$push": {"stage_history": _bson(record)}},
        )
        if result.matched_count == 0:
            if not await self._exists(run_id):
                raise NotFound("run", run_id)
            raise ConcurrentUpdate(f"run {run_id} already has an open stage")

    async def end_stage(
        self, run_id: str, stage: Stage, outcome: StageOutcome, *, now: datetime | None = None
    ) -> None:
        if outcome is StageOutcome.RUNNING:
            raise ValueError("cannot end a stage with outcome 'running'")
        result = await self.col.update_one(
            {
                "_id": run_id,
                "stage_history": {
                    "$elemMatch": {"stage": stage.value, "outcome": StageOutcome.RUNNING.value}
                },
            },
            {
                "$set": {
                    "stage_history.$.outcome": outcome.value,
                    "stage_history.$.ended_at": now or utc_now(),
                }
            },
        )
        if result.matched_count == 0:
            if not await self._exists(run_id):
                raise NotFound("run", run_id)
            raise ConcurrentUpdate(f"run {run_id} has no open {stage.value} stage")

    async def increment_fix_attempts(self, run_id: str) -> int:
        doc = await self.col.find_one_and_update(
            {"_id": run_id},
            {"$inc": {"fix_attempts": 1}},
            projection={"fix_attempts": 1},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            raise NotFound("run", run_id)
        return int(doc["fix_attempts"])

    async def update(self, run_id: str, **fields: Any) -> Run:
        if {"id", "_id"} & fields.keys():
            raise ValueError("id is immutable")
        if isinstance(fields.get("error"), str):
            fields["error"] = self.redact(fields["error"])
        update = _validated_set(Run, await self.get(run_id), fields)
        doc = await self.col.find_one_and_update(
            {"_id": run_id}, {"$set": update}, return_document=ReturnDocument.AFTER
        )
        if doc is None:
            raise NotFound("run", run_id)
        return _from_doc(Run, doc)


# --- interactions -----------------------------------------------------------------------------


class InteractionRepo(_Repo):
    collection_name = "interactions"

    def __init__(self, db: AsyncDatabase[Doc], redact: Redact | None = None) -> None:
        super().__init__(db, redact)
        self.events = EventRepo(db, redact)

    async def insert(self, interaction: Interaction) -> None:
        interaction = interaction.model_copy(
            update={
                "questions": [self.redact(q) for q in interaction.questions],
                "context": None
                if interaction.context is None
                else self.redact(interaction.context),
            }
        )
        doc = _to_doc(interaction)
        if interaction.is_open:
            doc["open_task_id"] = interaction.task_id
        await self.col.insert_one(doc)

    async def get(self, interaction_id: str) -> Interaction:
        doc = await self.col.find_one({"_id": interaction_id})
        if doc is None:
            raise NotFound("interaction", interaction_id)
        return _from_doc(Interaction, doc)

    async def open_for_task(self, task_id: str) -> Interaction | None:
        doc = await self.col.find_one({"open_task_id": task_id})
        return None if doc is None else _from_doc(Interaction, doc)

    async def last_answered(self, run_id: str, kind: InteractionKind) -> Interaction | None:
        """The run's most recently answered interaction of ``kind``."""
        doc = await self.col.find_one(
            {"run_id": run_id, "kind": kind.value, "answered_at": {"$ne": None}},
            sort=[("answered_at", DESCENDING)],
        )
        return None if doc is None else _from_doc(Interaction, doc)

    async def answer(
        self, interaction_id: str, answer: str, *, by: str, now: datetime | None = None
    ) -> Interaction:
        """Record the human's answer exactly once (compare-and-set on ``answered_at``)."""
        current = await self.get(interaction_id)
        if not current.is_open:
            raise AlreadyAnswered(f"interaction {interaction_id} already answered")
        done = current.answered(answer, by=by, now=now)
        doc = await self.col.find_one_and_update(
            {"_id": interaction_id, "answered_at": None},
            {
                "$set": {
                    "answer": done.answer,
                    "answered_by": done.answered_by,
                    "answered_at": done.answered_at,
                },
                "$unset": {"open_task_id": ""},
            },
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            raise AlreadyAnswered(f"interaction {interaction_id} already answered")
        await self.events.insert(
            Event.new(
                task_id=done.task_id,
                run_id=done.run_id,
                type="interaction_answered",
                payload={"interaction_id": done.id, "kind": done.kind.value, "by": by},
                now=done.answered_at,
            )
        )
        return _from_doc(Interaction, doc)


# --- facade -----------------------------------------------------------------------------------


class Repos:
    """All repositories over one database."""

    def __init__(self, db: AsyncDatabase[Doc], redact: Redact | None = None) -> None:
        """``redact``: the server's :class:`~fab.logging.Redactor` (configured secrets plus token
        patterns); without one, the token patterns alone still apply."""
        self.db = db
        self.tasks = TaskRepo(db, redact)
        self.runs = RunRepo(db, redact)
        self.interactions = InteractionRepo(db, redact)
        self.events = EventRepo(db, redact)

    async def ping(self) -> None:
        """Raise if MongoDB does not answer (``/readyz``)."""
        await self.db.command("ping")
