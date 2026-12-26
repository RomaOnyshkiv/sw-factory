"""Running a stack profile's checks and recording the results (SPEC §3a, §7).

``LocalCheckRunner`` runs each :class:`~fab.stacks.base.CheckSpec` as a subprocess in the workspace:
argument list only, own process group, secrets-free environment, hard timeout, and the last lines
of output kept as ``log_tail``. ``RemoteCheckRunner`` (:mod:`fab.goose.remote`) runs the same
command in the goose container, where the toolchains are, through the goose_runner shim; it only
overrides :meth:`LocalCheckRunner._launch`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Protocol

from fab.domain.enums import CheckKind
from fab.domain.models import Check
from fab.proc import Outcome, ProcessResult, run_process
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

        def sink(line: str) -> None:
            tail.append(line)
            if on_output is not None:
                on_output(line)

        done = await self._launch(spec.command, workspace, timeout_s, sink, cancel)
        match done.outcome:
            case Outcome.EXITED:
                return result(done.exit_code or 0)
            case Outcome.CANCELLED:
                return result(EXIT_CANCELLED, "cancelled")
            case Outcome.TIMEOUT:
                return result(EXIT_TIMEOUT, f"timed out after {timeout_s:.0f}s")
            case _:
                return result(EXIT_NOT_FOUND, done.note)

    async def _launch(
        self,
        argv: Sequence[str],
        workspace: Path,
        timeout_s: float,
        sink: OutputSink,
        cancel: asyncio.Event | None,
    ) -> ProcessResult:
        return await run_process(
            argv,
            workspace,
            timeout_s=timeout_s,
            on_output=sink,
            cancel=cancel,
            kill_grace_s=self.kill_grace_s,
        )

    async def run_all(
        self,
        specs: Iterable[CheckSpec],
        workspace: Path,
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> list[Check]:
        return await run_all(self, specs, workspace, on_output=on_output, cancel=cancel)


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


def _clip(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return "…" + data[-limit:].decode("utf-8", errors="ignore")
