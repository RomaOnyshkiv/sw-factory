"""Task endpoints (SPEC §4 REST API); every one is a thin call into :class:`TaskService`."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile

from fab.api.auth import Caller
from fab.api.problems import Problem
from fab.api.uploads import UploadError, discard, store
from fab.domain.models import (
    Destination,
    DestinationType,
    Interaction,
    Run,
    Source,
    SourceType,
    Status,
    Task,
)
from fab.integrations.sources import MAX_FILE_BYTES, MAX_MARKDOWN_CHARS
from fab.runtime import Runtime
from fab.services.tasks import TaskService

MAX_ANSWER_CHARS = 100_000
MAX_FORM_OVERHEAD = 64 * 1024


def caller(request: Request) -> Caller:
    return request.state.caller  # type: ignore[no-any-return]  # set by the auth dependency


CallerDep = Annotated[Caller, Depends(caller)]
router = APIRouter(tags=["tasks"])


# --- bodies and responses -----------------------------------------------------------------------


class SourceIn(BaseModel):
    type: Literal["prompt", "jira", "file"]
    value: str = Field(min_length=1, max_length=MAX_MARKDOWN_CHARS)


class DestinationIn(BaseModel):
    type: DestinationType
    value: str = Field(min_length=1, max_length=4096)


class TaskCreate(BaseModel):
    source: SourceIn
    destination: DestinationIn
    stack: str | None = Field(default=None, max_length=64)
    summary: str | None = Field(default=None, max_length=200)
    """Short text the branch name is made from; defaults to the prompt's first line."""


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=MAX_ANSWER_CHARS)


class RejectIn(BaseModel):
    comment: str | None = Field(default=None, max_length=MAX_ANSWER_CHARS)


class TaskRow(BaseModel):
    """One ``id | task | status | run id`` row."""

    id: str
    task: str
    status: Status
    run_id: str | None


class TaskDetail(BaseModel):
    task: Task
    run: Run | None
    interaction: Interaction | None
    """The open question or approval, if the task waits for a human."""


_CREATE_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/TaskCreate"}},
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file", "destination_type", "destination"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "destination_type": {"type": "string", "enum": ["repo", "local"]},
                        "destination": {"type": "string"},
                        "stack": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                }
            },
        },
    }
}


# --- helpers --------------------------------------------------------------------------------------


def _runtime(request: Request) -> Runtime:
    return request.app.state.runtime  # type: ignore[no-any-return]


def _service(request: Request) -> TaskService:
    return _runtime(request).service


async def _detail(request: Request, task: Task) -> TaskDetail:
    repos = _runtime(request).repos
    run = await repos.runs.get(task.current_run_id) if task.current_run_id else None
    return TaskDetail(
        task=task, run=run, interaction=await repos.interactions.open_for_task(task.id)
    )


def _invalid(exc: ValidationError | ValueError, what: str) -> Problem:
    if isinstance(exc, ValidationError):
        msg = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
    else:
        msg = str(exc)
    return Problem(422, f"invalid {what}: {msg}", kind="validation")


def _destination(kind: str, value: str) -> Destination:
    try:
        return Destination(type=DestinationType(kind), value=value)
    except (ValidationError, ValueError) as exc:
        raise _invalid(exc, "destination") from None


def _source(body: SourceIn) -> Source:
    if body.type == "file":
        raise Problem(
            422,
            "a file source must be uploaded: send multipart/form-data with a 'file' part "
            "(the server does not read paths named by the client)",
            kind="validation",
        )
    try:
        return Source.prompt(body.value) if body.type == "prompt" else Source.jira(body.value)
    except (ValidationError, ValueError) as exc:
        raise _invalid(exc, "source") from None


async def _from_json(request: Request) -> TaskCreate:
    try:
        return TaskCreate.model_validate_json(await request.body())
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None


