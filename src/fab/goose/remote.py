"""The fabric's side of the goose_runner shim (docker/k8s modes, SPEC §3).

:class:`RunnerClient` posts a job to the shim and reads its NDJSON stream; a set ``cancel`` event
becomes ``POST /cancel``, and a cancelled calling task cancels the job too (and dropping the
stream kills it on the shim's side anyway). :class:`RemoteGooseExecutor` and
:class:`RemoteCheckRunner` are the local executor and check runner with only the process start
replaced, so they keep exactly the same contract.

A runner that cannot be reached or breaks its stream raises :class:`RunnerError`: the stage fails
with that message instead of recording a made-up goose or check failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from fab import __version__
from fab.engine.checks import LocalCheckRunner
from fab.goose.executor import GooseRequest, OutputSink, TurnExecutor
from fab.proc import Outcome, ProcessResult
from fab.stacks.base import DoctorReport, StackProfile

log = logging.getLogger("fab.goose")

CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 60.0
"""The shim pings every 10 s while a child is quiet; a minute of silence means it is gone."""
CANCEL_TIMEOUT_S = 10.0


class RunnerError(Exception):
    """The goose runner could not be reached or broke the stream; never carries the token."""


class RunnerClient:
    def __init__(
        self,
        base_url: str,
        token: SecretStr,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._transport = transport
        self._read_timeout_s = read_timeout_s

    def _client(self, *, read_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers={
                "Authorization": f"Bearer {self._token.get_secret_value()}",
                "User-Agent": f"fab/{__version__}",
            },
            timeout=httpx.Timeout(CONNECT_TIMEOUT_S, read=read_s),
            transport=self._transport,
            follow_redirects=False,
        )

    async def healthy(self) -> bool:
        try:
            async with self._client(read_s=CONNECT_TIMEOUT_S) as client:
                return (await client.get("/healthz")).is_success
        except httpx.HTTPError:
            return False

    async def missing_tools(self, tools: Sequence[str]) -> list[str]:
        """Which of ``tools`` are not on the goose container's PATH."""
        data = await self._post("/which", {"tools": list(tools)})
        return [str(t) for t in data.get("missing", [])]

    async def stream(
        self,
        path: str,
        body: dict[str, Any],
        *,
        on_output: OutputSink | None = None,
        cancel: asyncio.Event | None = None,
    ) -> ProcessResult:
        """Run one job on the shim and wait for its end event."""
        job = f"j_{secrets.token_hex(8)}"
        payload = {**body, "id": job}
        canceller = asyncio.create_task(cancel.wait()) if cancel is not None else None
        try:
            async with self._client(read_s=self._read_timeout_s) as client:
                reader = asyncio.create_task(self._read(client, path, payload, on_output))
                watchers: set[asyncio.Task[Any]] = {reader}
                if canceller is not None:
                    watchers.add(canceller)
                while True:
                    done, _ = await asyncio.wait(watchers, return_when=asyncio.FIRST_COMPLETED)
                    if reader in done:
                        return reader.result()
                    watchers.discard(canceller)
                    await self._cancel(job)  # the end event follows on the stream
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel(job))
            raise
        finally:
            if canceller is not None:
                canceller.cancel()

    async def _read(
        self,
        client: httpx.AsyncClient,
        path: str,
        payload: dict[str, Any],
        on_output: OutputSink | None,
    ) -> ProcessResult:
        try:
            async with client.stream("POST", path, json=payload) as response:
                if not response.is_success:
                    await response.aread()
                    raise RunnerError(f"goose runner refused {path}: {_detail(response)}")
                async for raw in response.aiter_lines():
                    if not raw.strip():
                        continue
                    event = json.loads(raw)
                    kind = event.get("type")
                    if kind == "line" and on_output is not None:
                        on_output(str(event.get("text", "")))
                    elif kind == "end":
                        return ProcessResult(
                            Outcome(event["outcome"]), event.get("exit_code"), event.get("note")
                        )
        except httpx.HTTPError as exc:
            raise RunnerError(
                f"goose runner at {self.base_url} is not reachable ({type(exc).__name__})"
            ) from None
        except (ValueError, KeyError) as exc:
            raise RunnerError(f"goose runner sent a malformed event ({exc})") from None
        raise RunnerError("goose runner closed the stream before the job ended")

    async def _cancel(self, job: str) -> None:
        with contextlib.suppress(RunnerError):
            await self._post("/cancel", {"id": job}, quiet_404=True)

    async def _post(
        self, path: str, body: dict[str, Any], *, quiet_404: bool = False
    ) -> dict[str, Any]:
        try:
            async with self._client(read_s=CANCEL_TIMEOUT_S) as client:
                response = await client.post(path, json=body)
        except httpx.HTTPError as exc:
            raise RunnerError(
                f"goose runner at {self.base_url} is not reachable ({type(exc).__name__})"
            ) from None
        if response.status_code == 404 and quiet_404:
            return {}  # the job had already ended
        if not response.is_success:
            raise RunnerError(f"goose runner refused {path}: {_detail(response)}")
        data = response.json()
        return data if isinstance(data, dict) else {}


def _detail(response: httpx.Response) -> str:
    if response.status_code == 401:
        return "FAB_RUNNER_TOKEN was rejected (401)"
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return f"{detail or response.reason_phrase} ({response.status_code})"


class RemoteGooseExecutor(TurnExecutor):
    """``goose run`` in the goose container, through the shim."""

    def __init__(
        self,
        client: RunnerClient,
        *,
        provider: str | None = None,
        model: str | None = None,
        max_turns: int | None = None,
        timeout_s: float = 3600,
    ) -> None:
        self.client = client
        self.provider = provider or None
        self.model = model or None
        self.max_turns = max_turns
        self.timeout_s = timeout_s

    async def _process(
        self,
        request: GooseRequest,
        prompt_file: Path,
        on_output: OutputSink | None,
        cancel: asyncio.Event | None,
    ) -> ProcessResult:
        body = {
            "session": request.session,
            "prompt_file": str(prompt_file),
            "cwd": str(request.workspace),
            "resume": request.resume,
            "provider": self.provider,
            "model": self.model,
            "max_turns": self.max_turns,
            "timeout_s": self.timeout_s,
        }
        try:
            return await self.client.stream("/run", body, on_output=on_output, cancel=cancel)
        except RunnerError as exc:
            log.warning("%s", exc)
            return ProcessResult(Outcome.NOT_FOUND, note=str(exc))


class RemoteCheckRunner(LocalCheckRunner):
    """Check commands in the goose container (where the toolchains are), through the shim."""

    def __init__(self, client: RunnerClient, **kw: Any) -> None:
        super().__init__(**kw)
        self.client = client

    async def _launch(
        self,
        argv: Sequence[str],
        workspace: Path,
        timeout_s: float,
        sink: Callable[[str], None],
        cancel: asyncio.Event | None,
    ) -> ProcessResult:
        body = {"argv": list(argv), "cwd": str(workspace), "timeout_s": timeout_s}
        return await self.client.stream("/exec", body, on_output=sink, cancel=cancel)


class RemoteToolchainCheck:
    """``fab --doctor`` / intake's toolchain check, answered by the goose container."""

    def __init__(self, client: RunnerClient) -> None:
        self.client = client

    async def __call__(self, profile: StackProfile) -> DoctorReport:
        missing = tuple(await self.client.missing_tools(profile.toolchain))
        present = tuple(t for t in profile.toolchain if t not in missing)
        return DoctorReport(stack=profile.id, present=present, missing=missing)
