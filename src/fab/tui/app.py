"""`fab --tui`: live task table, detail pane, log follow, and dialogs to answer and decide.

A thin client of the REST API like the CLI: every call goes through :class:`~fab.client.FabClient`
in a thread worker, so a slow server never freezes the screen. The table refreshes every
:data:`REFRESH_S` seconds; the selected task's run log is followed over SSE.
"""

from __future__ import annotations

from typing import Any, Protocol

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import DataTable, Footer, Header, RichLog, Static
from textual.worker import get_current_worker

from fab.cli import render
from fab.client import ClientError, LogEvent, Unreachable
from fab.tui.widgets import AnswerDialog, ConfirmDialog, RejectDialog

REFRESH_S = 2.0
LOG_TAIL = 200
COLUMNS = ("id", "task", "status", "run id")
APPROVAL_NAMES = {
    "plan_approval": "plan",
    "scope_expansion": "scope expansion",
    "hil_flash": "flash request",
}


class TuiClient(Protocol):
    """What the TUI needs from :class:`~fab.client.FabClient` (tests pass a fake)."""

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]: ...
    def show(self, task_id: str) -> dict[str, Any]: ...
    def answer(self, task_id: str, text: str) -> dict[str, Any]: ...
    def approve(self, task_id: str) -> dict[str, Any]: ...
    def reject(self, task_id: str, comment: str | None) -> dict[str, Any]: ...
    def cancel(self, task_id: str) -> dict[str, Any]: ...
    def retry(self, task_id: str) -> dict[str, Any]: ...
    def follow(self, task_id: str, *, tail: int = 200) -> Any: ...


