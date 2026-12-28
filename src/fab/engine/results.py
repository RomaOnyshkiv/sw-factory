"""What stage functions receive and return. Kept free of LangGraph types."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol


class StageFailed(Exception):
    """A stage cannot go on for a reason the user must see as-is (bad input, missing toolchain,
    goose gave up). Unlike any other exception it is not reported as a crash."""


@dataclass(frozen=True)
class StageContext:
    task_id: str
    run_id: str
    answer: str | None = None
    """The human's answer to this stage's last clarification, if it is being resumed."""
    feedback: str | None = None
    """PLAN only: why the human rejected the previous plan."""
    fix_attempt: int = 0
    """FIX only: 1-based attempt number."""
    verify_report: str | None = None
    """FIX only: what failed in the last VERIFY."""
    scope_approved: bool = False
    """FIX only: the human approved the out-of-scope proposal."""
    cancel: asyncio.Event | None = field(default=None, compare=False)
    """Set when the run is cancelled: goose and running checks are killed."""


@dataclass(frozen=True)
class Done:
    summary: str = ""


@dataclass(frozen=True)
class NeedInput:
    questions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NeedScopeApproval:
    proposal: str


@dataclass(frozen=True)
class VerifyReport:
    passed: bool
    report: str = ""


@dataclass(frozen=True)
class NeedFlashApproval:
    """VERIFY passed every other check and would now write to the board (SPEC §2a, T31)."""

    plan_id: str
    plan: str


APPROVE = "approve"
REJECT = "reject"


def encode_decision(approved: bool, comment: str | None) -> str:
    """How an approve/reject answer is stored on an interaction."""
    if approved:
        return APPROVE
    return f"{REJECT}: {comment.strip()}" if comment and comment.strip() else REJECT


def decode_decision(answer: str) -> tuple[bool, str | None]:
    if answer == APPROVE:
        return True, None
    _, _, comment = answer.partition(":")
    return False, comment.strip() or None


class Stages(Protocol):
    """Stage implementations plugged into the graph (goose-backed from T9 on)."""

    async def plan(self, ctx: StageContext) -> Done | NeedInput: ...
    async def build(self, ctx: StageContext) -> Done | NeedInput: ...
    async def verify(self, ctx: StageContext) -> VerifyReport | NeedFlashApproval: ...
    async def fix(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval: ...
    async def deliver(self, ctx: StageContext) -> Done: ...
    async def cleanup(self, ctx: StageContext) -> None:
        """The run failed or was cancelled: release its workspace (DELIVER releases its own)."""
        ...
