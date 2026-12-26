"""T18: webhook + desktop notifications (awaiting_input, awaiting_approval, completed, failed)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import types
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import SecretStr
from pymongo.asynchronous.database import AsyncDatabase

from fab.config import Mode, Settings
from fab.db.repos import Repos
from fab.domain.models import Destination, Source, Status, Task
from fab.engine.cancel import CancelBoard
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine
from fab.engine.results import Done, NeedInput, VerifyReport
from fab.engine.worker import Worker
from fab.notify.notifier import (
    EVENT_TYPE,
    NOTIFY_ON,
    DesktopSink,
    Notifier,
    WebhookSink,
    build_notifier,
    event,
    message,
)
from fab.runtime import build_runtime
from fab.services.tasks import TaskService
from fab.stacks.registry import Registry
from tests.fixtures.stages import ScriptedStages
from tests.unit.test_stacks_registry import DummyProfile

Db = AsyncDatabase[dict[str, Any]]
HOOK = "https://hooks.example.test/fab/s3cr3t-path-token"


def new_task(**kw: Any) -> Task:
    return Task.new(
        source=Source.prompt("Add CSV export"),
        destination=Destination.local("/srv/app"),
        owner="roma",
        **kw,
    )


async def no_sleep(_: float) -> None:
    return None


class Recorder:
    """A sink that keeps what it was sent; ``gate`` holds it to prove nothing waits on it."""

    name = "recorder"
    statuses = NOTIFY_ON

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.gate = gate

    async def send(self, task: Task, payload: dict[str, Any]) -> None:
        if self.gate is not None:
            await self.gate.wait()
        self.sent.append(payload)


async def settle(notifier: Notifier) -> None:
    await notifier.aclose(grace_s=5)


# --- the event --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (Status.AWAITING_INPUT, "has questions for you: fab --show"),
        (Status.AWAITING_APPROVAL, "waits for your approval: fab --show"),
        (Status.COMPLETED, "completed: /srv/app"),
        (Status.FAILED, "failed: fab --logs"),
    ],
)
def test_message_says_what_to_do(status: Status, words: str) -> None:
    task = new_task().model_copy(update={"status": status})
    title, body = message(task)
    assert title == f"fab: {task.short_name}"
    assert body.startswith(task.id) and words in body


def test_completed_message_prefers_the_pr_link() -> None:
    task = new_task().model_copy(
        update={"status": Status.COMPLETED, "branch": "feature/x", "pr_url": "https://gh/pr/1"}
    )
    assert message(task)[1].endswith("https://gh/pr/1")
    assert message(task.model_copy(update={"pr_url": None}))[1].endswith("feature/x")


def test_event_shape() -> None:
    task = new_task().model_copy(update={"status": Status.FAILED, "current_run_id": "r_abcdefgh"})
    body = event(task, Status.VERIFYING)
    assert body["type"] == EVENT_TYPE
    assert body["task_id"] == task.id and body["task"] == task.short_name
    assert (body["status"], body["previous_status"]) == ("failed", "verifying")
    assert body["run_id"] == "r_abcdefgh" and body["owner"] == "roma"
    assert body["destination"] == {"type": "local", "value": "/srv/app"}
    assert body["ts"].endswith("+00:00")
    json.dumps(body)  # serialisable as is


# --- webhook ----------------------------------------------------------------------------------


def webhook(**kw: Any) -> WebhookSink:
    return WebhookSink(SecretStr(HOOK), sleep=kw.pop("sleep", no_sleep), **kw)


@respx.mock
async def test_webhook_posts_the_event_as_json() -> None:
    route = respx.post(HOOK).mock(return_value=httpx.Response(204))
    task = new_task().model_copy(update={"status": Status.COMPLETED})
    payload = event(task, Status.DELIVERING)
    await webhook().send(task, payload)
    assert route.call_count == 1
    request = route.calls.last.request
    assert request.headers["content-type"] == "application/json"
    assert request.headers["x-fab-event"] == EVENT_TYPE
    assert request.headers["user-agent"].startswith("fab/")
    assert json.loads(request.content) == payload


@respx.mock
async def test_webhook_retries_server_errors_with_backoff(caplog: pytest.LogCaptureFixture) -> None:
    route = respx.post(HOOK).mock(
        side_effect=[httpx.Response(503), httpx.ConnectError("boom " + HOOK), httpx.Response(200)]
    )
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    task = new_task().model_copy(update={"status": Status.FAILED})
    with caplog.at_level(logging.INFO, logger="fab.notify"):
        await webhook(sleep=sleep).send(task, event(task, Status.BUILDING))
    assert route.call_count == 3 and waits == [1.0, 2.0]
    assert (
        "HTTP 503" in caplog.text and "ConnectError" in caplog.text and "delivered" in caplog.text
    )
    assert "s3cr3t" not in caplog.text and "hooks.example.test" not in caplog.text


@respx.mock
async def test_webhook_gives_up_after_three_retries(caplog: pytest.LogCaptureFixture) -> None:
    route = respx.post(HOOK).mock(return_value=httpx.Response(500))
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    task = new_task().model_copy(update={"status": Status.FAILED})
    await webhook(sleep=sleep).send(task, event(task, Status.BUILDING))
    assert route.call_count == 4 and waits == [1.0, 2.0, 4.0]
    assert "attempt 4/4" in caplog.text and "giving up" in caplog.text


@pytest.mark.parametrize("code", [400, 401, 404, 410])
@respx.mock
async def test_webhook_does_not_retry_a_client_error(code: int) -> None:
    route = respx.post(HOOK).mock(return_value=httpx.Response(code))
    task = new_task().model_copy(update={"status": Status.FAILED})
    await webhook().send(task, event(task, Status.BUILDING))
    assert route.call_count == 1


@respx.mock
async def test_webhook_retries_429_and_does_not_follow_redirects() -> None:
    route = respx.post(HOOK).mock(
        side_effect=[httpx.Response(429), httpx.Response(302, headers={"location": "http://x"})]
    )
    other = respx.post("http://x").mock(return_value=httpx.Response(200))
    task = new_task().model_copy(update={"status": Status.FAILED})
    await webhook().send(task, event(task, Status.BUILDING))
    assert route.call_count == 2 and other.call_count == 0


# --- desktop ----------------------------------------------------------------------------------


class FakeDesktop:
    sent: list[tuple[str, str]] = []
    error: Exception | None = None

    def __init__(self, app_name: str) -> None:
        assert app_name == "fab"

    async def send(self, *, title: str, message: str) -> str:
        if FakeDesktop.error is not None:
            raise FakeDesktop.error
        FakeDesktop.sent.append((title, message))
        return "id"


@pytest.fixture
def fake_desktop(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[FakeDesktop]]:
    module = types.ModuleType("desktop_notifier")
    module.DesktopNotifier = FakeDesktop  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "desktop_notifier", module)
    FakeDesktop.sent, FakeDesktop.error = [], None
    yield FakeDesktop


async def test_desktop_sink_shows_title_and_message(fake_desktop: type[FakeDesktop]) -> None:
    task = new_task().model_copy(update={"status": Status.AWAITING_APPROVAL})
    await DesktopSink(platform="linux").send(task, event(task, Status.PLANNING))
    assert fake_desktop.sent == [message(task)]


async def test_desktop_sink_swallows_a_missing_desktop(
    fake_desktop: type[FakeDesktop], caplog: pytest.LogCaptureFixture
) -> None:
    fake_desktop.error = RuntimeError("no D-Bus session")
    task = new_task().model_copy(update={"status": Status.FAILED})
    await DesktopSink(platform="linux").send(task, event(task, Status.PLANNING))
    assert "desktop notification" in caplog.text and "RuntimeError" in caplog.text


def fake_osascript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int = 0) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    out = tmp_path / "argv.json"
    script = bin_dir / "osascript"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'env': sorted(os.environ)}}, open({str(out)!r}, 'w'))\n"
        f"sys.exit({code})\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return out


async def test_desktop_on_macos_passes_the_texts_as_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    out = fake_osascript(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_leak")
    task = new_task(summary='say "hi" & do shell script "rm -rf ~"').model_copy(
        update={"status": Status.COMPLETED}
    )
    await DesktopSink(platform="darwin").send(task, event(task, Status.DELIVERING))
    seen = json.loads(out.read_text())
    title, body = message(task)
    assert seen["argv"][-2:] == [title, body]  # data, never part of the script
    assert all(title not in a for a in seen["argv"][:-2])
    assert "GITHUB_TOKEN" not in seen["env"]
    assert "failed" not in caplog.text


@pytest.mark.parametrize("missing", [False, True])
async def test_desktop_on_macos_failures_are_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, missing: bool
) -> None:
    if missing:
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        fake_osascript(tmp_path, monkeypatch, code=1)
    task = new_task().model_copy(update={"status": Status.FAILED})
    await DesktopSink(platform="darwin").send(task, event(task, Status.BUILDING))
    reason = "FileNotFoundError" if missing else "RuntimeError"
    assert f"desktop notification for {task.id} failed: {reason}" in caplog.text


# --- wiring -----------------------------------------------------------------------------------


def test_build_notifier_picks_sinks_from_settings() -> None:
    assert not build_notifier(Settings())
    sinks = build_notifier(Settings(webhook_url=SecretStr(HOOK), desktop_notify=True)).sinks
    assert [s.name for s in sinks] == ["webhook", "desktop"]
    docker = Settings(
        mode=Mode.DOCKER,
        api_keys={"ci": SecretStr("k" * 32)},
        runner_token=SecretStr("r" * 32),
        webhook_url=SecretStr(HOOK),
        desktop_notify=True,
    )
    assert [s.name for s in build_notifier(docker).sinks] == ["webhook"]  # desktop: local only


async def test_only_the_four_statuses_notify(db: Db) -> None:
    repos = Repos(db)
    sink = Recorder()
    notifier = Notifier([sink])
    repos.tasks.observers.append(notifier.observe)
    task = new_task()
    await repos.tasks.insert(task)
    path = [
        Status.PLANNING,
        Status.AWAITING_INPUT,
        Status.PLANNING,
        Status.AWAITING_APPROVAL,
        Status.BUILDING,
        Status.VERIFYING,
        Status.DELIVERING,
        Status.COMPLETED,
    ]
    current = Status.QUEUED
    for nxt in path:
        await repos.tasks.transition(task.id, current, nxt)
        current = nxt
    await settle(notifier)
    assert [(p["previous_status"], p["status"]) for p in sink.sent] == [
        ("planning", "awaiting_input"),
        ("planning", "awaiting_approval"),
        ("delivering", "completed"),
    ]


async def test_a_stuck_sink_never_blocks_a_transition(db: Db) -> None:
    repos = Repos(db)
    gate = asyncio.Event()
    sink = Recorder(gate)
    notifier = Notifier([sink])
    repos.tasks.observers.append(notifier.observe)
    task = new_task()
    await repos.tasks.insert(task)
    async with asyncio.timeout(2):
        await repos.tasks.transition(task.id, Status.QUEUED, Status.FAILED)
    assert sink.sent == []
    gate.set()
    await settle(notifier)
    assert [p["status"] for p in sink.sent] == ["failed"]


async def test_a_broken_observer_or_sink_does_not_fail_the_transition(
    db: Db, caplog: pytest.LogCaptureFixture
) -> None:
    repos = Repos(db)

    class Broken:
        name = "broken"
        statuses = NOTIFY_ON

        async def send(self, task: Task, payload: dict[str, Any]) -> None:
            raise RuntimeError("sink down")

    def bad_observer(task: Task, previous: Status) -> None:
        raise RuntimeError("observer down")

    notifier = Notifier([Broken()])
    repos.tasks.observers += [bad_observer, notifier.observe]
    task = new_task()
    await repos.tasks.insert(task)
    moved = await repos.tasks.transition(task.id, Status.QUEUED, Status.FAILED)
    await settle(notifier)
    assert moved.status is Status.FAILED
    assert (await repos.tasks.get(task.id)).status is Status.FAILED
    assert "observer failed" in caplog.text and "broken notification" in caplog.text


async def test_one_sink_gets_one_tasks_notifications_in_order(db: Db) -> None:
    """Regression (T20 manual run): Jira's "In Progress" landed after the next notification."""
    repos = Repos(db)
    first_gate = asyncio.Event()
    order: list[tuple[str, str]] = []

    class Slow:
        name = "slow"
        statuses = NOTIFY_ON

        async def send(self, task: Task, payload: dict[str, Any]) -> None:
            if payload["status"] == "awaiting_approval":
                await first_gate.wait()
            order.append((task.id, payload["status"]))

    notifier = Notifier([Slow()])
    repos.tasks.observers.append(notifier.observe)
    a, b = new_task(), new_task()
    for t in (a, b):
        await repos.tasks.insert(t)
    await repos.tasks.transition(a.id, Status.QUEUED, Status.PLANNING)
    await repos.tasks.transition(a.id, Status.PLANNING, Status.AWAITING_APPROVAL)  # held
    await repos.tasks.transition(a.id, Status.AWAITING_APPROVAL, Status.CANCELLED)
    await repos.tasks.transition(b.id, Status.QUEUED, Status.FAILED)
    await repos.tasks.transition(a.id, Status.CANCELLED, Status.QUEUED)
    await repos.tasks.transition(a.id, Status.QUEUED, Status.FAILED)
    await asyncio.sleep(0.05)
    assert order == [(b.id, "failed")]  # b never waits for a; a's "failed" waits its turn
    first_gate.set()
    await settle(notifier)
    assert order == [(b.id, "failed"), (a.id, "awaiting_approval"), (a.id, "failed")]
    assert notifier._last == {}


