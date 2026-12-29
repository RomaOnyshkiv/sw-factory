"""Subprocess helpers shared by the goose executor, the check runner and the goose_runner shim.

This module imports only the standard library: the goose image installs ``fab`` without its
dependencies just to use it.

Every child (goose, check commands) runs with an argument list, in its own process group, and with
an environment that carries none of the fabric's secrets or its own Python virtualenv.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

_SECRET_PREFIXES = ("FAB_", "GITHUB_", "GH_", "JIRA_")
# The fabric's own interpreter settings must not leak into the project being built: a child
# running `uv sync` or `pytest` should see the project's environment, not the fabric's.
_INTERPRETER_VARS = frozenset({"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"})


def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for children: no fabric secrets/config, no fabric virtualenv."""
    env = {
        k: v
        for k, v in environ.items()
        if not k.startswith(_SECRET_PREFIXES) and k not in _INTERPRETER_VARS
    }
    venv = environ.get("VIRTUAL_ENV")
    if venv and "PATH" in env:
        venv_bin = os.path.join(venv, "bin")
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p != venv_bin)
    return env


def kill_group(pgid: int, sig: signal.Signals) -> None:
    """Signal a whole process group; a group that is already gone is not an error."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


# --- running one child ---------------------------------------------------------------------------


class Outcome(StrEnum):
    EXITED = "exited"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    NOT_FOUND = "not_found"
    """The program or the working directory does not exist."""


@dataclass(frozen=True)
class ProcessResult:
    outcome: Outcome
    exit_code: int | None = None
    note: str | None = None


async def run_process(
    argv: Sequence[str],
    cwd: Path,
    *,
    timeout_s: float,
    on_output: Callable[[str], None] | None = None,
    cancel: asyncio.Event | None = None,
    kill_grace_s: float = 5,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
    """Run ``argv`` in ``cwd`` in its own process group, streaming stdout+stderr lines.

    On exit the whole group is killed (nothing the child started survives it). A timeout or a
    set ``cancel`` sends SIGTERM, then SIGKILL after ``kill_grace_s``. If the calling task is
    cancelled the group is killed at once and the cancellation propagates. ``env`` defaults to
    :func:`child_env` of this process's environment.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=dict(env) if env is not None else child_env(os.environ),
            start_new_session=True,  # own process group: we can kill it and its children
        )
    except (FileNotFoundError, NotADirectoryError):
        # NotADirectoryError is not always about cwd: a PATH entry that is a file (such as
        # /usr/bin/java) raises it for a command that is found nowhere.
        if not await asyncio.to_thread(cwd.is_dir):
            return ProcessResult(Outcome.NOT_FOUND, note=f"workspace is not a directory: {cwd}")
        return ProcessResult(Outcome.NOT_FOUND, note=f"command not found: {argv[0]}")

    pump = asyncio.create_task(_pump(proc, on_output))
    waiter = asyncio.create_task(proc.wait())
    watchers: set[asyncio.Task[object]] = {waiter}
    canceller = asyncio.create_task(cancel.wait()) if cancel is not None else None
    if canceller is not None:
        watchers.add(canceller)
    try:
        done, _ = await asyncio.wait(
            watchers, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
    except asyncio.CancelledError:  # the calling task was cancelled (shutdown, disconnect)
        kill_group(proc.pid, signal.SIGKILL)
        pump.cancel()
        waiter.cancel()
        raise
    finally:
        if canceller is not None:
            canceller.cancel()

    if waiter in done:
        kill_group(proc.pid, signal.SIGKILL)  # reap anything the child left running
        result = ProcessResult(Outcome.EXITED, proc.returncode)
    else:
        cancelled = canceller is not None and canceller in done
        await _terminate(proc, kill_grace_s)
        result = (
            ProcessResult(Outcome.CANCELLED, proc.returncode, "cancelled")
            if cancelled
            else ProcessResult(
                Outcome.TIMEOUT, proc.returncode, f"timed out after {timeout_s:.0f}s"
            )
        )
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(pump, timeout=5)
    pump.cancel()
    return result


async def _terminate(proc: asyncio.subprocess.Process, grace_s: float) -> None:
    kill_group(proc.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=grace_s)
    kill_group(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=grace_s)


async def _pump(proc: asyncio.subprocess.Process, on_output: Callable[[str], None] | None) -> None:
    if proc.stdout is None:
        return
    async for raw in proc.stdout:
        if on_output is not None:
            on_output(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
