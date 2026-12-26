"""T21: the local and the remote (goose_runner) goose executor and check runner keep one contract.

Every contract test runs twice: ``local`` starts processes directly, ``remote`` goes through a
real goose_runner served by uvicorn on a local port (the fake goose stands in for goose). The
remote-only tests at the end cover the shim's own rules: token, paths, disconnects, ``/which``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from pydantic import SecretStr

from fab.config import Settings
from fab.domain.enums import CheckKind
from fab.domain.models import Stage
from fab.engine.checks import EXIT_CANCELLED, EXIT_NOT_FOUND, EXIT_TIMEOUT, LocalCheckRunner
from fab.goose.executor import GooseRequest, GooseStatus, LocalGooseExecutor, TurnExecutor
from fab.goose.protocol import Questions, StageDone
from fab.goose.remote import (
    RemoteCheckRunner,
    RemoteGooseExecutor,
    RemoteToolchainCheck,
    RunnerClient,
    RunnerError,
)
from fab.runtime import build_checks, build_executor, build_toolchain_check
from fab.stacks.base import CheckSpec, doctor
from goose_runner.app import create_app
from tests.fixtures.goose import FakeGoose, make_fake_goose

pytestmark = pytest.mark.integration

TOKEN = "runner-token-for-tests-0123"
PY = sys.executable
DONE = {".fab/stage_done.json": {"stage": "plan", "summary": "Plan ready", "stack": "python"}}


# --- a real shim on a local port ----------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Shim:
    url: str
    root: Path

    def client(self, token: str = TOKEN) -> RunnerClient:
        return RunnerClient(self.url, SecretStr(token))


def start_shim(root: Path, goose_bin: str) -> tuple[Shim, Callable[[], None]]:
    app = create_app(token=TOKEN, workspace_root=root, goose_bin=goose_bin, kill_grace_s=1)
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("goose_runner did not start")
        time.sleep(0.02)

    def stop() -> None:
        server.should_exit = True
        thread.join(10)

    return Shim(f"http://127.0.0.1:{port}", root), stop


@pytest.fixture
def fake(tmp_path: Path) -> FakeGoose:
    return make_fake_goose(tmp_path / "fake")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = (tmp_path / "workspaces").resolve()
    path.mkdir()
    return path


@pytest.fixture
def ws(root: Path) -> Path:
    path = root / "t_x" / "r_y"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def shim(root: Path, fake: FakeGoose) -> Iterator[Shim]:
    running, stop = start_shim(root, str(fake.bin))
    yield running
    stop()


@pytest.fixture(params=["local", "remote"])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def make_goose(
    kind: str, fake: FakeGoose, request: pytest.FixtureRequest
) -> Callable[..., TurnExecutor]:
    def make(**kw: Any) -> TurnExecutor:
        if kind == "local":
            return LocalGooseExecutor(goose_bin=str(fake.bin), kill_grace_s=1, **kw)
        shim: Shim = request.getfixturevalue("shim")
        return RemoteGooseExecutor(shim.client(), **kw)

    return make


@pytest.fixture
def make_checks(kind: str, request: pytest.FixtureRequest) -> Callable[..., LocalCheckRunner]:
    def make(**kw: Any) -> LocalCheckRunner:
        if kind == "local":
            return LocalCheckRunner(kill_grace_s=1, **kw)
        shim: Shim = request.getfixturevalue("shim")
        return RemoteCheckRunner(shim.client(), kill_grace_s=1, **kw)

    return make


def goose_request(ws: Path, **kw: Any) -> GooseRequest:
    fields: dict[str, Any] = {"prompt": "Write the plan.", "session": "t_x-plan", **kw}
    return GooseRequest(stage=Stage.PLAN, workspace=ws, **fields)


def spec(code: str, *, timeout_s: float | None = None, name: str = "unit") -> CheckSpec:
    return CheckSpec(name=name, kind=CheckKind.UNIT, command=(PY, "-c", code), timeout_s=timeout_s)


def assert_dead(pid: int) -> None:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError(f"process {pid} is still alive")


async def pid_of(path: Path) -> int:
    for _ in range(200):
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        await asyncio.sleep(0.05)
    raise AssertionError(f"no pid in {path}")


# --- goose contract ---------------------------------------------------------------------------


async def test_goose_turn_streams_output_and_reads_the_signal(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"stdout": ["thinking...", "writing spec"], "write": {"SPEC.md": "# S", **DONE}})
    lines: list[str] = []
    result = await make_goose().run(goose_request(ws), on_output=lines.append)
    assert result.status is GooseStatus.OK and isinstance(result.signal, StageDone)
    assert "thinking..." in lines and "writing spec" in lines
    [call] = fake.calls()
    assert call["opts"]["name"] == "t_x-plan" and Path(call["cwd"]) == ws


async def test_goose_questions_and_resume(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns(
        {"write": {".fab/questions.json": {"questions": ["CSV or JSON?"]}}}, {"write": DONE}
    )
    executor = make_goose()
    first = await executor.run(goose_request(ws))
    assert isinstance(first.signal, Questions) and first.signal.questions == ["CSV or JSON?"]
    second = await executor.run(goose_request(ws, prompt="CSV", resume=True))
    assert isinstance(second.signal, StageDone)
    assert fake.calls()[1]["opts"]["resume"] is True


async def test_goose_missing_signal_gets_one_repair_turn(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"stdout": ["forgot"]}, {"write": DONE})
    result = await make_goose().run(goose_request(ws))
    assert result.status is GooseStatus.OK and result.repaired


async def test_goose_nonzero_exit_fails(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"exit_code": 3})
    result = await make_goose().run(goose_request(ws))
    assert result.status is GooseStatus.FAILED and result.exit_code == 3
    assert result.error == "goose failed with exit code 3"


async def test_goose_timeout_kills_the_whole_group(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    started = time.monotonic()
    result = await make_goose(timeout_s=1.5).run(goose_request(ws))
    assert result.status is GooseStatus.TIMEOUT and result.error == "goose timed out after 2s"
    assert time.monotonic() - started < 10
    assert_dead(fake.child_pid())


async def test_goose_cancel_event_stops_it(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    cancel = asyncio.Event()
    task = asyncio.create_task(make_goose().run(goose_request(ws), cancel=cancel))
    fake_pid = await pid_of(fake.state / "child.pid")
    cancel.set()
    result = await asyncio.wait_for(task, 10)
    assert result.status is GooseStatus.CANCELLED
    assert_dead(fake_pid)


async def test_cancelling_the_calling_task_kills_goose(
    make_goose: Callable[..., TurnExecutor], fake: FakeGoose, ws: Path
) -> None:
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    task = asyncio.create_task(make_goose().run(goose_request(ws)))
    child = await pid_of(fake.state / "child.pid")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert_dead(child)


async def test_goose_gets_provider_and_model_but_no_secrets(
    make_goose: Callable[..., TurnExecutor],
    fake: FakeGoose,
    ws: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("FAB_RUNNER_TOKEN", TOKEN)
    fake.set_turns({"write": DONE})
    await make_goose(provider="anthropic", model="claude-x").run(goose_request(ws))
    [call] = fake.calls()
    assert (call["opts"]["provider"], call["opts"]["model"]) == ("anthropic", "claude-x")
    assert "GITHUB_TOKEN" not in call["env"] and "FAB_RUNNER_TOKEN" not in call["env"]


async def test_missing_goose_binary_fails(kind: str, ws: Path, root: Path) -> None:
    if kind == "local":
        executor: TurnExecutor = LocalGooseExecutor(goose_bin="/nonexistent/goose")
        result = await executor.run(goose_request(ws))
    else:
        shim, stop = start_shim(root, "/nonexistent/goose")
        try:
            result = await RemoteGooseExecutor(shim.client()).run(goose_request(ws))
        finally:
            stop()
    assert result.status is GooseStatus.FAILED
    assert result.error == "goose binary not found: /nonexistent/goose" or "not found" in (
        result.error or ""
    )


# --- check contract ---------------------------------------------------------------------------


async def test_check_pass_and_fail_with_output(
    make_checks: Callable[..., LocalCheckRunner], ws: Path
) -> None:
    lines: list[str] = []
    runner = make_checks()
    ok = await runner.run(spec("print('all good')"), ws, on_output=lines.append)
    assert ok.passed and ok.exit_code == 0 and "all good" in ok.log_tail and lines == ["all good"]
    bad = await runner.run(spec("import sys; print('boom', file=sys.stderr); sys.exit(2)"), ws)
    assert not bad.passed and bad.exit_code == 2 and "boom" in bad.log_tail


async def test_check_timeout_kills_the_group(
    make_checks: Callable[..., LocalCheckRunner], ws: Path
) -> None:
    pidfile = ws / "child.pid"
    code = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pidfile)!r}, 'w').write(str(p.pid)); time.sleep(60)"
    )
    check = await make_checks().run(spec(code, timeout_s=1.5), ws)
    assert check.exit_code == EXIT_TIMEOUT and "timed out" in check.log_tail
    assert_dead(int(pidfile.read_text()))


async def test_check_cancel(make_checks: Callable[..., LocalCheckRunner], ws: Path) -> None:
    cancel = asyncio.Event()
    task = asyncio.create_task(
        make_checks().run(
            spec("import time; print('go', flush=True); time.sleep(60)"), ws, cancel=cancel
        )
    )
    await asyncio.sleep(1)
    cancel.set()
    check = await asyncio.wait_for(task, 10)
    assert check.exit_code == EXIT_CANCELLED


async def test_check_with_a_missing_tool(
    make_checks: Callable[..., LocalCheckRunner], ws: Path
) -> None:
    missing = CheckSpec(name="lint", kind=CheckKind.STATIC, command=("no-such-tool-xyz", "."))
    check = await make_checks().run(missing, ws)
    assert (
        check.exit_code == EXIT_NOT_FOUND
        and "command not found: no-such-tool-xyz" in check.log_tail
    )


async def test_check_children_see_no_secrets(
    make_checks: Callable[..., LocalCheckRunner], ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JIRA_API_TOKEN", "jira-secret")
    monkeypatch.setenv("FAB_RUNNER_TOKEN", TOKEN)
    code = (
        "import os; print([k for k in ('JIRA_API_TOKEN', 'FAB_RUNNER_TOKEN') if k in os.environ])"
    )
    check = await make_checks().run(spec(code), ws)
    assert check.log_tail.strip() == "[]"


# --- the shim's own rules ---------------------------------------------------------------------


async def test_every_job_endpoint_needs_the_token(shim: Shim, ws: Path) -> None:
    with pytest.raises(RunnerError, match="FAB_RUNNER_TOKEN was rejected"):
        await RemoteCheckRunner(shim.client("wrong-token-0123456789")).run(spec("pass"), ws)
    async with httpx.AsyncClient(base_url=shim.url) as client:
        for path in ("/run", "/exec", "/cancel", "/which"):
            assert (await client.post(path, json={})).status_code == 401
        health = (await client.get("/healthz")).json()
        assert health == {"ok": True, "goose": True}


async def test_paths_must_stay_inside_the_workspace_root(shim: Shim, tmp_path: Path) -> None:
    runner = RemoteCheckRunner(shim.client())
    for cwd in (tmp_path, shim.root, shim.root / ".." / "fake", Path("relative")):
        with pytest.raises(RunnerError, match="refused /exec"):
            await runner.run(spec("pass"), cwd)
    ws = shim.root / "t_x"
    ws.mkdir()
    goose = RemoteGooseExecutor(shim.client())
    result = await goose._process(  # a prompt file outside the root is refused too
        goose_request(ws), tmp_path / "prompt.md", None, None
    )
    assert "prompt_file must be inside the workspace root" in (result.note or "")


async def test_a_dropped_connection_kills_the_job(shim: Shim, ws: Path) -> None:
    pidfile = ws / "child.pid"
    code = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pidfile)!r}, 'w').write(str(p.pid)); "
        "print('started', flush=True); time.sleep(60)"
    )
    body = {"id": "j_drop", "argv": [PY, "-c", code], "cwd": str(ws), "timeout_s": 60}
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with (
        httpx.AsyncClient(base_url=shim.url, headers=headers) as client,
        client.stream("POST", "/exec", json=body) as response,
    ):
        async for raw in response.aiter_lines():
            if json.loads(raw).get("text") == "started":
                break  # leave without reading the rest: the connection closes
    assert_dead(int(pidfile.read_text()))


async def test_a_job_id_runs_once_and_unknown_jobs_cannot_be_cancelled(
    shim: Shim, ws: Path
) -> None:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = {
        "id": "j_once",
        "argv": [PY, "-c", "import time; time.sleep(30)"],
        "cwd": str(ws),
        "timeout_s": 60,
    }
    async with httpx.AsyncClient(base_url=shim.url, headers=headers, timeout=30) as client:
        async with client.stream("POST", "/exec", json=body) as first:
            assert first.status_code == 200
            await asyncio.sleep(0.3)
            assert (await client.post("/exec", json=body)).status_code == 409
            assert (await client.post("/cancel", json={"id": "j_once"})).status_code == 200
            events = [json.loads(line) async for line in first.aiter_lines() if line]
        assert events[-1]["type"] == "end" and events[-1]["outcome"] == "cancelled"
        assert (await client.post("/cancel", json={"id": "j_once"})).status_code == 404


async def test_quiet_jobs_send_pings(shim: Shim, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("goose_runner.app.PING_S", 0.2)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = {
        "id": "j_quiet",
        "argv": [PY, "-c", "import time; time.sleep(1)"],
        "cwd": str(ws),
        "timeout_s": 60,
    }
    async with (
        httpx.AsyncClient(base_url=shim.url, headers=headers, timeout=30) as client,
        client.stream("POST", "/exec", json=body) as response,
    ):
        kinds = [json.loads(line)["type"] async for line in response.aiter_lines() if line]
    assert "ping" in kinds and kinds[-1] == "end"


async def test_unreachable_runner(ws: Path) -> None:
    client = RunnerClient(f"http://127.0.0.1:{free_port()}", SecretStr(TOKEN))
    assert await client.healthy() is False
    result = await RemoteGooseExecutor(client).run(goose_request(ws))
    assert result.status is GooseStatus.FAILED and "is not reachable" in (result.error or "")
    with pytest.raises(RunnerError, match="is not reachable"):
        await RemoteCheckRunner(client).run(spec("pass"), ws)


async def test_toolchain_check_asks_the_goose_container(shim: Shim) -> None:
    class Profile:
        id = "demo"
        toolchain = ("git", "no-such-tool-xyz")

    report = await RemoteToolchainCheck(shim.client())(Profile())  # type: ignore[arg-type]
    assert report.present == ("git",) and report.missing == ("no-such-tool-xyz",)
    assert await shim.client().healthy() is True


def test_runtime_picks_local_or_remote_by_mode(tmp_path: Path) -> None:
    local = Settings(workspace_root=tmp_path)
    assert isinstance(build_executor(local), LocalGooseExecutor)
    assert type(build_checks(local)) is LocalCheckRunner
    assert build_toolchain_check(local) is doctor
    docker = Settings(
        mode="docker",  # type: ignore[arg-type]
        api_keys={"ci": SecretStr("a-real-key-123")},
        runner_token=SecretStr(TOKEN),
        goose_runner_url="http://goose:8421",
        workspace_root=tmp_path,
    )
    executor = build_executor(docker)
    assert (
        isinstance(executor, RemoteGooseExecutor)
        and executor.client.base_url == "http://goose:8421"
    )
    assert isinstance(build_checks(docker), RemoteCheckRunner)
    assert isinstance(build_toolchain_check(docker), RemoteToolchainCheck)
