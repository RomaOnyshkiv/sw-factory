"""``GET /stacks``: supported stacks and whether their toolchain is installed here."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from fab.stacks.base import doctor

router = APIRouter(tags=["stacks"])


class StackOut(BaseModel):
    id: str
    available: bool
    missing_tools: list[str]


@router.get("/stacks", summary="List stacks and their toolchain availability")
async def list_stacks(request: Request) -> list[StackOut]:
    reports = [doctor(p) for p in request.app.state.runtime.registry.profiles.values()]
    return [StackOut(id=r.stack, available=r.ok, missing_tools=list(r.missing)) for r in reports]