async def _from_form(request: Request) -> tuple[Source, TaskCreate]:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_FILE_BYTES + MAX_FORM_OVERHEAD:
        raise Problem(413, f"the request exceeds {MAX_FILE_BYTES // (1024 * 1024)} MiB")
    async with request.form(max_files=1, max_fields=8) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise Problem(422, "multipart requests need a 'file' part", kind="validation")
        fields = {
            k: v
            for k in ("destination_type", "destination", "stack", "summary")
            if isinstance(v := form.get(k), str) and v.strip()
        }
        if "destination_type" not in fields or "destination" not in fields:
            raise Problem(
                422,
                "multipart requests need 'destination_type' and 'destination' fields",
                kind="validation",
            )
        dest = _destination(fields["destination_type"], fields["destination"])
        root = request.app.state.settings.workspace_root
        try:
            path = await asyncio.to_thread(store, root, upload.filename, upload.file)
        except UploadError as exc:
            raise Problem(exc.status, str(exc)) from None
    body = TaskCreate(
        source=SourceIn(type="file", value=str(path)),
        destination=DestinationIn(type=dest.type, value=dest.value),
        stack=fields.get("stack"),
        summary=fields.get("summary"),
    )
    return Source.file(str(path)), body


# --- routes ---------------------------------------------------------------------------------------


@router.post(
    "/tasks",
    status_code=201,
    summary="Submit a task (JSON, or multipart with a requirements file)",
    openapi_extra=_CREATE_BODY,
    responses={201: {"model": TaskDetail}},
)
async def create_task(request: Request, response: Response, who: CallerDep) -> TaskDetail:
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype == "multipart/form-data":
        source, body = await _from_form(request)
    elif ctype in ("application/json", ""):
        body = await _from_json(request)
        source = _source(body.source)
    else:
        raise Problem(415, f"unsupported content type {ctype!r}: use JSON or multipart/form-data")
    try:
        destination = _destination(body.destination.type, body.destination.value)
        task = await _service(request).submit(
            source, destination, owner=who.user, summary=body.summary, stack=body.stack
        )
    except BaseException:
        if source.type is SourceType.FILE:  # the upload has no task: don't keep it
            await asyncio.to_thread(discard, Path(source.ref))
        raise
    response.headers["Location"] = str(request.url_for("get_task", task_id=task.id))
    return await _detail(request, task)


@router.get("/tasks", summary="List tasks, newest first")
async def list_tasks(
    request: Request,
    status: Status | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[TaskRow]:
    tasks = await _service(request).list(status=status, limit=limit)
    return [
        TaskRow(id=t.id, task=t.short_name, status=t.status, run_id=t.current_run_id) for t in tasks
    ]


@router.get("/tasks/{task_id}", summary="A task with its current run and open interaction")
async def get_task(request: Request, task_id: str) -> TaskDetail:
    return await _detail(request, await _service(request).get(task_id))


@router.post("/tasks/{task_id}/answer", summary="Answer the task's open questions")
async def answer(request: Request, task_id: str, body: AnswerIn, who: CallerDep) -> TaskDetail:
    task = await _service(request).answer(task_id, body.answer, by=who.user)
    return await _detail(request, task)


@router.post("/tasks/{task_id}/approve", summary="Approve the open plan / scope / flash request")
async def approve(request: Request, task_id: str, who: CallerDep) -> TaskDetail:
    task = await _service(request).decide(task_id, approved=True, by=who.user)
    return await _detail(request, task)


@router.post("/tasks/{task_id}/reject", summary="Reject the open approval, with a comment")
async def reject(
    request: Request, task_id: str, who: CallerDep, body: RejectIn | None = None
) -> TaskDetail:
    comment = body.comment if body else None
    task = await _service(request).decide(task_id, approved=False, by=who.user, comment=comment)
    return await _detail(request, task)


@router.post("/tasks/{task_id}/cancel", summary="Cancel a task (a running goose is stopped)")
async def cancel(request: Request, task_id: str, who: CallerDep) -> TaskDetail:
    return await _detail(request, await _service(request).cancel(task_id, by=who.user))


@router.post("/tasks/{task_id}/retry", summary="Queue a failed or cancelled task again (new run)")
async def retry(request: Request, task_id: str, who: CallerDep) -> TaskDetail:
    return await _detail(request, await _service(request).retry(task_id, by=who.user))


def add_schemas(openapi: dict[str, Any]) -> dict[str, Any]:
    """Register :class:`TaskCreate` (and its parts) for the hand-written ``POST /tasks`` body."""
    schema = TaskCreate.model_json_schema(ref_template="#/components/schemas/{model}")
    components = openapi.setdefault("components", {}).setdefault("schemas", {})
    components.update(schema.pop("$defs", {}))
    components["TaskCreate"] = schema
    return openapi
