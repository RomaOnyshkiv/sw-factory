"""`fab --tui` with Textual's Pilot against a fake client (T17)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from click.testing import CliRunner
from textual.widgets import DataTable, Input, RichLog, Static, TextArea

from fab.client import ClientError, LogEvent, Unreachable
from fab.tui.app import FabApp
from fab.tui.widgets import AnswerDialog, ConfirmDialog, RejectDialog
from tests.unit.test_cli import QUESTION, RUN, TASK

APPROVAL = {"kind": "plan_approval", "stage": "plan", "questions": [],
            "context": "Plan files: SPEC.md\n\n- [ ] T1: add()"}  # fmt: skip


class FakeClient:
    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {
            "t_aaaaaaaa": TASK | {"id": "t_aaaaaaaa", "short_name": "first",
                                  "status": "awaiting_input"},
            "t_bbbbbbbb": TASK | {"id": "t_bbbbbbbb", "short_name": "second",
                                  "status": "awaiting_approval"},
            "t_cccccccc": TASK | {"id": "t_cccccccc", "short_name": "third", "status": "failed",
                                  "current_run_id": None},
        }  # fmt: skip
        self.interactions: dict[str, Any] = {"t_aaaaaaaa": QUESTION, "t_bbbbbbbb": APPROVAL}
        self.calls: list[tuple[Any, ...]] = []
        self.logs: dict[str, list[LogEvent]] = {
            "t_aaaaaaaa": [LogEvent(line="[fab] stage plan started"), LogEvent(),
                           LogEvent(line="[goose] thinking")],
            "t_bbbbbbbb": [LogEvent(line="[fab] plan done"), LogEvent(end_status="cancelled")],
        }  # fmt: skip
        self.fail: Exception | None = None

    def _maybe_fail(self) -> None:
        if self.fail is not None:
            raise self.fail

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self._maybe_fail()
        return [
            {"id": t["id"], "task": t["short_name"], "status": t["status"],
             "run_id": t["current_run_id"]}
            for t in self.tasks.values()
        ]  # fmt: skip

    def show(self, task_id: str) -> dict[str, Any]:
        self._maybe_fail()
        return {
            "task": self.tasks[task_id],
            "run": RUN,
            "interaction": self.interactions.get(task_id),
        }

    def _act(self, name: str, task_id: str, *args: Any) -> dict[str, Any]:
        self._maybe_fail()
        self.calls.append((name, task_id, *args))
        return {"task": self.tasks[task_id]}

    def answer(self, task_id: str, text: str) -> dict[str, Any]:
        return self._act("answer", task_id, text)

    def approve(self, task_id: str) -> dict[str, Any]:
        return self._act("approve", task_id)

    def reject(self, task_id: str, comment: str | None) -> dict[str, Any]:
        return self._act("reject", task_id, comment)

    def cancel(self, task_id: str) -> dict[str, Any]:
        return self._act("cancel", task_id)

    def retry(self, task_id: str) -> dict[str, Any]:
        return self._act("retry", task_id)

    def follow(self, task_id: str, *, tail: int = 200) -> Iterator[LogEvent]:
        yield from self.logs.get(task_id, [])


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


async def settle(app: FabApp, pilot: Any) -> None:
    """Let thread workers finish and their results reach the screen."""
    for _ in range(3):
        for _ in range(500):
            if not any(w.is_running for w in app.workers):
                break
            await pilot.pause(0.01)
        await pilot.pause()


def detail_text(app: FabApp) -> str:
    return str(app.query_one("#detail", Static).render())


def log_lines(app: FabApp) -> list[str]:
    return [strip.text for strip in app.query_one("#log", RichLog).lines]


async def test_table_detail_and_log(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#tasks", DataTable)
        assert [str(c.label) for c in table.columns.values()] == ["id", "task", "status", "run id"]
        assert table.row_count == 3
        assert table.get_row_at(2) == ["t_cccccccc", "third", "failed", "-"]
        assert app.selected == "t_aaaaaaaa"
        text = detail_text(app)
        assert "status       awaiting_input" in text and "1. CSV or JSON?" in text
        assert text.index("1. CSV or JSON?") < text.index("status")  # what waits comes first
        assert "press a to answer" in text and "fab --answer" not in text
        assert "FAIL  unit" in text
        assert log_lines(app) == ["[fab] stage plan started", "[goose] thinking"]

        await pilot.press("down")
        await settle(app, pilot)
        assert app.selected == "t_bbbbbbbb"
        assert "waiting for your decision: plan approval" in detail_text(app)
        assert "press y to approve, n to reject" in detail_text(app)
        assert log_lines(app) == ["[fab] plan done", "── task is cancelled ──"]

        client.tasks["t_aaaaaaaa"]["status"] = "planning"
        await pilot.press("r")
        await settle(app, pilot)
        assert table.get_row_at(0)[2] == "planning"
        assert app.selected == "t_bbbbbbbb" and table.cursor_row == 1  # selection survives refresh
        assert "3 tasks" in str(app.query_one("#status", Static).render())


async def test_answer_dialog(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        await pilot.press("a")
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, AnswerDialog)
        assert "1. CSV or JSON?" in str(dialog.query_one("#questions", Static).render())
        await pilot.press("ctrl+s")  # empty: refused
        assert isinstance(app.screen, AnswerDialog)
        dialog.query_one("#answer", TextArea).insert("CSV, with headers")
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        assert not isinstance(app.screen, AnswerDialog)
        assert client.calls == [("answer", "t_aaaaaaaa", "CSV, with headers")]

        await pilot.press("a")
        await pilot.pause()
        await pilot.press("escape")
        await settle(app, pilot)
        assert len(client.calls) == 1

        await pilot.press("y")  # a clarification is not a decision
        await settle(app, pilot)
        assert not isinstance(app.screen, ConfirmDialog) and len(client.calls) == 1


async def test_approve_and_reject_dialogs(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        await pilot.press("down")
        await settle(app, pilot)

        await pilot.press("a")  # an approval has no questions to answer
        await pilot.pause()
        assert not isinstance(app.screen, AnswerDialog)

        await pilot.press("y")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        assert "T1: add()" in str(app.screen.query_one("#context", Static).render())
        await pilot.press("n")
        await settle(app, pilot)
        assert client.calls == []
        await pilot.press("y")
        await pilot.pause()
        await pilot.press("y")
        await settle(app, pilot)
        assert client.calls == [("approve", "t_bbbbbbbb")]

        await pilot.press("n")
        await pilot.pause()
        assert isinstance(app.screen, RejectDialog)
        app.screen.query_one("#comment", Input).value = "split the API"
        await pilot.press("enter")
        await settle(app, pilot)
        assert client.calls[-1] == ("reject", "t_bbbbbbbb", "split the API")

        await pilot.press("n")
        await pilot.pause()
        await pilot.press("enter")  # no comment
        await settle(app, pilot)
        assert client.calls[-1] == ("reject", "t_bbbbbbbb", None)
        await pilot.press("n")
        await pilot.pause()
        await pilot.press("escape")
        await settle(app, pilot)
        assert len(client.calls) == 3


async def test_cancel_and_retry(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.press("escape")
        await settle(app, pilot)
        assert client.calls == []
        await pilot.press("c")
        await pilot.pause()
        await pilot.click("#yes")
        await settle(app, pilot)
        assert client.calls == [("cancel", "t_aaaaaaaa")]
        await pilot.press("down", "down")
        await settle(app, pilot)
        await pilot.press("t")
        await settle(app, pilot)
        assert client.calls[-1] == ("retry", "t_cccccccc")


async def test_errors_are_shown_not_raised(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        client.fail = ClientError(409, "task t_cccccccc is failed; nothing to retry")
        await pilot.press("t")
        await settle(app, pilot)
        assert any("nothing to retry" in n.message for n in app._notifications)
        client.fail = Unreachable("cannot reach the fab server at http://x")
        await pilot.press("r")
        await settle(app, pilot)
        status = app.query_one("#status", Static)
        assert "cannot refresh: cannot reach" in str(status.render())
        assert status.has_class("error")


async def test_nothing_selected(client: FakeClient) -> None:
    client.tasks.clear()
    app = FabApp(client, refresh_s=60)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        assert app.selected is None
        for key in ("a", "y", "n", "c", "t"):
            await pilot.press(key)
            await pilot.pause()
            assert app.screen is app.screen_stack[0]
        assert client.calls == []
        assert any("Select a task first" in n.message for n in app._notifications)


async def test_periodic_refresh(client: FakeClient) -> None:
    app = FabApp(client, refresh_s=0.05)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(app, pilot)
        client.tasks["t_cccccccc"]["status"] = "queued"
        await pilot.pause(0.3)
        await settle(app, pilot)
        assert app.query_one("#tasks", DataTable).get_row_at(2)[2] == "queued"


def test_cli_tui_flag_runs_the_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from fab.cli import main as cli_main
    from tests.unit.test_cli import FakeApi

    env = tmp_path / "t.env"
    env.write_text("FAB_API_KEYS=me:tui-key-123456\n")
    monkeypatch.setenv("FAB_ENV_FILE", str(env))
    api = FakeApi()
    import httpx

    from fab.client import FabClient

    monkeypatch.setattr(
        cli_main, "make_client",
        lambda s: FabClient(s.client_url, s.client_key, transport=httpx.MockTransport(api)),
    )  # fmt: skip
    ran: list[FabApp] = []
    monkeypatch.setattr(FabApp, "run", lambda self: ran.append(self))
    result = CliRunner().invoke(cli_main.cli, ["--tui"])
    assert result.exit_code == 0, result.output
    assert len(ran) == 1 and isinstance(ran[0].client, FabClient)
    assert CliRunner().invoke(cli_main.cli, ["--tui", "--list"]).exit_code == 2
