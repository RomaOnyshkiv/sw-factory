import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.models import Destination, Source, Status, Task

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def step(mongo_url: str, db_name: str, task_id: str, action: str) -> str:
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "tests.integration.engine_proc", mongo_url, db_name, task_id,
         action],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip().splitlines()[-1]


async def test_run_survives_process_crash_at_approval(
    mongo_url: str, db: AsyncDatabase[dict[str, object]]
) -> None:
    repos = Repos(db)
    task = Task.new(
        source=Source.prompt("Add CSV export"), destination=Destination.local("/srv/app"),
        owner="roma", now=datetime(2026, 12, 25, tzinfo=UTC),
    )  # fmt: skip
    await repos.tasks.insert(task)

    assert step(mongo_url, db.name, task.id, "start") == "awaiting_approval"
    assert (await repos.tasks.get(task.id)).status is Status.AWAITING_APPROVAL

    assert step(mongo_url, db.name, task.id, "approve") == "completed"
    assert (await repos.tasks.get(task.id)).status is Status.COMPLETED
