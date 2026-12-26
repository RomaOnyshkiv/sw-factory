"""The worker: takes tasks off the queue and drives their runs (SPEC §5 engine/worker.py).

- **Claims are atomic leases in MongoDB** (``TaskRepo.claim``), so several workers, even in
  different processes, never drive the same task. The lease is renewed by a heartbeat while the
  run is driven, and released when the run waits for a human or ends.
- **Concurrency:** at most ``max_concurrent`` runs at a time (``FAB_MAX_CONCURRENT_RUNS``,
  default 1). A run that waits for a human returns from the engine, so it frees its slot. Once
  the answer is in (``Task.pending_resume``) any worker can claim it again and resume it.
- **Cancel:** the heartbeat watches ``Task.cancel_requested_by`` and sets the run's cancel event.
  goose and running checks are then killed, and the engine ends the run as ``cancelled``.
- **Recovery** on start: runs whose worker died mid-stage (active status, expired lease) are
  ended as failed with a clear reason (retry them), and answers that never got their resume flag
  get it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import socket
import time
from typing import Any

from fab.db.repos import Repos
from fab.domain.models import Status, Task
from fab.domain.transitions import HUMAN_WAIT, TERMINAL
from fab.engine.cancel import CancelBoard
from fab.engine.graph import Engine, EngineError

log = logging.getLogger("fab.worker")

ACTIVE = frozenset(
    {Status.PLANNING, Status.BUILDING, Status.VERIFYING, Status.FIXING, Status.DELIVERING}
)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"


class Worker:
    def __init__(
        self,
        repos: Repos,
        engine: Engine,
        cancels: CancelBoard,
        *,
        worker_id: str | None = None,
        max_concurrent: int = 1,
        lease_s: float = 60.0,
        heartbeat_s: float = 5.0,
        poll_s: float = 1.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if heartbeat_s >= lease_s:
            raise ValueError("the heartbeat must be shorter than the lease")
        self.repos = repos
        self.engine = engine
        self.cancels = cancels
        self.worker_id = worker_id or default_worker_id()
        self.max_concurrent = max_concurrent
        self.lease_s = lease_s
        self.heartbeat_s = heartbeat_s
        self.poll_s = poll_s
        self._running: dict[str, asyncio.Task[None]] = {}

    @property
    def running(self) -> list[str]:
        """Task ids this worker is driving right now."""
        return list(self._running)

    # --- loop -----------------------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Recover, then claim work until ``stop`` is set; running runs are allowed to finish."""
        await self.recover()
        while not stop.is_set():
            await self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)
        await self.wait_idle()

    async def tick(self) -> int:
        """Claim tasks while there are free slots; returns how many were started."""
        self._reap()
        started = 0
        while len(self._running) < self.max_concurrent:
            task = await self.repos.tasks.claim(self.worker_id, lease_s=self.lease_s)
            if task is None:
                break
            self._running[task.id] = asyncio.create_task(self._drive(task), name=f"fab-{task.id}")
            started += 1
        return started

    async def wait_idle(self) -> None:
        while self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)
            self._reap()

    async def drain(self, *, timeout_s: float = 60.0) -> None:
        """Process until nothing is left to claim and nothing runs (tests, one-shot CLI)."""
        deadline = time.monotonic() + timeout_s
        while True:
            await self.tick()
            if not self._running:
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"worker still busy with {self.running} after {timeout_s:g}s")
            await asyncio.wait(list(self._running.values()), timeout=self.poll_s)
            self._reap()

    async def stop(
        self,
        stop: asyncio.Event,
        runner: asyncio.Task[None],
        *,
        grace_s: float,
        force: asyncio.Event | None = None,
    ) -> None:
        """Shut down: stop claiming, give running runs ``grace_s`` to finish, then abort them.

        An aborted run is ended ``failed`` at once ("retry the task"); goose and running checks
        are killed by the cancellation. Tasks waiting for a human are untouched.
        """
        stop.set()
        waits: set[asyncio.Future[Any]] = {asyncio.ensure_future(asyncio.shield(runner))}
        if force is not None:
            waits.add(asyncio.ensure_future(force.wait()))
        _, pending = await asyncio.wait(waits, timeout=grace_s, return_when=asyncio.FIRST_COMPLETED)
        for fut in pending:
            fut.cancel()
        if runner.done():
            return
        aborted = list(self._running)
        for job in self._running.values():
            job.cancel()
        await asyncio.gather(*self._running.values(), return_exceptions=True)
        self._reap()
        runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner
        for task_id in aborted:
            task = await self.repos.tasks.get(task_id)
            log.warning("aborted the run of task %s (%s) on shutdown", task_id, task.status.value)
            await self.engine.abandon(
                task_id, f"fab was stopped while the task was {task.status.value}; retry the task"
            )
            await self.repos.tasks.release(task_id, self.worker_id)

    # --- recovery -------------------------------------------------------------------------------

    async def recover(self) -> None:
        for task in await self.repos.tasks.unclaimed(ACTIVE):
            log.warning("task %s was left %s by a stopped worker", task.id, task.status.value)
            await self.engine.abandon(
                task.id,
                f"the worker stopped while the task was {task.status.value}; retry the task",
            )
        for task in await self.repos.tasks.unclaimed(HUMAN_WAIT):
            answered = await self.repos.interactions.open_for_task(task.id) is None
            if answered and not task.pending_resume:
                await self.repos.tasks.request_resume(task.id)

    # --- one task -------------------------------------------------------------------------------

    async def _drive(self, task: Task) -> None:
        heartbeat = asyncio.create_task(self._heartbeat(task.id))
        try:
            if task.status is Status.QUEUED:
                await self.engine.start(task.id)
            else:
                await self.engine.resume(task.id)
        except EngineError as exc:  # the task changed under us (cancelled, answered twice, ...)
            log.info("task %s skipped: %s", task.id, exc)
        except Exception:
            log.exception("run of task %s crashed", task.id)
            await self.engine.abandon(task.id, "the run crashed in the engine; see the fabric log")
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            await self._settle(task.id)

    async def _heartbeat(self, task_id: str) -> None:
        while True:
            task = await self.repos.tasks.renew(task_id, self.worker_id, lease_s=self.lease_s)
            if task is None:  # pragma: no cover - lease taken over: only after a long stall
                log.warning("lost the lease on task %s", task_id)
                return
            if task.cancel_requested_by is not None and task.current_run_id is not None:
                self.cancels.cancel(task.current_run_id)
            await asyncio.sleep(self.heartbeat_s)

    async def _settle(self, task_id: str) -> None:
        """After the engine returned: honour a cancel that arrived meanwhile, then release."""
        task = await self.repos.tasks.get(task_id)
        if task.cancel_requested_by is not None and task.status not in TERMINAL:
            await self.engine.cancel(task_id, by=task.cancel_requested_by)
        if task.current_run_id is not None and task.status in TERMINAL:
            self.cancels.drop(task.current_run_id)
        await self.repos.tasks.release(task_id, self.worker_id)

    def _reap(self) -> None:
        for task_id, job in list(self._running.items()):
            if job.done():
                del self._running[task_id]