class FabApp(App[None]):
    TITLE = "fab"
    SUB_TITLE = "software factory"
    CSS_PATH = "app.tcss"
    BINDINGS = [
        Binding("a", "answer", "Answer"),
        Binding("y", "approve", "Approve"),
        Binding("n", "reject", "Reject"),
        Binding("c", "cancel_task", "Cancel"),
        Binding("t", "retry", "Retry"),
        Binding("r", "refresh", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, client: TuiClient, *, refresh_s: float = REFRESH_S) -> None:
        super().__init__()
        self.client = client
        self.refresh_s = refresh_s
        self.selected: str | None = None
        self.detail: dict[str, Any] | None = None
        self.rows: list[dict[str, Any]] = []

    # --- layout ---------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="main"):
            table: DataTable[str] = DataTable(id="tasks", cursor_type="row", zebra_stripes=True)
            yield table
            with Vertical(id="side"):
                with VerticalScroll(id="detail-box"):
                    yield Static("Select a task.", id="detail", markup=False)
                yield RichLog(id="log", max_lines=5000, wrap=False, markup=False)
        yield Static("", id="status", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        # Kept as references: query_one() searches the active screen, which is a dialog
        # whenever one is open, while refreshes keep arriving.
        self.table: DataTable[str] = self.query_one("#tasks", DataTable)
        self.detail_view = self.query_one("#detail", Static)
        self.log_view = self.query_one("#log", RichLog)
        self.status_bar = self.query_one("#status", Static)
        for name in COLUMNS:
            self.table.add_column(name, key=name)
        self.table.focus()
        self.table.border_title = "tasks"
        self.query_one("#detail-box").border_title = "detail"
        self.log_view.border_title = "log"
        self.action_refresh()
        self.set_interval(self.refresh_s, self.action_refresh)

    # --- refresh --------------------------------------------------------------------------------

    def action_refresh(self) -> None:
        self._load(self.selected)

    @work(thread=True, exclusive=True, group="load")
    def _load(self, task_id: str | None) -> None:
        try:
            rows = self.client.list()
            detail = self.client.show(task_id) if task_id else None
        except (ClientError, Unreachable) as exc:
            self.call_from_thread(self._status, f"cannot refresh: {_message(exc)}", error=True)
            return
        self.call_from_thread(self._apply, rows, task_id, detail)

    def _apply(self, rows: list[dict[str, Any]], task_id: str | None, detail: Any) -> None:
        self.rows = rows
        table = self.table
        ids = [row["id"] for row in rows]
        cells = {
            row["id"]: (row["id"], row["task"], row["status"], row.get("run_id") or "-")
            for row in rows
        }
        if ids == [key.value for key in table.rows]:
            for task, values in cells.items():  # in place: the cursor and scroll stay put
                for column, value in zip(COLUMNS, values, strict=True):
                    if table.get_cell(task, column) != value:
                        table.update_cell(task, column, value)
        else:
            with self.prevent(DataTable.RowHighlighted):  # a rebuild is not a selection
                table.clear()
                for task, values in cells.items():
                    table.add_row(*values, key=task)
                if self.selected in ids:
                    table.move_cursor(row=ids.index(self.selected), animate=False)
            if self.selected not in ids and rows:
                self._select(ids[0])
        if detail is not None and task_id == self.selected:
            self._show_detail(detail)
        self._status(f"{len(rows)} tasks · {self.selected or 'no task selected'}")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        key = event.row_key.value if event.row_key is not None else None
        if key is not None and key != self.selected:
            self._select(key)

    def _select(self, task_id: str) -> None:
        self.selected = task_id
        self.detail = None
        self.detail_view.update(f"loading {task_id}…")
        log = self.log_view
        log.clear()
        log.border_title = f"log · {task_id}"
        self._load(task_id)
        self._follow(task_id)

    def _show_detail(self, detail: dict[str, Any]) -> None:
        self.detail = detail
        self.detail_view.update(Text(render.detail(detail, waiting_first=True)))

    # --- log follow -----------------------------------------------------------------------------

    @work(thread=True, exclusive=True, group="follow")
    def _follow(self, task_id: str) -> None:
        worker = get_current_worker()
        try:
            events: Any = self.client.follow(task_id, tail=LOG_TAIL)
            for event in events:
                if worker.is_cancelled:
                    return
                self.call_from_thread(self._log_event, task_id, event)
                if event.end_status is not None:
                    return
        except (ClientError, Unreachable) as exc:
            if not worker.is_cancelled:
                self.call_from_thread(self._status, f"log: {_message(exc)}", error=True)

    def _log_event(self, task_id: str, event: LogEvent) -> None:
        if task_id != self.selected:
            return
        log = self.log_view
        if event.line is not None:
            log.write(event.line)
        elif event.end_status is not None:
            log.write(f"── task is {event.end_status} ──")

    # --- actions --------------------------------------------------------------------------------

    def _current(self) -> tuple[str, dict[str, Any] | None] | None:
        if self.selected is None:
            self.notify("Select a task first.", severity="warning")
            return None
        return self.selected, (self.detail or {}).get("interaction")

    def action_answer(self) -> None:
        current = self._current()
        if current is None:
            return
        task_id, it = current
        if not it or it["kind"] != "clarification":
            self.notify(f"{task_id} has no open questions.", severity="warning")
            return

        def done(text: str | None) -> None:
            if text:
                self._call(f"answered {task_id}", self.client.answer, task_id, text)

        self.push_screen(AnswerDialog(task_id, list(it.get("questions") or [])), done)

    def _approval(self) -> tuple[str, dict[str, Any]] | None:
        current = self._current()
        if current is None:
            return None
        task_id, it = current
        if not it or it["kind"] == "clarification":
            self.notify(f"{task_id} waits for no decision.", severity="warning")
            return None
        return task_id, it

    def action_approve(self) -> None:
        found = self._approval()
        if found is None:
            return
        task_id, it = found
        what = APPROVAL_NAMES.get(it["kind"], it["kind"])

        def done(yes: bool | None) -> None:
            if yes:
                self._call(f"approved the {what} of {task_id}", self.client.approve, task_id)

        self.push_screen(
            ConfirmDialog(f"Approve the {what} of {task_id}?", context=it.get("context")), done
        )

    def action_reject(self) -> None:
        found = self._approval()
        if found is None:
            return
        task_id, it = found
        what = APPROVAL_NAMES.get(it["kind"], it["kind"])

        def done(comment: str | None) -> None:
            if comment is not None:
                self._call(
                    f"rejected the {what} of {task_id}",
                    self.client.reject,
                    task_id,
                    comment or None,
                )

        self.push_screen(RejectDialog(task_id, what), done)

    def action_cancel_task(self) -> None:
        current = self._current()
        if current is None:
            return
        task_id, _ = current

        def done(yes: bool | None) -> None:
            if yes:
                self._call(f"cancel requested for {task_id}", self.client.cancel, task_id)

        self.push_screen(ConfirmDialog(f"Cancel {task_id}? A running goose is stopped."), done)

    def action_retry(self) -> None:
        current = self._current()
        if current is not None:
            task_id, _ = current
            self._call(f"{task_id} queued again", self.client.retry, task_id)

    @work(thread=True, group="actions")
    def _call(self, done: str, fn: Any, *args: Any) -> None:
        try:
            fn(*args)
        except (ClientError, Unreachable) as exc:
            self.call_from_thread(self.notify, _message(exc), severity="error", title="fab")
            return
        self.call_from_thread(self.notify, done, title="fab")
        self.call_from_thread(self._after_action)

    def _after_action(self) -> None:
        self.action_refresh()
        if self.selected:
            self._follow(self.selected)  # a retry starts a new run: follow that one
            self.log_view.clear()

    # --- status line ----------------------------------------------------------------------------

    def _status(self, text: str, *, error: bool = False) -> None:
        bar = self.status_bar
        bar.update(text)
        bar.set_class(error, "error")


def _message(exc: Exception) -> str:
    return exc.detail if isinstance(exc, ClientError) else str(exc)
