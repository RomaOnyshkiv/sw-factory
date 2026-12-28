"""Small engine helpers on their less-travelled paths."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from fab.domain.enums import CheckKind
from fab.domain.models import Check, Destination, FixProposalRecord, Run, Source, Task
from fab.engine import test_guard
from fab.engine.nodes import deliver
from fab.engine.nodes.common import raise_if_cancelled
from fab.engine.nodes.intake import Intake
from fab.engine.nodes.verify import VerifyStage
from fab.engine.results import StageFailed
from fab.integrations.git import Git, GitError
from fab.integrations.sources import SourceLoader
from fab.stacks.base import CheckSpec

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


class FixedTree(Git):
    def __init__(self, tree: str | None) -> None:
        super().__init__()
        self.tree = tree

    async def snapshot(self, cwd: Path, *, noise: Any = ()) -> str:
        if self.tree is None:
            raise GitError("not a git repository")
        return self.tree


def verify_stage(git: Git) -> VerifyStage:
    return VerifyStage(None, None, git=git, hil_port="/dev/ttyUSB0")  # type: ignore[arg-type]


def passed(name: str) -> Check:
    return Check(name=name, kind=CheckKind.UNIT, command=["x"], exit_code=0, ok_exit_codes=[0],
                 duration_s=0.1)  # fmt: skip


async def test_verify_reuses_checks_only_for_the_same_tree_with_every_result(
    tmp_path: Path,
) -> None:
    profile: Any = SimpleNamespace(noise=("build/**",))
    specs = [CheckSpec(name=n, kind=CheckKind.UNIT, command=("x",)) for n in ("unit", "lint")]
    _, run = task_and_run()
    run = run.model_copy(update={"verified_tree": "t1", "checks": [passed("unit"), passed("lint")]})

    reused = await verify_stage(FixedTree("t1"))._reuse(run, tmp_path, profile, specs)
    assert [c.name for c in reused or []] == ["unit", "lint"]
    assert await verify_stage(FixedTree("t2"))._reuse(run, tmp_path, profile, specs) is None
    assert await verify_stage(FixedTree(None))._reuse(run, tmp_path, profile, specs) is None
    missing = run.model_copy(update={"checks": [passed("unit")]})  # e.g. a check added since
    assert await verify_stage(FixedTree("t1"))._reuse(missing, tmp_path, profile, specs) is None
