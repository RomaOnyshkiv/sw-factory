"""Small engine helpers on their less-travelled paths."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from fab.domain.models import Destination, FixProposalRecord, Run, Source, Task
from fab.engine import test_guard
from fab.engine.nodes import deliver
from fab.engine.nodes.common import raise_if_cancelled
from fab.engine.nodes.intake import Intake
from fab.engine.results import StageFailed
from fab.integrations.sources import SourceLoader

T0 = datetime(2026, 12, 28, tzinfo=UTC)


def test_raise_if_cancelled_only_when_the_event_is_set() -> None:
    raise_if_cancelled(None)
    event = asyncio.Event()
    raise_if_cancelled(event)
    event.set()
    with pytest.raises(StageFailed, match="cancelled"):
        raise_if_cancelled(event)


def test_the_test_inventory_skips_files_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests").mkdir()
    readable = tmp_path / "tests" / "test_a.py"
    broken = tmp_path / "tests" / "test_b.py"
    readable.write_text("def test_one():\n    pass\n")
    broken.write_text("def test_two():\n    pass\n")
    real = Path.read_text

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == broken:
            raise PermissionError("no access")
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)
    assert set(test_guard.snapshot(tmp_path)) == {"tests/test_a.py"}


def task_and_run() -> tuple[Task, Run]:
    task = Task.new(
        source=Source.prompt("Add X"), destination=Destination.local("/srv/app"), owner="roma"
    )
    return task, Run.new(task_id=task.id, attempt_no=1)


async def test_pr_body_counts_fix_proposals(tmp_path: Path) -> None:
    task, run = task_and_run()
    run = run.model_copy(
        update={
            "fix_proposals": [
                FixProposalRecord(
                    attempt=1, in_scope=True, files=["a.py"], reason="r", created_at=T0
                )
            ]
        }
    )
    body = await deliver.pr_body(task, run, tmp_path, "Add X")
    assert "Fix proposals during the run: 1." in body


async def test_pr_body_points_to_files_with_no_room_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "SPEC.md").write_text("s" * 5_000)
    (tmp_path / "tasks" / "plan.md").write_text("p" * 5_000)
    task, run = task_and_run()
    monkeypatch.setattr(deliver, "PR_BODY_MAX", 500)  # the head takes almost all of it

    body = await deliver.pr_body(task, run, tmp_path, "Add X")

    assert "see `SPEC.md` on the branch (too long for this description)" in body
    assert "see `tasks/plan.md` on the branch" in body
    assert "<details>" not in body


async def test_intake_stores_the_source_hash_only_when_it_changed() -> None:
    update = AsyncMock()
    repos: Any = SimpleNamespace(tasks=SimpleNamespace(update=update))
    intake = Intake(repos, SourceLoader(), None, None)  # type: ignore[arg-type]
    task, _ = task_and_run()

    first = await intake._load(task)  # new task: the hash is stored
    update.assert_awaited_once_with(task.id, source=first.source)

    seen = task.model_copy(update={"source": first.source})
    await intake._load(seen)  # a retry of the same text: nothing to store
    assert update.await_count == 1
