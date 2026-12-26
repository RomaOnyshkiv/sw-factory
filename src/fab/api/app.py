"""FastAPI application: ``/api/v1`` behind bearer keys, plus unauthenticated probes.

``create_app`` serves an existing :class:`~fab.runtime.Runtime`; ``fab --serve`` (T16) builds the
runtime, runs its worker beside the app and owns their lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from fab import __version__
from fab.api import problems
from fab.api.auth import authenticate
from fab.api.problems import problem_response
from fab.api.routes import logs, stacks, tasks
from fab.config import Settings
from fab.logging import Redactor
from fab.runtime import Runtime

log = logging.getLogger("fab.api")

API_PREFIX = "/api/v1"
READY_TIMEOUT_S = 2.0


async def _require_key(request: Request) -> None:
    settings: Settings = request.app.state.settings
    request.state.caller = authenticate(request, settings.api_keys)


def create_app(runtime: Runtime, settings: Settings) -> FastAPI:
    app = FastAPI(
        title="fab",
        version=__version__,
        description="Software factory: plan -> build -> verify, with a human in the loop.",
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.runtime = runtime
    app.state.settings = settings
    app.state.redactor = Redactor.from_settings(settings)
    problems.install(app)

    api = APIRouter(prefix=API_PREFIX, dependencies=[Depends(_require_key)])
    api.include_router(tasks.router)
    api.include_router(stacks.router)
    api.include_router(logs.router)
    app.include_router(api)

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = tasks.add_schemas(
                get_openapi(
                    title=app.title,
                    version=app.version,
                    description=app.description,
                    routes=app.routes,
                )
            )
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    @app.get("/healthz", tags=["probes"], summary="The process is up")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/readyz",
        tags=["probes"],
        summary="MongoDB (and in docker/k8s the goose runner) answer",
        response_model=None,
    )
    async def readyz(request: Request) -> JSONResponse | dict[str, str]:
        try:
            await asyncio.wait_for(runtime.repos.ping(), READY_TIMEOUT_S)
        except Exception as exc:  # any failure means "not ready"
            log.warning("readyz: MongoDB is not reachable: %s", type(exc).__name__)
            return problem_response(request, 503, "MongoDB is not reachable", kind="not-ready")
        if runtime.runner is not None and not await runtime.runner.healthy():
            log.warning("readyz: the goose runner is not reachable")
            return problem_response(
                request, 503, "the goose runner is not reachable", kind="not-ready"
            )
        return {"status": "ready"}

    return app
