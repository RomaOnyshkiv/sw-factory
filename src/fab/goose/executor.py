"""Running goose for one stage turn (SPEC §3 "GooseExecutor").

``LocalGooseExecutor`` runs the host's ``goose run`` as a subprocess in its own process group;
``RemoteGooseExecutor`` (:mod:`fab.goose.remote`) asks the goose_runner shim to run it in the goose
container. Both share :class:`TurnExecutor`: the fabric writes the prompt file and reads goose's
signal files itself, because in docker/k8s the workspace volume is mounted at the same path in
both containers. Only starting the process differs.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from fab.domain.models import Stage
from fab.goose.command import goose_command
from fab.goose.protocol import (
    FAB_DIR,
    ProtocolError,
    Signal,
    archive_signals,
    protocol_footer,
    read_signal,
    repair_prompt,
)
from fab.proc import Outcome, ProcessResult, child_env, run_process

__all__ = [
    "GooseExecutor",
    "GooseRequest",
    "GooseResult",
    "GooseStatus",
    "LocalGooseExecutor",
    "OutputSink",
    "TurnExecutor",
    "child_env",
]

OutputSink = Callable[[str], None]

PROMPTS_DIR = "prompts"


class GooseRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: Stage
    prompt: str = Field(min_length=1)
    workspace: Path
    session: str = Field(min_length=1)
    """goose session name; the same name with ``resume=True`` continues the conversation."""
    resume: bool = False


class GooseStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"  # goose exited non-zero or could not start
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    PROTOCOL_ERROR = "protocol_error"  # still no valid signal after the repair turn


@dataclass(frozen=True)
class GooseResult:
    status: GooseStatus
    signal: Signal | None = None
    exit_code: int | None = None
    error: str | None = None
    repaired: bool = False
    duration_s: float = 0.0


class GooseExecutor(Protocol):
    async def run(
        self,
        request: GooseRequest,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> GooseResult: ...


class TurnExecutor:
    """One stage turn plus at most one repair turn; subclasses start the goose process."""

    goose_bin: str = "goose"

    async def run(
        self,
        request: GooseRequest,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> GooseResult:
        """One stage turn, plus at most one repair turn if the signal file is missing/invalid."""
        started = time.monotonic()
        result = await self._turn(request, on_output, cancel)
        if result.status is not GooseStatus.OK:
            return _with_duration(result, started)
        try:
            signal_ = await asyncio.to_thread(read_signal, request.workspace, request.stage)
            return _with_duration(_ok(signal_), started)
        except ProtocolError as first:
            repair = request.model_copy(update={"prompt": repair_prompt(first), "resume": True})
            result = await self._turn(repair, on_output, cancel)
            if result.status is not GooseStatus.OK:
                return _with_duration(result, started)
            try:
                signal_ = await asyncio.to_thread(read_signal, request.workspace, request.stage)
            except ProtocolError as second:
                return _with_duration(
                    GooseResult(GooseStatus.PROTOCOL_ERROR, exit_code=0, error=str(second)),
                    started,
                )
            return _with_duration(_ok(signal_, repaired=True), started)

    async def _turn(
        self, request: GooseRequest, on_output: OutputSink | None, cancel: asyncio.Event | None
    ) -> GooseResult:
        prompt_file = await asyncio.to_thread(_prepare_turn, request)
        done = await self._process(request, prompt_file, on_output, cancel)
        match done.outcome:
            case Outcome.EXITED if done.exit_code == 0:
                return GooseResult(GooseStatus.OK, exit_code=0)
            case Outcome.EXITED:
                return GooseResult(
                    GooseStatus.FAILED,
                    exit_code=done.exit_code,
                    error=f"goose failed with exit code {done.exit_code}",
                )
            case Outcome.TIMEOUT:
                return GooseResult(
                    GooseStatus.TIMEOUT,
                    exit_code=done.exit_code,
                    error=f"goose {done.note or 'timed out'}",
                )
            case Outcome.CANCELLED:
                return GooseResult(
                    GooseStatus.CANCELLED, exit_code=done.exit_code, error="cancelled"
                )
            case _:
                note = done.note or ""
                error = (
                    f"goose binary not found: {self.goose_bin}"
                    if note.startswith("command not found")
                    else note or "goose could not start"
                )
                return GooseResult(GooseStatus.FAILED, error=error)

    async def _process(
        self,
        request: GooseRequest,
        prompt_file: Path,
        on_output: OutputSink | None,
        cancel: asyncio.Event | None,
    ) -> ProcessResult:
        raise NotImplementedError


class LocalGooseExecutor(TurnExecutor):
    def __init__(
        self,
        *,
        goose_bin: str = "goose",
        provider: str | None = None,
        model: str | None = None,
        max_turns: int | None = None,
        timeout_s: float = 3600,
        kill_grace_s: float = 10,
    ) -> None:
        self.goose_bin = goose_bin
        self.provider = provider or None
        self.model = model or None
        self.max_turns = max_turns
        self.timeout_s = timeout_s
        self.kill_grace_s = kill_grace_s

    def command(self, request: GooseRequest, prompt_file: Path) -> list[str]:
        return goose_command(
            self.goose_bin,
            request.session,
            prompt_file,
            resume=request.resume,
            provider=self.provider,
            model=self.model,
            max_turns=self.max_turns,
        )

    async def _process(
        self,
        request: GooseRequest,
        prompt_file: Path,
        on_output: OutputSink | None,
        cancel: asyncio.Event | None,
    ) -> ProcessResult:
        return await run_process(
            self.command(request, prompt_file),
            request.workspace,
            timeout_s=self.timeout_s,
            on_output=on_output,
            cancel=cancel,
            kill_grace_s=self.kill_grace_s,
        )


def _prepare_turn(request: GooseRequest) -> Path:
    """Archive the previous turn's signals and write this turn's prompt file."""
    prompts = request.workspace / FAB_DIR / PROMPTS_DIR
    prompts.mkdir(parents=True, exist_ok=True)
    turn = len(list(prompts.glob("*.md"))) + 1
    archive_signals(request.workspace, turn=turn)
    prompt_file = prompts / f"{turn:03d}-{request.stage.value}.md"
    prompt_file.write_text(request.prompt + "\n" + protocol_footer(request.stage))
    return prompt_file


def _ok(signal_: Signal, *, repaired: bool = False) -> GooseResult:
    return GooseResult(GooseStatus.OK, signal=signal_, exit_code=0, repaired=repaired)


def _with_duration(result: GooseResult, started: float) -> GooseResult:
    return GooseResult(
        status=result.status,
        signal=result.signal,
        exit_code=result.exit_code,
        error=result.error,
        repaired=result.repaired,
        duration_s=round(time.monotonic() - started, 3),
    )
