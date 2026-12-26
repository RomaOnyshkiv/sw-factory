"""Engine-level end to end (SPEC §9 SC-1, 5, 6, 8): Settings -> runtime -> worker, fake goose.

Everything is real except the model: MongoDB, LangGraph checkpoints, the worker and its leases,
the task service, git worktrees and the checks. Channels (CLI/REST/TUI) come in phase 4 and call
the same ``TaskService``.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.models import Destination, InteractionKind, Source, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.runtime import Runtime, build_runtime
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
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
GIT = shutil.which("git") or "git"
BRANCH = "feature/add_an_add_function"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - test helper, fixed argv
        [GIT, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@dataclass
class Factory:
    rt: Runtime
    goose: FakeGoose
    dest: Path

    async def submit(self) -> Task:
        return await self.rt.service.submit(
            Source.prompt("Add an add() function"),
            Destination.local(str(self.dest)),
            owner="roma",
        )

    async def settle(self) -> None:
        await self.rt.worker.drain(timeout_s=60)

    async def status(self, task: Task) -> Status:
        return (await self.rt.service.get(task.id)).status

    async def error(self, task: Task) -> str | None:
        stored = await self.rt.service.get(task.id)
        return (await self.rt.repos.runs.get(stored.current_run_id or "")).error


@pytest.fixture
def make_factory(
    db: Db, checkpointer: MongoDBSaver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    monkeypatch.delenv("GOOSE_MODEL", raising=False)
    monkeypatch.delenv("GOOSE_PROVIDER", raising=False)

    def make(**settings: Any) -> Factory:
        goose = make_fake_goose(tmp_path / "goose")
        config = Settings(
            workspace_root=tmp_path / "workspaces", goose_bin=str(goose.bin), **settings
        )
        rt = build_runtime(
            config,
            Repos(db),
            checkpointer,
            registry=Registry([ToyProfile()]),
            toolchain_check=toolchain_ok,
            worker_options={"lease_s": 5, "heartbeat_s": 0.05, "poll_s": 0.05},
        )
        return Factory(rt, goose, (tmp_path / "dest").resolve())

    return make


# --- SC-1: prompt -> clarification -> approve -> build -> failing verify -> fix -> delivered ----


async def test_sc1_full_happy_path_delivers_a_feature_branch(make_factory: Any) -> None:
    f: Factory = make_factory()
    f.goose.set_turns(
        ask("Should add() accept floats?"),
        plan_turn(),
        build_turn(integ=False),
        propose(),
        apply(),
    )
    task = await f.submit()

    await f.settle()
    assert await f.status(task) is Status.AWAITING_INPUT
    listed = await f.rt.service.list()
    assert [(t.id, t.status) for t in listed] == [(task.id, Status.AWAITING_INPUT)]

    await f.rt.service.answer(task.id, "Integers only", by="roma")
    await f.settle()
    assert await f.status(task) is Status.AWAITING_APPROVAL

    await f.rt.service.decide(task.id, approved=True, by="roma")
    await f.settle()

    assert await f.status(task) is Status.COMPLETED, await f.error(task)
    assert git(f.dest, "branch", "--show-current") == "main"
    delivered = set(git(f.dest, "ls-tree", "-r", "--name-only", BRANCH).splitlines())
    assert {"SPEC.md", "tasks/plan.md", "tasks/todo.md", "app.py", "tests/test_app.py"} <= delivered
    stored = await f.rt.service.get(task.id)
    run = await f.rt.repos.runs.get(stored.current_run_id or "")
    assert stored.branch == BRANCH and run.fix_attempts == 1
    assert stored.claimed_by is None


# --- SC-5: the fix budget -----------------------------------------------------------------------


@pytest.mark.parametrize("budget", [None, 5], ids=["default-3", "custom-5"])
async def test_sc5_fix_budget_exhausted_delivers_nothing(
    make_factory: Any, budget: int | None
) -> None:
    f: Factory = make_factory(**({"max_fix_attempts": budget} if budget else {}))
    attempts = budget or 3
    turns = [plan_turn(), build_turn(integ=False)]
    for _ in range(attempts):
        turns += [propose(), apply(integ=False)]
    f.goose.set_turns(*turns)
    task = await f.submit()
    await f.settle()
    await f.rt.service.decide(task.id, approved=True, by="roma")

    await f.settle()

    assert await f.status(task) is Status.FAILED
    error = await f.error(task)
    assert error is not None
    assert error.startswith(f"verification still failing after {attempts} fix attempts")
    assert git(f.dest, "branch", "--list", "feature/*") == ""  # nothing delivered
    fix_turns = [c for c in f.goose.calls() if c["opts"]["name"].endswith("-fix")]
    assert len(fix_turns) == 2 * attempts


# --- SC-6: scope expansion ----------------------------------------------------------------------


async def test_sc6_scope_expansion_blocks_until_denied(make_factory: Any) -> None:
    f: Factory = make_factory()
    f.goose.set_turns(plan_turn(), build_turn(integ=False), propose(in_scope=False))
    task = await f.submit()
    await f.settle()
    await f.rt.service.decide(task.id, approved=True, by="roma")

    await f.settle()
    assert await f.status(task) is Status.AWAITING_APPROVAL
    it = await f.rt.repos.interactions.open_for_task(task.id)
    assert it is not None and it.kind is InteractionKind.SCOPE_EXPANSION
    await f.settle()  # nothing happens while it waits
    assert await f.status(task) is Status.AWAITING_APPROVAL

    await f.rt.service.decide(task.id, approved=False, by="roma", comment="stay in scope")
    await f.settle()

    assert await f.status(task) is Status.FAILED
    assert await f.error(task) == "scope expansion denied: stay in scope"
    assert git(f.dest, "branch", "--list", "feature/*") == ""


# --- SC-8: goose model passthrough --------------------------------------------------------------


@pytest.mark.parametrize("model", ["", "claude-x"])
async def test_sc8_goose_model_flag(make_factory: Any, model: str, monkeypatch: Any) -> None:
    monkeypatch.setenv("FAB_GOOSE_MODEL", model)  # empty means unset (env_ignore_empty)
    f: Factory = make_factory()
    f.goose.set_turns(plan_turn())
    await f.submit()

    await f.settle()

    [call] = f.goose.calls()
    assert "GOOSE_MODEL" not in call["env"]
    if model:
        assert call["opts"]["model"] == "claude-x"
    else:
        assert "--model" not in call["argv"]


# --- cancel kills goose -------------------------------------------------------------------------


@pytest.fixture
async def running_worker(make_factory: Any) -> AsyncIterator[Factory]:
    f: Factory = make_factory()
    stop = asyncio.Event()
    loop = asyncio.create_task(f.rt.worker.run(stop))
    try:
        yield f
    finally:
        stop.set()
        await asyncio.wait_for(loop, timeout=30)


async def test_cancel_kills_goose_and_its_children(running_worker: Factory) -> None:
    f = running_worker
    f.goose.set_turns(plan_turn(), {"spawn_child_sleep": 60, "sleep": 60})
    task = await f.submit()
    await _until(lambda: _status(f, task, Status.AWAITING_APPROVAL))
    await f.rt.service.decide(task.id, approved=True, by="roma")
    child = f.goose.state / "child.pid"
    await _until(lambda: _exists(child))
    pid = int(child.read_text())

    await f.rt.service.cancel(task.id, by="roma")

    await _until(lambda: _status(f, task, Status.CANCELLED), limit_s=20)
    assert await f.error(task) == "cancelled by roma"
    await _until(lambda: _gone(pid), limit_s=10)
    assert git(f.dest, "branch", "--list", "feature/*") == ""


async def _until(predicate: Any, limit_s: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("condition not met in time")
        await asyncio.sleep(0.05)


async def _status(f: Factory, task: Task, status: Status) -> bool:
    return await f.status(task) is status


async def _exists(path: Path) -> bool:
    return path.is_file() and bool(path.read_text().strip())


async def _gone(pid: int) -> bool:
    return await asyncio.to_thread(_pid_gone, pid)


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # a zombie (killed, not yet reaped by init) also counts as gone
    out = subprocess.run(  # noqa: S603 - fixed argv
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return out.startswith("Z") or out == ""
