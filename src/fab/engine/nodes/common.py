"""Helpers shared by the goose-backed stages: goose turns, workspace, stack, failure reports."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.models import Check, Run, Stage, Task
from fab.engine import test_guard
from fab.engine.checks import summarize
from fab.engine.results import StageFailed
from fab.goose.executor import GooseExecutor, GooseRequest, GooseStatus
from fab.goose.protocol import Questions, Signal, StageDone

log = logging.getLogger("fab.goose")


def session_name(run_id: str, stage: Stage) -> str:
    """The goose session of ``stage`` in run ``run_id``; every turn of the stage resumes it."""
    return f"fab-{run_id}-{stage.value}"


async def goose_turn(
    repos: Repos,
    executor: GooseExecutor,
    *,
    run_id: str,
    stage: Stage,
    workspace: Path,
    prompt: str,
    resume: bool,
    cancel: asyncio.Event | None = None,
) -> Signal:
    """Run one turn and return its signal; any goose failure becomes a :class:`StageFailed`."""
    session = session_name(run_id, stage)
    request = GooseRequest(
        stage=stage, prompt=prompt, workspace=workspace, session=session, resume=resume
    )
    raise_if_cancelled(cancel)
    result = await executor.run(
        request, on_output=lambda line: log.debug("%s", line), cancel=cancel
    )
    await repos.runs.add_goose_session(run_id, session)
    if result.status is not GooseStatus.OK or result.signal is None:
        raise StageFailed(f"goose {result.status.value}: {result.error or 'no result'}")
    return result.signal


def done_or_questions(signal: Signal, stage: Stage) -> Questions | StageDone:
    if isinstance(signal, Questions | StageDone):
        return signal
    raise StageFailed(  # pragma: no cover - the protocol only allows fix_proposal in FIX
        f"goose sent {type(signal).__name__} during {stage.value}"
    )


def workspace_of(run: Run) -> Path:
    if run.workspace_path is None:
        raise StageFailed("the run has no workspace: PLAN did not prepare one")
    workspace = Path(run.workspace_path)
    if not workspace.is_dir():
        raise StageFailed(f"the run's workspace {workspace} no longer exists")
    return workspace


def stack_of(task: Task) -> str:
    if not task.stack:
        raise StageFailed("the task has no stack: PLAN did not settle one")
    return task.stack


def failure_report(checks: Iterable[Check], guard_problems: list[str]) -> str:
    """Failed checks plus test-guard violations, as one markdown report for goose."""
    checks = list(checks)
    parts = []
    if any(not check.passed for check in checks):
        parts.append(summarize(checks))
    if guard_problems:
        parts.append(test_guard.report(guard_problems))
    return "\n\n".join(parts) or "All checks passed."


def raise_if_cancelled(cancel: asyncio.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise StageFailed("cancelled")
