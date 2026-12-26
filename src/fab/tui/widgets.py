"""Dialogs of the TUI: answer, confirm, reject (each returns its result to a callback)."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static, TextArea


class AnswerDialog(ModalScreen[str | None]):
    """Shows goose's questions; returns the typed answer, or None when cancelled."""

    BINDINGS = [
        Binding("escape", "dismiss_none", "Cancel"),
        Binding("ctrl+s", "submit", "Send", priority=True),
    ]

    def __init__(self, task_id: str, questions: list[str]) -> None:
        super().__init__()
        self.task_id = task_id
        self.questions = questions

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"{self.task_id} asks:", classes="title")
            text = "\n".join(f"{i}. {q}" for i, q in enumerate(self.questions, 1))
            yield Static(text, markup=False, id="questions")
            yield TextArea(id="answer")
            yield Label("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Send (ctrl+s)", variant="primary", id="send")
                yield Button("Cancel (esc)", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#answer", TextArea).focus()

    def action_submit(self) -> None:
        text = self.query_one("#answer", TextArea).text.strip()
        if not text:
            self.query_one("#error", Label).update("Type an answer first.")
            return
        self.dismiss(text)

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "send":
            self.action_submit()
        else:
            self.dismiss(None)


class ConfirmDialog(ModalScreen[bool]):
    """Yes / no question; returns True only for an explicit yes."""

    BINDINGS = [
        Binding("y", "answer(True)", "Yes"),
        Binding("n,escape", "answer(False)", "No"),
    ]

    def __init__(self, message: str, *, context: str | None = None) -> None:
        super().__init__()
        self.message = message
        self.context = context

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.message, classes="title")
            if self.context:
                yield Static(self.context, markup=False, id="context")
            with Horizontal(classes="buttons"):
                yield Button("Yes (y)", variant="primary", id="yes")
                yield Button("No (n)", id="no")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class RejectDialog(ModalScreen[str | None]):
    """Reject with an optional comment; returns the comment ("" for none) or None if cancelled."""

    BINDINGS = [Binding("escape", "dismiss_none", "Cancel")]

    def __init__(self, task_id: str, what: str) -> None:
        super().__init__()
        self.task_id = task_id
        self.what = what

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"Reject the {self.what} of {self.task_id}?", classes="title")
            yield Input(placeholder="What should change? (optional, enter to reject)", id="comment")
            with Horizontal(classes="buttons"):
                yield Button("Reject", variant="error", id="reject")
                yield Button("Cancel (esc)", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#comment", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "reject":
            self.dismiss(self.query_one("#comment", Input).value.strip())
        else:
            self.dismiss(None)