async def test_shutdown_drops_notifications_still_in_flight(
    db: Db, caplog: pytest.LogCaptureFixture
) -> None:
    repos = Repos(db)
    notifier = Notifier([Recorder(asyncio.Event())])  # never released
    repos.tasks.observers.append(notifier.observe)
    task = new_task()
    await repos.tasks.insert(task)
    await repos.tasks.transition(task.id, Status.QUEUED, Status.FAILED)
    await notifier.aclose(grace_s=0.05)
    assert "dropped 1 notification" in caplog.text


# --- through a real run (SC-11) ---------------------------------------------------------------


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


class Fabric:
    def __init__(self, service: TaskService, worker: Worker, notifier: Notifier) -> None:
        self.service, self.worker, self.notifier = service, worker, notifier

    async def submit(self) -> Task:
        return await self.service.submit(
            Source.prompt("Add CSV export"), Destination.local("/srv/app"), owner="roma"
        )

    async def drain(self) -> None:
        await self.worker.drain(timeout_s=10)


@pytest.fixture
async def fabric(
    db: Db, checkpointer: MongoDBSaver
) -> AsyncIterator[tuple[Fabric, ScriptedStages]]:
    repos = Repos(db)
    stages = ScriptedStages()
    cancels = CancelBoard()
    engine = Engine(repos, checkpointer, stages, max_fix_attempts=1, cancels=cancels)
    worker = Worker(repos, engine, cancels, worker_id="w", lease_s=5, heartbeat_s=0.05, poll_s=0.05)
    notifier = Notifier([webhook()])
    repos.tasks.observers.append(notifier.observe)
    yield Fabric(TaskService(repos, engine), worker, notifier), stages
    await notifier.aclose()


