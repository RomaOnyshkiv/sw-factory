"""Running a stack profile's checks and recording the results (SPEC §3a, §7).

``LocalCheckRunner`` runs each :class:`~fab.stacks.base.CheckSpec` as a subprocess in the workspace:
argument list only, own process group, secrets-free environment, hard timeout, and the last lines
of output kept as ``log_tail``. The remote runner (docker/k8s, via goose_runner) comes in T21
behind the same protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections import deque
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol

from fab.domain.enums import CheckKind
from fab.domain.models import Check
from fab.proc import child_env, kill_group
from fab.stacks.base import CheckSpec

OutputSink = Callable[[str], None]

EXIT_NOT_FOUND = 127
EXIT_TIMEOUT = 124
EXIT_CANCELLED = 130

_log = logging.getLogger("fab.checks")


class CheckRunner(Protocol):
    async def run(
        self,
        spec: CheckSpec,
        workspace: Path,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> Check: ...


class LocalCheckRunner:
    def __init__(
        self,
        *,
        default_timeout_s: float = 3600,
        tail_lines: int = 200,
        tail_bytes: int = 16 * 1024,
        kill_grace_s: float = 5,
    ) -> None:
        self.default_timeout_s = default_timeout_s
        self.tail_lines = tail_lines
        self.tail_bytes = tail_bytes
        self.kill_grace_s = kill_grace_s

    async def run(
        self,
        spec: CheckSpec,
        workspace: Path,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> Check:
        started = time.monotonic()
        tail: deque[str] = deque(maxlen=self.tail_lines)
        timeout_s = spec.timeout_s or self.default_timeout_s

        def result(exit_code: int, note: str | None = None) -> Check:
            if note:
                tail.append(f"[fab] {note}")
            return Check(
                name=spec.name,
                kind=spec.kind,
                command=list(spec.command),
                exit_code=exit_code,
                ok_exit_codes=list(spec.ok_exit_codes),
                duration_s=round(time.monotonic() - started, 3),
                log_tail=_clip("\n".join(tail), self.tail_bytes),
            )

        try:
            proc = await asyncio.create_subprocess_exec(
                *spec.command,
                cwd=workspace,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=child_env(os.environ),
                start_new_session=True,
            )
        except FileNotFoundError:
            return result(EXIT_NOT_FOUND, f"command not found: {spec.command[0]}")
        except NotADirectoryError:
            return result(EXIT_NOT_FOUND, f"workspace is not a directory: {workspace}")

        def sink(line: str) -> None:
            tail.append(line)
            if on_output is not None:
                on_output(line)

        pump = asyncio.create_task(_pump(proc, sink))
        waiter = asyncio.create_task(proc.wait())
        watchers: set[asyncio.Task[object]] = {waiter}
        canceller = asyncio.create_task(cancel.wait()) if cancel is not None else None
        if canceller is not None:
            watchers.add(canceller)
        try:
            done, _ = await asyncio.wait(
                watchers, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            await self._terminate(proc)
            pump.cancel()
            raise
        finally:
            if canceller is not None:
                canceller.cancel()

        if waiter in done:
            kill_group(proc.pid, signal.SIGKILL)  # reap anything the check left running
            exit_code, note = proc.returncode or 0, None
        elif canceller is not None and canceller in done:
            await self._terminate(proc)
            exit_code, note = EXIT_CANCELLED, "cancelled"
        else:
            await self._terminate(proc)
            exit_code, note = EXIT_TIMEOUT, f"timed out after {timeout_s:.0f}s"
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(pump, timeout=5)
        pump.cancel()
        return result(exit_code, note)

    async def run_all(
        self,
        specs: Iterable[CheckSpec],
        workspace: Path,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> list[Check]:
        return await run_all(self, specs, workspace, on_output=on_output, cancel=cancel)

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        kill_group(proc.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_s)
        kill_group(proc.pid, signal.SIGKILL)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_s)


async def run_all(
    runner: CheckRunner,
    specs: Iterable[CheckSpec],
    workspace: Path,
    *,
    on_output: OutputSink | None = None,
    cancel: asyncio.Event | None = None,
) -> list[Check]:
    """Run checks in order. A failed build stops the run: nothing after it can pass."""
    results: list[Check] = []
    for spec in specs:
        if cancel is not None and cancel.is_set():
            break
        _log.info("check %s: %s", spec.name, " ".join(spec.command))
        check = await runner.run(spec, workspace, on_output=on_output, cancel=cancel)
        _log.info(
            "check %s %s (exit %d, %.1fs)",
            spec.name,
            "passed" if check.passed else "FAILED",
            check.exit_code,
            check.duration_s,
        )
        results.append(check)
        if not check.passed and spec.kind is CheckKind.BUILD:
            break
    return results


def summarize(checks: Iterable[Check]) -> str:
    """Short markdown report of failed checks, for goose fix prompts and the run record."""
    failed = [check for check in checks if not check.passed]
    if not failed:
        return "All checks passed."
    parts = []
    for check in failed:
        parts.append(
            f"### {check.kind.value}: {check.name} (exit {check.exit_code})\n"
            f"`{' '.join(check.command)}`\n\n```\n{check.log_tail}\n```"
        )
    return "\n\n".join(parts)


async def _pump(proc: asyncio.subprocess.Process, sink: OutputSink) -> None:
    if proc.stdout is None:  # only when spawned without stdout=PIPE
        return
    async for raw in proc.stdout:
        sink(raw.decode("utf-8", errors="replace").rstrip("\r\n"))


def _clip(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return "…" + data[-limit:].decode("utf-8", errors="ignore")
