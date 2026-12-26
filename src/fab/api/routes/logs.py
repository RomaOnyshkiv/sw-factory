"""Run logs (text tail or SSE follow) and artifact downloads (SPEC §4, T15)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse

from fab.api.problems import Problem
from fab.db.repos import NotFound
from fab.domain.models import Run, Task
from fab.domain.transitions import TERMINAL
from fab.logging import Redactor, read_from, read_tail, run_log_path
from fab.runtime import Runtime

log = logging.getLogger("fab.api")
router = APIRouter(tags=["logs"])

POLL_S = 0.5
HEARTBEAT_S = 15.0
DEFAULT_TAIL = 200
MAX_TAIL = 10_000


def _runtime(request: Request) -> Runtime:
    return request.app.state.runtime  # type: ignore[no-any-return]


def _root(request: Request) -> Path:
    return Path(request.app.state.settings.workspace_root).expanduser().resolve()


def _redactor(request: Request) -> Redactor:
    return request.app.state.redactor  # type: ignore[no-any-return]


async def _run(request: Request, task_id: str, run_id: str | None) -> tuple[Task, Run | None]:
    rt = _runtime(request)
    task = await rt.service.get(task_id)
    wanted = run_id or task.current_run_id
    if wanted is None:
        return task, None
    try:
        run = await rt.repos.runs.get(wanted)
    except NotFound:
        run = None
    if run is None or run.task_id != task.id:
        raise Problem(404, f"task {task_id} has no run {wanted}")
    return task, run


@router.get(
    "/tasks/{task_id}/logs",
    summary="The run log: a text tail, or with follow=1 a Server-Sent Events stream",
    response_class=PlainTextResponse,
    response_model=None,
    responses={200: {"content": {"text/plain": {}, "text/event-stream": {}}}},
)
async def get_logs(
    request: Request,
    task_id: str,
    follow: bool = False,
    tail: Annotated[int, Query(ge=0, le=MAX_TAIL)] = DEFAULT_TAIL,
    run: Annotated[str | None, Query(pattern=r"^r_[a-z0-9]{8}$")] = None,
) -> PlainTextResponse | StreamingResponse:
    task, found = await _run(request, task_id, run)
    redact = _redactor(request)
    path = run_log_path(_root(request), task.id, found.id) if found else None
    if not follow:
        lines, _ = await asyncio.to_thread(read_tail, path, tail) if path else ([], 0)
        body = "".join(f"{redact(line)}\n" for line in lines)
        return PlainTextResponse(body, headers={"X-Content-Type-Options": "nosniff"})
    return StreamingResponse(
        _follow(request, task.id, found.id if found else None, tail),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _follow(
    request: Request, task_id: str, run_id: str | None, tail: int
) -> AsyncIterator[str]:
    """Tail first, then new lines as they are written; ends with ``event: end`` once the run is
    over (the task is terminal or a newer run took over)."""
    rt, redact, root = _runtime(request), _redactor(request), _root(request)
    offset = 0
    path: Path | None = None
    last_sent = time.monotonic()
    while True:
        task = await rt.repos.tasks.get(task_id)
        if run_id is None:
            run_id = task.current_run_id
        if run_id is not None and path is None:
            path = run_log_path(root, task_id, run_id)
            lines, offset = await asyncio.to_thread(read_tail, path, tail, complete=True)
            for line in lines:
                yield _event(redact(line))
        lines = []
        if path is not None:
            lines, offset = await asyncio.to_thread(read_from, path, offset)
            for line in lines:
                yield _event(redact(line))
        if lines:
            last_sent = time.monotonic()
        over = task.status in TERMINAL or (run_id is not None and task.current_run_id != run_id)
        if over and not lines:
            yield f"event: end\ndata: {task.status.value}\n\n"
            return
        if time.monotonic() - last_sent >= HEARTBEAT_S:
            last_sent = time.monotonic()
            yield ": keep-alive\n\n"
        if await request.is_disconnected():
            return
        await asyncio.sleep(POLL_S)


def _event(line: str) -> str:
    return f"data: {line}\n\n"


@router.get(
    "/tasks/{task_id}/artifacts/{name}",
    summary="Download a build artifact of the task's run",
    response_class=FileResponse,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def get_artifact(
    request: Request,
    task_id: str,
    name: str,
    run: Annotated[str | None, Query(pattern=r"^r_[a-z0-9]{8}$")] = None,
) -> FileResponse:
    task, found = await _run(request, task_id, run)
    artifact = next((a for a in (found.artifacts if found else []) if a.name == name), None)
    if found is None or artifact is None:
        raise Problem(404, f"run has no artifact {name!r}")
    base = _root(request) / task.id
    path = await asyncio.to_thread(Path(artifact.path).resolve)
    if not path.is_relative_to(base):
        log.warning("artifact %s of run %s points outside %s: %s", name, found.id, base, path)
        raise Problem(404, f"run has no artifact {name!r}")
    if not await asyncio.to_thread(path.is_file):
        raise Problem(410, f"artifact {name!r} is no longer on disk", kind="gone")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=artifact.name,
        headers={"X-Content-Type-Options": "nosniff"},
    )
