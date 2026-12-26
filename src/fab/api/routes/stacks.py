"""``GET /stacks``: supported stacks and whether their toolchain is installed where checks run
(this machine in local mode, the goose container in docker/k8s)."""

from __future__ import annotations

import inspect

from fastapi import APIRouter, Request
from pydantic import BaseModel

from fab.stacks.base import DoctorReport

router = APIRouter(tags=["stacks"])


class StackOut(BaseModel):
    id: str
    available: bool
    missing_tools: list[str]


@router.get("/stacks", summary="List stacks and their toolchain availability")
async def list_stacks(request: Request) -> list[StackOut]:
    runtime = request.app.state.runtime
    reports: list[DoctorReport] = []
    for profile in runtime.registry.profiles.values():
        checked = runtime.toolchain_check(profile)
        reports.append(await checked if inspect.isawaitable(checked) else checked)
    return [StackOut(id=r.stack, available=r.ok, missing_tools=list(r.missing)) for r in reports]
