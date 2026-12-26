"""Task use cases for every channel (SPEC US-1, US-6; CLI, TUI and REST call only this).

The service never drives a run itself. It records what the human wants in MongoDB (a new queued
task, an answer, a decision, a cancel request, a retry) and the worker acts on it. A channel's
process therefore never blocks on goose, and any process can serve any channel.
"""

from __future__ import annotations

import contextlib

from fab.db.repos import AlreadyAnswered, ConcurrentUpdate, NotFound, Repos
from fab.domain.models import (
    Destination,
    Interaction,
    InteractionKind,
    Source,
    Status,
    Task,
    utc_now,
)
from fab.domain.transitions import TERMINAL
from fab.engine.graph import Engine, EngineError, encode_decision
from fab.stacks.registry import Registry, StackError

RETRYABLE = frozenset({Status.FAILED, Status.CANCELLED})


class TaskError(Exception):
    """A request that cannot be honoured; the message is meant for the user."""


class TaskNotFound(TaskError):
    pass


class TaskInvalid(TaskError):
    """The request itself is wrong (unknown stack, empty answer, ...)."""


class TaskConflict(TaskError):
    """The task is not in a state that allows the request."""


class TaskService:
    def __init__(self, repos: Repos, engine: Engine, *, registry: Registry | None = None) -> None:
        self.repos = repos
        self.engine = engine
        self.registry = registry

    # --- queries --------------------------------------------------------------------------------

    async def get(self, task_id: str) -> Task:
        try:
            return await self.repos.tasks.get(task_id)
        except NotFound:
            raise TaskNotFound(f"no task {task_id}") from None

    async def list(self, *, status: Status | None = None, limit: int = 100) -> list[Task]:
        return await self.repos.tasks.list(status=status, limit=limit)

    # --- commands -------------------------------------------------------------------------------

    async def submit(
        self,
        source: Source,
        destination: Destination,
        *,
        owner: str,
        summary: str | None = None,
        stack: str | None = None,
    ) -> Task:
        """Queue a new task. A forced stack must be enabled (US-1a: rejected before PLAN)."""
        if stack is not None and self.registry is not None:
            try:
                self.registry.get(stack)
            except StackError as exc:
                raise TaskInvalid(str(exc)) from None
        task = Task.new(
            source=source, destination=destination, owner=owner, summary=summary, stack=stack
        )
        await self.repos.tasks.insert(task)
        return task

    async def answer(self, task_id: str, text: str, *, by: str) -> Task:
        """Answer the task's open clarification; a worker then resumes the run."""
        it = await self._open(task_id)
        if it.kind is not InteractionKind.CLARIFICATION:
            raise TaskConflict(
                f"task {task_id} waits for a decision ({it.kind.value}), not an answer"
            )
        return await self._record(task_id, it, text, by)

    async def decide(
        self, task_id: str, *, approved: bool, by: str, comment: str | None = None
    ) -> Task:
        """Approve or reject the task's open approval (plan, scope expansion, flash)."""
        it = await self._open(task_id)
        if it.kind is InteractionKind.CLARIFICATION:
            raise TaskConflict(
                f"task {task_id} waits for an answer to its questions, not a decision"
            )
        return await self._record(task_id, it, encode_decision(approved, comment), by)

    async def cancel(self, task_id: str, *, by: str) -> Task:
        """Cancel a task. A running one is stopped by its worker (goose is killed); one that is
        queued or waits for a human is cancelled at once."""
        task = await self.get(task_id)
        if task.status in TERMINAL:
            raise TaskConflict(f"task {task_id} is already {task.status.value}")
        task = await self.repos.tasks.request_cancel(task_id, by)  # no worker claims it from now
        driven = task.claimed_until is not None and task.claimed_until > utc_now()
        if not driven and task.status not in TERMINAL:
            # it may end or move meanwhile; a worker then settles it from the cancel request
            with contextlib.suppress(EngineError, ConcurrentUpdate):
                await self.engine.cancel(task_id, by=task.cancel_requested_by or by)
        return await self.get(task_id)

    async def retry(self, task_id: str, *, by: str) -> Task:
        """Queue a failed or cancelled task again; the worker starts a new run (new run id)."""
        task = await self.get(task_id)
        if task.status not in RETRYABLE:
            raise TaskConflict(
                f"task {task_id} is {task.status.value}; only failed or cancelled tasks can be "
                "retried"
            )
        try:
            return await self.repos.tasks.transition(
                task_id,
                task.status,
                Status.QUEUED,
                run_id=task.current_run_id,
                cancel_requested_by=None,
                pending_resume=False,
            )
        except ConcurrentUpdate as exc:
            raise TaskConflict(str(exc)) from None

    # --- helpers --------------------------------------------------------------------------------

    async def _open(self, task_id: str) -> Interaction:
        await self.get(task_id)
        it = await self.repos.interactions.open_for_task(task_id)
        if it is None:
            raise TaskConflict(f"task {task_id} has no open question or approval")
        return it

    async def _record(self, task_id: str, it: Interaction, answer: str, by: str) -> Task:
        try:
            await self.repos.interactions.answer(it.id, answer, by=by)
        except AlreadyAnswered:
            raise TaskConflict(f"task {task_id}: this was already answered") from None
        except ValueError as exc:  # e.g. an empty answer
            raise TaskInvalid(str(exc)) from None
        await self.repos.tasks.request_resume(task_id)
        return await self.get(task_id)
