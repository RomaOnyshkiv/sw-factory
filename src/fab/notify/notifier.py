"""Notifications on the four status changes a human cares about (SPEC US-7, SC-11).

:class:`Notifier` observes :meth:`fab.db.repos.TaskRepo.transition`. Each notification is sent
from its own background task, so a slow or broken webhook never blocks or fails a run:
delivery problems are logged and dropped.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import shutil
import sys
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, Protocol

import httpx
from pydantic import SecretStr

from fab import __version__
from fab.config import Mode, Settings
from fab.domain.enums import Status
from fab.domain.models import Task, utc_now
from fab.logging import Redactor
from fab.proc import child_env

log = logging.getLogger("fab.notify")

NOTIFY_ON: frozenset[Status] = frozenset(
    {Status.AWAITING_INPUT, Status.AWAITING_APPROVAL, Status.COMPLETED, Status.FAILED}
)
EVENT_TYPE = "task.status_changed"
WEBHOOK_TIMEOUT_S = 10.0
RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 4.0)
"""Wait before each retry: one first try plus three retries."""
DESKTOP_TIMEOUT_S = 5.0
CLOSE_GRACE_S = 5.0


def message(task: Task) -> tuple[str, str]:
    """(title, body) in plain words, shared by every sink."""
    title = f"fab: {task.short_name}"
    match task.status:
        case Status.AWAITING_INPUT:
            body = f"{task.id} has questions for you: fab --show {task.id}"
        case Status.AWAITING_APPROVAL:
            body = f"{task.id} waits for your approval: fab --show {task.id}"
        case Status.COMPLETED:
            where = task.pr_url or task.branch or task.destination.value
            body = f"{task.id} completed: {where}"
        case _:
            body = f"{task.id} {task.status.value}: fab --logs {task.id}"
    return title, body


def event(task: Task, previous: Status, *, now: datetime | None = None) -> dict[str, Any]:
    """The JSON a webhook receives. It carries no secret: ids, names, status and links."""
    title, body = message(task)
    return {
        "type": EVENT_TYPE,
        "ts": (now or utc_now()).isoformat(),
        "task_id": task.id,
        "task": task.short_name,
        "status": task.status.value,
        "previous_status": previous.value,
        "run_id": task.current_run_id,
        "owner": task.owner,
        "destination": {"type": task.destination.type.value, "value": task.destination.value},
        "branch": task.branch,
        "pr_url": task.pr_url,
        "title": title,
        "message": body,
    }


class Sink(Protocol):
    name: str
    statuses: frozenset[Status]
    """The statuses this sink reacts to."""

    async def send(self, task: Task, payload: dict[str, Any]) -> None: ...


class WebhookSink:
    """POSTs the event as JSON. Retries network errors, 429 and 5xx with backoff; any other
    answer is final. The URL is a secret (it can carry a token), so it is never logged."""

    statuses = NOTIFY_ON

    name = "webhook"

    def __init__(
        self,
        url: SecretStr,
        *,
        delays_s: Sequence[float] = RETRY_DELAYS_S,
        timeout_s: float = WEBHOOK_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._url = url
        self._delays = tuple(delays_s)
        self._timeout = timeout_s
        self._transport = transport
        self._sleep = sleep

    async def send(self, task: Task, payload: dict[str, Any]) -> None:
        headers = {"User-Agent": f"fab/{__version__}", "X-Fab-Event": EVENT_TYPE}
        attempts = len(self._delays) + 1
        async with httpx.AsyncClient(
            timeout=self._timeout, transport=self._transport, follow_redirects=False
        ) as client:
            for attempt in range(1, attempts + 1):
                problem = await self._post(client, payload, headers)
                if problem is None:
                    log.info("webhook: %s %s delivered", task.id, task.status.value)
                    return
                final = attempt == attempts or not problem[1]
                log.warning(
                    "webhook: %s %s attempt %d/%d failed (%s)%s",
                    task.id,
                    task.status.value,
                    attempt,
                    attempts,
                    problem[0],
                    "; giving up" if final else "",
                )
                if final:
                    return
                await self._sleep(self._delays[attempt - 1])

    async def _post(
        self, client: httpx.AsyncClient, payload: dict[str, Any], headers: dict[str, str]
    ) -> tuple[str, bool] | None:
        """None when delivered, else (reason, worth retrying)."""
        try:
            response = await client.post(
                self._url.get_secret_value(), json=payload, headers=headers
            )
        except httpx.HTTPError as exc:  # the message can quote the URL: keep only the kind
            return type(exc).__name__, True
        if response.is_success:
            return None
        code = response.status_code
        return f"HTTP {code}", code == 429 or code >= 500


class DesktopSink:
    """A desktop notification (local mode only). Linux uses D-Bus through ``desktop-notifier``.
    macOS uses ``osascript``: Notification Center refuses a plain Python process (it wants an
    app bundle). Without a desktop session it fails, which is logged and ignored."""

    name = "desktop"
    statuses = NOTIFY_ON

    def __init__(
        self, timeout_s: float = DESKTOP_TIMEOUT_S, *, platform: str = sys.platform
    ) -> None:
        self._timeout = timeout_s
        self._platform = platform
        self._notifier: Any = None

    async def send(self, task: Task, payload: dict[str, Any]) -> None:
        title, body = payload["title"], payload["message"]
        try:
            async with asyncio.timeout(self._timeout):
                if self._platform == "darwin":
                    await self._osascript(title, body)
                else:
                    await self._dbus(title, body)
        except Exception as exc:
            log.warning("desktop notification for %s failed: %s", task.id, type(exc).__name__)

    async def _dbus(self, title: str, body: str) -> None:
        if self._notifier is None:
            from desktop_notifier import DesktopNotifier

            self._notifier = DesktopNotifier(app_name="fab")
        await self._notifier.send(title=title, message=body)

    @staticmethod
    async def _osascript(title: str, body: str) -> None:
        osascript = shutil.which("osascript")
        if osascript is None:
            raise FileNotFoundError("osascript")
        # The texts go in as arguments, never into the script, so nothing in them is run.
        proc = await asyncio.create_subprocess_exec(
            osascript, *_OSASCRIPT, title, body,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env(os.environ),
        )  # fmt: skip
        try:
            if await proc.wait() != 0:
                raise RuntimeError(f"osascript exited {proc.returncode}")
        finally:
            if proc.returncode is None:
                proc.kill()


_OSASCRIPT = (
    "-e", "on run argv",
    "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
    "-e", "end run",
)  # fmt: skip


class Notifier:
    """Fan a status change out to every sink, in the background."""

    def __init__(
        self, sinks: Sequence[Sink] = (), *, redact: Callable[[str], str] | None = None
    ) -> None:
        self.sinks = tuple(sinks)
        self.redact = redact or Redactor([])
        """Masks secrets in every payload (SPEC §8); sinks only ever see the masked one."""
        self._pending: set[asyncio.Task[None]] = set()
        self._last: dict[tuple[str, str], asyncio.Task[None]] = {}

    def add(self, sink: Sink) -> None:
        self.sinks = (*self.sinks, sink)

    def __bool__(self) -> bool:
        return bool(self.sinks)

    def observe(self, task: Task, previous: Status) -> None:
        """Called by the task repository after each committed transition. Never raises.

        One sink's notifications about one task go out in order (each waits for the one
        before), so e.g. Jira never sees "In Review" before "In Progress". Different tasks and
        different sinks never wait for each other."""
        sinks = [sink for sink in self.sinks if task.status in sink.statuses]
        if not sinks:
            return
        payload = {
            k: self.redact(v) if isinstance(v, str) else v for k, v in event(task, previous).items()
        }
        for sink in sinks:
            key = (sink.name, task.id)
            job = asyncio.get_running_loop().create_task(
                self._deliver(sink, task, payload, after=self._last.get(key)),
                name=f"notify-{sink.name}-{task.id}",
            )
            self._last[key] = job
            self._pending.add(job)
            job.add_done_callback(functools.partial(self._finished, key))

    def _finished(self, key: tuple[str, str], job: asyncio.Task[None]) -> None:
        self._pending.discard(job)
        if self._last.get(key) is job:
            del self._last[key]

    async def _deliver(
        self, sink: Sink, task: Task, payload: dict[str, Any], *, after: asyncio.Task[None] | None
    ) -> None:
        if after is not None:
            await asyncio.wait([after])  # its outcome does not matter, only that it is over
        try:
            await sink.send(task, payload)
        except Exception:
            log.exception("%s notification for %s failed", sink.name, task.id)

    async def aclose(self, grace_s: float = CLOSE_GRACE_S) -> None:
        """On shutdown: let notifications in flight finish for a moment, then drop them."""
        if not self._pending:
            return
        _, late = await asyncio.wait(set(self._pending), timeout=grace_s)
        for job in late:
            job.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        if late:
            log.warning("dropped %d notification(s) still in flight at shutdown", len(late))


def build_notifier(settings: Settings) -> Notifier:
    sinks: list[Sink] = []
    if settings.webhook_url is not None:
        sinks.append(WebhookSink(settings.webhook_url))
    if settings.desktop_notify and settings.mode is Mode.LOCAL:
        sinks.append(DesktopSink())
    return Notifier(sinks, redact=Redactor.from_settings(settings))