def posted(route: respx.Route) -> list[tuple[str, str]]:
    bodies = [json.loads(c.request.content) for c in route.calls]
    return [(b["task_id"], b["status"]) for b in bodies]


@respx.mock
async def test_sc11_webhook_fires_for_questions_approval_and_completion(
    fabric: tuple[Fabric, ScriptedStages],
) -> None:
    fab, stages = fabric
    route = respx.post(HOOK).mock(return_value=httpx.Response(200))
    stages.plan_results = [NeedInput(["CSV or JSON?"]), Done("plan ok")]
    task = await fab.submit()
    await fab.drain()
    await fab.service.answer(task.id, "CSV", by="roma")
    await fab.drain()
    await fab.service.decide(task.id, approved=True, by="roma")
    await fab.drain()
    await fab.notifier.aclose()
    assert posted(route) == [
        (task.id, "awaiting_input"),
        (task.id, "awaiting_approval"),
        (task.id, "completed"),
    ]


@respx.mock
async def test_sc11_webhook_fires_when_a_run_fails_even_if_the_hook_is_down(
    fabric: tuple[Fabric, ScriptedStages],
) -> None:
    fab, stages = fabric
    route = respx.post(HOOK).mock(return_value=httpx.Response(502))
    stages.verify_results = [VerifyReport(False), VerifyReport(False)]
    stages.fix_results = [Done("fixed?")]
    task = await fab.submit()
    await fab.drain()
    await fab.service.decide(task.id, approved=True, by="roma")
    await fab.drain()
    assert (await fab.service.get(task.id)).status is Status.FAILED
    await fab.notifier.aclose()
    statuses = [s for _, s in posted(route)]
    assert sorted(statuses) == ["awaiting_approval"] * 4 + ["failed"] * 4  # each: 1 try + 3 retries


def test_build_runtime_attaches_the_notifier(
    db: Db, checkpointer: MongoDBSaver, tmp_path: Path
) -> None:
    settings = Settings(webhook_url=SecretStr(HOOK), workspace_root=tmp_path)
    repos = Repos(db)
    runtime = build_runtime(
        settings,
        repos,
        checkpointer,
        registry=Registry([DummyProfile("d")]),
        executor=object(),  # type: ignore[arg-type]
    )
    assert [s.name for s in runtime.notifier.sinks] == ["webhook"]
    assert repos.tasks.observers == [runtime.notifier.observe]
