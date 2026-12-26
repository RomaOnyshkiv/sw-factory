import asyncio
import os
import time
from pathlib import Path

import pytest

from fab.domain.models import Stage
from fab.goose.executor import GooseRequest, GooseStatus, LocalGooseExecutor
from fab.goose.protocol import FAB_DIR, FixProposal, Questions, StageDone
from tests.fixtures.goose import FakeGoose, make_fake_goose

pytestmark = pytest.mark.integration

DONE = {".fab/stage_done.json": {"stage": "plan", "summary": "Plan ready", "stack": "python"}}


@pytest.fixture
def fake(tmp_path: Path) -> FakeGoose:
    return make_fake_goose(tmp_path / "fake")


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return workspace


def executor(fake: FakeGoose, **kw: object) -> LocalGooseExecutor:
    return LocalGooseExecutor(goose_bin=str(fake.bin), **kw)  # type: ignore[arg-type]


def request(ws: Path, stage: Stage = Stage.PLAN, **kw: object) -> GooseRequest:
    fields: dict[str, object] = {"prompt": "Write the plan.", "session": "t_x-plan", **kw}
    return GooseRequest(stage=stage, workspace=ws, **fields)  # type: ignore[arg-type]


async def test_stage_done_and_streamed_output(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"stdout": ["thinking...", "writing spec"], "write": {"SPEC.md": "# S", **DONE}})
    lines: list[str] = []

    result = await executor(fake).run(request(ws), on_output=lines.append)

    assert result.status is GooseStatus.OK
    assert result.signal == StageDone(summary="Plan ready", stack="python")
    assert lines == ["thinking...", "writing spec"]
    assert (ws / "SPEC.md").read_text() == "# S"
    [call] = fake.calls()
    assert call["cwd"] == str(ws.resolve())
    assert call["opts"]["name"] == "t_x-plan" and call["opts"]["resume"] is False


async def test_prompt_file_has_prompt_and_protocol_footer(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"write": DONE})

    await executor(fake).run(request(ws))

    prompt = fake.calls()[0]["prompt"]
    assert prompt.startswith("Write the plan.")
    assert ".fab/stage_done.json" in prompt
    assert Path(fake.calls()[0]["opts"]["instructions"]).is_relative_to(ws / FAB_DIR)


async def test_questions_signal(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"write": {".fab/questions.json": {"questions": ["Which DB?"]}}})

    result = await executor(fake).run(request(ws))

    assert (result.status, result.signal) == (GooseStatus.OK, Questions(questions=["Which DB?"]))


async def test_resume_after_answer_and_previous_signal_archived(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns(
        {"write": {".fab/questions.json": {"questions": ["Which DB?"]}}},
        {"expect": {"resume": True, "prompt_contains": "Postgres"}, "write": DONE},
    )
    ex = executor(fake)

    await ex.run(request(ws))
    result = await ex.run(request(ws, prompt="Answers: Postgres", resume=True))

    assert result.signal == StageDone(summary="Plan ready", stack="python")
    assert not (ws / FAB_DIR / "questions.json").exists()
    assert (ws / FAB_DIR / "history").is_dir()


async def test_fix_proposal_signal(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"write": {".fab/fix_proposal.json": {
        "in_scope": False, "files": ["src/db.py"], "reason": "schema bug"}}})  # fmt: skip

    result = await executor(fake).run(request(ws, stage=Stage.FIX))

    assert result.signal == FixProposal(in_scope=False, files=["src/db.py"], reason="schema bug")


async def test_invalid_signal_gets_one_repair_turn(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns(
        {"write": {".fab/stage_done.json": "{oops"}},
        {"expect": {"resume": True, "prompt_contains": "invalid JSON"}, "write": DONE},
    )

    result = await executor(fake).run(request(ws))

    assert result.status is GooseStatus.OK
    assert result.repaired is True
    assert len(fake.calls()) == 2


async def test_missing_signal_gets_repair_turn(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"stdout": ["done!"]}, {"expect": {"resume": True}, "write": DONE})

    result = await executor(fake).run(request(ws))

    assert (result.status, result.repaired) == (GooseStatus.OK, True)


async def test_second_protocol_failure_fails(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({}, {})

    result = await executor(fake).run(request(ws))

    assert result.status is GooseStatus.PROTOCOL_ERROR
    assert result.signal is None
    assert "no signal file" in (result.error or "")
    assert len(fake.calls()) == 2


async def test_nonzero_exit_is_failed_without_repair(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"stdout": ["provider error"], "exit_code": 3})

    result = await executor(fake).run(request(ws))

    assert (result.status, result.exit_code) == (GooseStatus.FAILED, 3)
    assert "exit code 3" in (result.error or "")
    assert len(fake.calls()) == 1


async def test_timeout_kills_whole_process_group(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    started = time.monotonic()

    result = await executor(fake, timeout_s=1.5, kill_grace_s=1).run(request(ws))

    assert result.status is GooseStatus.TIMEOUT
    assert time.monotonic() - started < 10
    assert_dead(fake.child_pid())


async def test_cancel_event_stops_goose(fake: FakeGoose, ws: Path) -> None:
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    cancel = asyncio.Event()

    task = asyncio.create_task(executor(fake, kill_grace_s=1).run(request(ws), cancel=cancel))
    await asyncio.sleep(1)
    cancel.set()
    result = await asyncio.wait_for(task, 10)

    assert result.status is GooseStatus.CANCELLED
    assert_dead(fake.child_pid())


async def test_cancelling_the_task_kills_goose(fake: FakeGoose, ws: Path) -> None:
    """`fab --serve` shutting down cancels the driving task: goose must not outlive it."""
    fake.set_turns({"spawn_child_sleep": 60, "sleep": 60})
    task = asyncio.create_task(executor(fake, kill_grace_s=1).run(request(ws)))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert_dead(fake.child_pid())


async def test_provider_model_passed_and_secrets_not_inherited(
    fake: FakeGoose, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("FAB_API_KEYS", "a:b")
    fake.set_turns({"write": DONE})

    await executor(fake, provider="anthropic", model="claude-x").run(request(ws))

    [call] = fake.calls()
    assert (call["opts"]["provider"], call["opts"]["model"]) == ("anthropic", "claude-x")
    assert "GITHUB_TOKEN" not in call["env"] and "FAB_API_KEYS" not in call["env"]


async def test_missing_goose_binary(ws: Path) -> None:
    result = await LocalGooseExecutor(goose_bin="/nonexistent/goose").run(request(ws))

    assert result.status is GooseStatus.FAILED
    assert "not found" in (result.error or "")


def assert_dead(pid: int) -> None:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # A killed child may linger as a zombie of its (dead) parent until reaped by init.
        if _is_zombie(pid):
            return
        time.sleep(0.1)
    pytest.fail(f"process {pid} still alive")


def _is_zombie(pid: int) -> bool:
    import subprocess

    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)  # noqa: S603, S607
    return out.stdout.strip().startswith("Z")
