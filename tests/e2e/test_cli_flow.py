"""`fab` CLI end to end (T16): a real `fab --serve` (API + worker, fake goose) driven by the CLI.

The CLI is the real command over real HTTP; only the model is fake. Covers SC-1 from the
terminal and that stopping the server aborts a running run and kills goose.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from click.testing import CliRunner, Result
from pymongo import MongoClient
from pymongo.asynchronous.database import AsyncDatabase

from fab.cli.main import cli
from fab.client import FabClient, os_user
from fab.config import Settings
from fab.serve import serve
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.integration.test_goose_executor import assert_dead
from tests.integration.test_verify_fix import (
    ToyProfile,
    apply,
    ask,
    build_turn,
    plan_turn,
    propose,
    toolchain_ok,
)

pytestmark = [pytest.mark.e2e, pytest.mark.integration]

Db = AsyncDatabase[dict[str, object]]
KEY = "e2e-cli-key-123456"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Server:
    url: str
    goose: FakeGoose
    dest: Path
    thread: threading.Thread
    handle: dict[str, uvicorn.Server]
    mongo_uri: str

    def client(self) -> FabClient:
        return FabClient(self.url, KEY)

    def stop(self) -> None:
        self.handle["server"].should_exit = True
        self.thread.join(timeout=60)
        assert not self.thread.is_alive()

    def wait_for(self, task_id: str, status: str, timeout_s: float = 60) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        with self.client() as c:
            while True:
                detail = c.show(task_id)
                if detail["task"]["status"] == status:
                    return detail
                assert time.monotonic() < deadline, detail["task"]["status"]
                time.sleep(0.1)


@pytest.fixture
def server(
    mongo_url: str, db: Db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Server]:
    monkeypatch.delenv("GOOSE_MODEL", raising=False)
    monkeypatch.delenv("GOOSE_PROVIDER", raising=False)
    port = _free_port()
    goose = make_fake_goose(tmp_path / "goose")
    uri = f"{mongo_url.rstrip('/')}/{db.name}?authSource=admin"
    settings = Settings(
        api_keys={"me": KEY},  # type: ignore[dict-item]
        api_port=port,
        mongo_uri=uri,  # type: ignore[arg-type]
        workspace_root=tmp_path / "workspaces",
        goose_bin=str(goose.bin),
    )
    env = tmp_path / "cli.env"
    env.write_text(f"FAB_API_KEYS=me:{KEY}\nFAB_API_URL=http://127.0.0.1:{port}\n")
    monkeypatch.setenv("FAB_ENV_FILE", str(env))

    handle: dict[str, uvicorn.Server] = {}
    errors: list[BaseException] = []

    def keep(s: uvicorn.Server) -> None:
        handle["server"] = s

    def main() -> None:
        try:
            asyncio.run(
                serve(
                    settings,
                    runtime_options={
                        "registry": Registry([ToyProfile()]),
                        "toolchain_check": toolchain_ok,
                        "worker_options": {"lease_s": 5, "heartbeat_s": 0.05, "poll_s": 0.05},
                    },
                    on_server=keep,
                    console_log=False,
                )
            )
        except BaseException as exc:  # surfaced by the test below
            errors.append(exc)

    thread = threading.Thread(target=main, name="fab-serve", daemon=True)
    thread.start()
    srv = Server(
        f"http://127.0.0.1:{port}", goose, (tmp_path / "dest").resolve(), thread, handle, uri
    )
    deadline = time.monotonic() + 30
    while not srv.client().healthy():
        assert not errors, errors
        assert time.monotonic() < deadline, "fab --serve did not come up"
        time.sleep(0.1)
    try:
        yield srv
    finally:
        if thread.is_alive():
            srv.stop()
        logger = logging.getLogger("fab")
        for h in [h for h in logger.handlers if getattr(h, "_fab_installed", False)]:
            logger.removeHandler(h)
        logger.propagate = True
        logger.setLevel(logging.NOTSET)
        assert not errors, errors


def fab(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def test_sc1_from_the_terminal(server: Server) -> None:
    server.goose.set_turns(
        ask("Should add() accept floats?"),
        plan_turn() | {"stdout": ["goose is planning"]},
        build_turn(integ=False),
        propose(),
        apply(),
    )
    result = fab("--prompt", "Add an add() function", "--dest", str(server.dest))
    assert result.exit_code == 0, result.output
    task_id = result.stdout.split()[0]
    assert task_id.startswith("t_")

    server.wait_for(task_id, "awaiting_input")
    shown = fab("--show", task_id)
    assert "1. Should add() accept floats?" in shown.output
    assert fab("--approve", task_id).exit_code == 1  # it waits for an answer, not a decision

    answered = fab("--answer", task_id, "Integers", "only")
    assert answered.exit_code == 0, answered.output
    server.wait_for(task_id, "awaiting_approval")
    assert "waiting for your decision: plan approval" in fab("--show", task_id).output

    assert fab("--approve", task_id).exit_code == 0
    followed = fab("--logs", task_id, "--follow", "--tail", "10000")
    assert followed.exit_code == 0, followed.output
    for part in [
        "[fab] stage build started",
        "[fab] stage verify started",
        "[check]",
        "[goose] goose is planning",
        "completed",
    ]:
        assert part in followed.output, part

    listed = fab("--list").stdout.splitlines()
    assert listed[0].split(" | ")[0].strip() == "id"
    row = [line for line in listed if line.startswith(task_id)][0]
    assert [c.strip() for c in row.split("|")][2] == "completed"
    detail = server.client().show(task_id)
    assert detail["task"]["owner"] == os_user()
    assert detail["task"]["branch"] == "feature/add_an_add_function"
    assert fab("--retry", task_id).exit_code == 1  # completed tasks are not retried


def test_stopping_the_server_aborts_a_running_run_and_kills_goose(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fab.serve.SHUTDOWN_GRACE_S", 0.5)
    server.goose.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    with server.client() as c:
        task_id = c.submit(
            source_type="prompt", value="slow one", destination_type="local",
            destination=str(server.dest),
        )["task"]["id"]  # fmt: skip
    server.wait_for(task_id, "planning")
    deadline = time.monotonic() + 10
    while not (server.goose.state / "child.pid").exists():  # goose is running
        assert time.monotonic() < deadline
        time.sleep(0.05)
    server.stop()
    assert_dead(server.goose.child_pid())
    _assert_failed_with(server, task_id, "fab was stopped while the task was planning")


def _assert_failed_with(server: Server, task_id: str, message: str) -> None:
    client: MongoClient[dict[str, Any]] = MongoClient(server.mongo_uri)
    try:
        db = client.get_default_database()
        task = db.tasks.find_one({"_id": task_id})
        assert task is not None and task["status"] == "failed"
        run = db.runs.find_one({"_id": task["current_run_id"]})
        assert run is not None and message in run["error"]
        assert task.get("claimed_by") is None
    finally:
        client.close()


def test_sigterm_twice_stops_a_real_serve_process_and_kills_goose(
    mongo_url: str, db: Db, tmp_path: Path
) -> None:
    """The real `fab --serve` process: signals are handled by fab (not re-raised by uvicorn), so
    the worker aborts the run and goose dies before the process exits."""
    import os
    import signal
    import subprocess
    import sys

    goose = make_fake_goose(tmp_path / "goose")
    goose.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    port = _free_port()
    uri = f"{mongo_url.rstrip('/')}/{db.name}?authSource=admin"
    env_file = tmp_path / "serve.env"
    env_file.write_text(
        f"FAB_API_KEYS=me:{KEY}\nFAB_API_PORT={port}\nFAB_MONGO_URI={uri}\n"
        f"FAB_WORKSPACE_ROOT={tmp_path / 'ws'}\nFAB_GOOSE_BIN={goose.bin}\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FAB_", "GOOSE_"))}
    env["FAB_ENV_FILE"] = str(env_file)
    proc = subprocess.Popen(  # noqa: S603 - this interpreter running fab
        [sys.executable, "-m", "fab", "--serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        client = FabClient(f"http://127.0.0.1:{port}", KEY)
        deadline = time.monotonic() + 30
        while not client.healthy():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        task_id = client.submit(
            source_type="prompt", value="slow one", destination_type="local",
            destination=str(tmp_path / "dest"),
        )["task"]["id"]  # fmt: skip
        while not (goose.state / "child.pid").exists():
            assert time.monotonic() < deadline + 30
            time.sleep(0.05)

        proc.send_signal(signal.SIGTERM)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)  # second signal: don't wait for the grace period
        out, _ = proc.communicate(timeout=8)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, out
    assert "SIGTERM again: aborting running runs now" in out and "fab stopped" in out
    assert_dead(goose.child_pid())
    mongo: MongoClient[dict[str, Any]] = MongoClient(uri)
    try:
        task = mongo.get_default_database().tasks.find_one({"_id": task_id})
        assert task is not None and task["status"] == "failed"
    finally:
        mongo.close()


async def test_tui_against_a_real_server(server: Server) -> None:
    """The TUI on a real `fab --serve` over HTTP + SSE: answer and approve from dialogs, then
    quit promptly although a log stream is open."""
    from textual.widgets import RichLog, TextArea

    from fab.tui.app import FabApp
    from fab.tui.widgets import AnswerDialog, ConfirmDialog

    server.goose.set_turns(
        ask("Should add() accept floats?"),
        plan_turn() | {"stdout": ["goose is planning"]},
        build_turn(integ=False),
        propose(),
        apply(),
    )
    with server.client() as c:
        task_id = c.submit(
            source_type="prompt", value="Add an add() function", destination_type="local",
            destination=str(server.dest),
        )["task"]["id"]  # fmt: skip
    await asyncio.to_thread(server.wait_for, task_id, "awaiting_input")

    client = server.client()
    app = FabApp(client, refresh_s=0.2)
    async with app.run_test(size=(160, 50)) as pilot:
        # (no settle(): against a live server the log-follow worker never finishes)
        deadline = time.monotonic() + 20
        while not (app.detail and app.detail.get("interaction")):
            assert time.monotonic() < deadline
            await pilot.pause(0.05)
        assert app.selected == task_id
        assert app.detail["interaction"]["kind"] == "clarification"
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, AnswerDialog)
        app.screen.query_one(TextArea).insert("Integers only")
        await pilot.press("ctrl+s")
        await asyncio.to_thread(server.wait_for, task_id, "awaiting_approval")

        deadline = time.monotonic() + 20
        while not (
            app.detail and (app.detail.get("interaction") or {}).get("kind") == "plan_approval"
        ):
            assert time.monotonic() < deadline
            await pilot.pause(0.1)
        await pilot.press("y")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.press("y")
        await asyncio.to_thread(server.wait_for, task_id, "completed")

        log = app.query_one("#log", RichLog)
        deadline = time.monotonic() + 20
        while not any("goose is planning" in s.text for s in log.lines):
            assert time.monotonic() < deadline
            await pilot.pause(0.1)
        started = time.monotonic()
        await pilot.press("q")
    assert time.monotonic() - started < 5
    client.close()
