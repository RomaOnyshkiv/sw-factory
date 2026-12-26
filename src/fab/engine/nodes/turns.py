"""One goose turn for a stage, shared by the goose-backed stages."""

from __future__ import annotations

import logging
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.models import Stage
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
) -> Questions | StageDone:
    """Run one turn and return its signal; any goose failure becomes a :class:`StageFailed`."""
    session = session_name(run_id, stage)
    request = GooseRequest(
        stage=stage, prompt=prompt, workspace=workspace, session=session, resume=resume
    )
    result = await executor.run(request, on_output=lambda line: log.debug("%s", line))
    await repos.runs.add_goose_session(run_id, session)
    if result.status is not GooseStatus.OK or result.signal is None:
        raise StageFailed(f"goose {result.status.value}: {result.error or 'no result'}")
    signal: Signal = result.signal
    if isinstance(signal, Questions | StageDone):
        return signal
    raise StageFailed(  # pragma: no cover - the protocol only allows fix_proposal in FIX
        f"goose sent {type(signal).__name__} during {stage.value}"
    )
