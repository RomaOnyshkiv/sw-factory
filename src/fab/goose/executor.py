"""Running goose for one stage turn (SPEC §3 "GooseExecutor").

``LocalGooseExecutor`` runs the host's ``goose run`` as a subprocess in its own process group.
The remote executor (docker/k8s, via goose_runner) comes in T21 behind the same protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from fab.domain.models import Stage
from fab.goose.protocol import (
    FAB_DIR,
    ProtocolError,
    Signal,
    archive_signals,
    protocol_footer,
    read_signal,
    repair_prompt,
)

OutputSink = Callable[[str], None]

_SECRET_PREFIXES = ("FAB_", "GITHUB_", "GH_", "JIRA_")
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


def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for goose: everything except the fabric's own secrets and config."""
    return {k: v for k, v in environ.items() if not k.startswith(_SECRET_PREFIXES)}


class LocalGooseExecutor:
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
        cmd = [self.goose_bin, "run", "--name", request.session, "-i", str(prompt_file)]
        if request.resume:
            cmd.append("--resume")
        if self.provider:
            cmd += ["--provider", self.provider]
        if self.model:
            cmd += ["--model", self.model]
        if self.max_turns is not None:
            cmd += ["--max-turns", str(self.max_turns)]
        return cmd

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
        workspace = request.workspace
        prompt_file = await asyncio.to_thread(_prepare_turn, request)

        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command(request, prompt_file),
                cwd=workspace,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=child_env(os.environ),
                start_new_session=True,  # own process group: we can kill goose and its children
            )
        except FileNotFoundError:
            return GooseResult(
                GooseStatus.FAILED, error=f"goose binary not found: {self.goose_bin}"
            )

        pump = asyncio.create_task(_pump(proc, on_output))
        waiter = asyncio.create_task(proc.wait())
        watchers: set[asyncio.Task[object]] = {waiter}
        canceller = asyncio.create_task(cancel.wait()) if cancel is not None else None
        if canceller is not None:
            watchers.add(canceller)
        try:
            done, _ = await asyncio.wait(
                watchers, timeout=self.timeout_s, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if canceller is not None:
                canceller.cancel()

        if waiter in done:
            status = GooseStatus.OK if proc.returncode == 0 else GooseStatus.FAILED
            error = (
                None
                if status is GooseStatus.OK
                else f"goose failed with exit code {proc.returncode}"
            )
            _kill_group(proc.pid, signal.SIGKILL)  # reap anything goose left running
        else:
            status = GooseStatus.CANCELLED if canceller in done else GooseStatus.TIMEOUT
            error = (
                f"goose {status.value} after {self.timeout_s:.0f}s"
                if status is GooseStatus.TIMEOUT
                else "cancelled"
            )
            await self._terminate(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(pump, timeout=5)
        pump.cancel()
        return GooseResult(status, exit_code=proc.returncode, error=error)

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        _kill_group(proc.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_s)
        _kill_group(proc.pid, signal.SIGKILL)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_s)


def _prepare_turn(request: GooseRequest) -> Path:
    """Archive the previous turn's signals and write this turn's prompt file."""
    prompts = request.workspace / FAB_DIR / PROMPTS_DIR
    prompts.mkdir(parents=True, exist_ok=True)
    turn = len(list(prompts.glob("*.md"))) + 1
    archive_signals(request.workspace, turn=turn)
    prompt_file = prompts / f"{turn:03d}-{request.stage.value}.md"
    prompt_file.write_text(request.prompt + "\n" + protocol_footer(request.stage))
    return prompt_file


async def _pump(proc: asyncio.subprocess.Process, on_output: OutputSink | None) -> None:
    if proc.stdout is None:  # only when spawned without stdout=PIPE
        return
    async for raw in proc.stdout:
        if on_output is not None:
            on_output(raw.decode("utf-8", errors="replace").rstrip("\r\n"))


def _kill_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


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
