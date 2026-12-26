"""Per-run cancel signals inside one fabric process.

The worker sets a run's event when it sees a cancel request on the task; the stages pass the same
event to goose and to the check runner, which kill their process groups. A cancel request itself
lives in MongoDB (``Task.cancel_requested_by``), so any channel in any process can make one.
"""

from __future__ import annotations

import asyncio


class CancelBoard:
    def __init__(self) -> None:
        self._events: dict[str, asyncio.Event] = {}

    def event(self, run_id: str) -> asyncio.Event:
        return self._events.setdefault(run_id, asyncio.Event())

    def cancel(self, run_id: str) -> None:
        self.event(run_id).set()

    def is_cancelled(self, run_id: str) -> bool:
        event = self._events.get(run_id)
        return event is not None and event.is_set()

    def drop(self, run_id: str) -> None:
        self._events.pop(run_id, None)
