"""The goose_runner shim (SPEC §3 "RemoteGooseExecutor").

It runs inside the goose container, next to goose and the stack toolchains, and does only three
things for the fabric, each behind a shared bearer token (``FAB_RUNNER_TOKEN``):

- ``POST /run``: one ``goose run`` turn. The shim builds the command itself, so this endpoint can
  start goose and nothing else.
- ``POST /exec``: one check command, as an argument list (never a shell string).
- ``POST /cancel``: stop a running job (SIGTERM, then SIGKILL after a grace period).

Both ``/run`` and ``/exec`` stream NDJSON: ``{"type": "line", "text": ...}`` for each output line,
``{"type": "ping"}`` every few seconds while the child is quiet, and a final
``{"type": "end", "outcome": ..., "exit_code": ..., "note": ...}``. If the fabric disconnects,
the job's whole process group is killed. Working directories and prompt files must be inside
``FAB_WORKSPACE_ROOT`` (the volume shared with the fabric, mounted at the same path in both
containers). Children get the shim's environment without any ``FAB_*`` variable, so the token
never reaches goose or a check.

Run it with ``uvicorn --factory goose_runner.app:create_app_from_env``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from fab.goose.command import goose_command
from fab.proc import ProcessResult, run_process

PING_S = 10.0
MAX_TIMEOUT_S = 24 * 3600.0
JOB_ID = r"^[A-Za-z0-9_-]{1,64}$"
NAME = r"^[A-Za-z0-9_.:/-]{1,128}$"


class RunIn(BaseModel):
    id: str = Field(pattern=JOB_ID)
    session: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")
    prompt_file: str
    cwd: str
    resume: bool = False
    provider: str | None = Field(default=None, pattern=NAME)
    model: str | None = Field(default=None, pattern=NAME)
    max_turns: int | None = Field(default=None, ge=1, le=10_000)
    timeout_s: float = Field(gt=0, le=MAX_TIMEOUT_S)


class ExecIn(BaseModel):
    id: str = Field(pattern=JOB_ID)
    argv: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=256
    )
    cwd: str
    timeout_s: float = Field(gt=0, le=MAX_TIMEOUT_S)


class CancelIn(BaseModel):
    id: str = Field(pattern=JOB_ID)


class WhichIn(BaseModel):
    tools: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.+-]{1,64}$")]] = Field(max_length=64)


class Runner:
    def __init__(
        self, *, token: str, workspace_root: Path, goose_bin: str, kill_grace_s: float
    ) -> None:
        if len(token) < 16:
            raise ValueError("FAB_RUNNER_TOKEN must be at least 16 characters")
        self.token = token.encode()
        self.root = workspace_root.resolve()
        self.goose_bin = goose_bin
        self.kill_grace_s = kill_grace_s
        self.jobs: dict[str, asyncio.Event] = {}

    def inside(self, raw: str, what: str) -> Path:
        path = Path(raw)
        if not path.is_absolute() or "\x00" in raw:
            raise HTTPException(422, f"{what} must be an absolute path")
        resolved = path.resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise HTTPException(403, f"{what} must be inside the workspace root {self.root}")
        return resolved

    def stream(self, job: str, argv: list[str], cwd: Path, timeout_s: float) -> StreamingResponse:
        if job in self.jobs:
            raise HTTPException(409, f"job {job} is already running")
        cancel = asyncio.Event()
        self.jobs[job] = cancel
        return StreamingResponse(
            self._events(job, argv, cwd, timeout_s, cancel), media_type="application/x-ndjson"
        )

    async def _events(
        self, job: str, argv: list[str], cwd: Path, timeout_s: float, cancel: asyncio.Event
    ) -> AsyncIterator[bytes]:
        lines: asyncio.Queue[str] = asyncio.Queue()
        child = asyncio.create_task(
            run_process(
                argv,
                cwd,
                timeout_s=timeout_s,
                on_output=lines.put_nowait,
                cancel=cancel,
                kill_grace_s=self.kill_grace_s,
            )
        )
        try:
            while True:
                getter = asyncio.create_task(lines.get())
                done, _ = await asyncio.wait(
                    {getter, child}, timeout=PING_S, return_when="FIRST_COMPLETED"
                )
                if getter in done:
                    yield _event(type="line", text=getter.result())
                    continue
                getter.cancel()
                if child in done:
                    while not lines.empty():
                        yield _event(type="line", text=lines.get_nowait())
                    result: ProcessResult = child.result()
                    yield _event(
                        type="end",
                        outcome=result.outcome.value,
                        exit_code=result.exit_code,
                        note=result.note,
                    )
                    return
                yield _event(type="ping")
        finally:
            # the fabric went away (or we are done): never leave the child running
            if not child.done():
                child.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await child
            self.jobs.pop(job, None)


def _event(**fields: Any) -> bytes:
    return (json.dumps(fields) + "\n").encode()


def create_app(
    *, token: str, workspace_root: Path, goose_bin: str = "goose", kill_grace_s: float = 10
) -> FastAPI:
    runner = Runner(
        token=token, workspace_root=workspace_root, goose_bin=goose_bin, kill_grace_s=kill_grace_s
    )
    app = FastAPI(title="goose_runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runner = runner

    def authorised(request: Request) -> None:
        header = request.headers.get("authorization", "")
        scheme, _, key = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(key.encode(), runner.token):
            raise HTTPException(401, "a valid runner token is required")

    guard = [Depends(authorised)]

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "goose": shutil.which(runner.goose_bin) is not None}

    @app.post("/run", dependencies=guard)
    async def run(body: RunIn) -> StreamingResponse:
        cwd = runner.inside(body.cwd, "cwd")
        prompt = runner.inside(body.prompt_file, "prompt_file")
        argv = goose_command(
            runner.goose_bin,
            body.session,
            prompt,
            resume=body.resume,
            provider=body.provider,
            model=body.model,
            max_turns=body.max_turns,
        )
        return runner.stream(body.id, argv, cwd, body.timeout_s)

    @app.post("/exec", dependencies=guard)
    async def exec_(body: ExecIn) -> StreamingResponse:
        cwd = runner.inside(body.cwd, "cwd")
        return runner.stream(body.id, body.argv, cwd, body.timeout_s)

    @app.post("/cancel", dependencies=guard)
    async def cancel(body: CancelIn) -> dict[str, str]:
        event = runner.jobs.get(body.id)
        if event is None:
            raise HTTPException(404, f"no running job {body.id}")
        event.set()
        return {"id": body.id, "status": "cancelling"}

    @app.post("/which", dependencies=guard)
    async def which(body: WhichIn) -> dict[str, list[str]]:
        return {"missing": [tool for tool in body.tools if shutil.which(tool) is None]}

    return app


def create_app_from_env() -> FastAPI:
    token = os.environ.get("FAB_RUNNER_TOKEN", "")
    if not token:
        raise SystemExit("FAB_RUNNER_TOKEN is not set")
    return create_app(
        token=token,
        workspace_root=Path(os.environ.get("FAB_WORKSPACE_ROOT", "/workspaces")),
        goose_bin=os.environ.get("FAB_GOOSE_BIN", "goose"),
    )
