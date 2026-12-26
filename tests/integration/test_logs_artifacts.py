"""Run logs (tail + SSE follow) and artifact downloads over REST (T15)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from fab.domain.models import Artifact
from fab.logging import MASK, Redactor, RunLogHandler, run_log_path
from tests.integration.test_api import AUTH, KEY, Api, api, assert_problem, checkpointer

__all__ = ["api", "checkpointer"]  # fixtures

pytestmark = pytest.mark.integration


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return (tmp_path / "ws").resolve()


@pytest.fixture
def run_logs(root: Path) -> Iterator[None]:
    """What `fab --serve` installs: engine records go to the run's log file."""
    handler = RunLogHandler(root, Redactor([KEY]))
    logger = logging.getLogger("fab")
    old = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old)


async def _waiting_task(api: Api) -> tuple[str, str]:
    task_id = (await api.submit())["task"]["id"]
    await api.drain()
    run_id = (await api.rt.repos.tasks.get(task_id)).current_run_id
    assert run_id is not None
    return task_id, run_id


# --- logs ---------------------------------------------------------------------------------------


@pytest.mark.usefixtures("run_logs")
async def test_engine_progress_lands_in_the_run_log(api: Api, root: Path) -> None:
    task_id, run_id = await _waiting_task(api)
    r = await api.client.get(f"/api/v1/tasks/{task_id}/logs", headers=AUTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert f"[fab] run {run_id} (attempt 1) of task {task_id} started" in text
    assert "[fab] stage plan started" in text

    await api.client.post(f"/api/v1/tasks/{task_id}/approve", headers=AUTH)
    await api.drain()
    text = (await api.client.get(f"/api/v1/tasks/{task_id}/logs", headers=AUTH)).text
    for line in [
        f"run {run_id} resumed",
        "stage build started",
        "stage verify started",
        f"run {run_id} completed",
    ]:
        assert line in text, line
    assert run_log_path(root, task_id, run_id).is_file()


async def test_tail_redacts_and_limits(api: Api, root: Path) -> None:
    task_id, run_id = await _waiting_task(api)
    path = run_log_path(root, task_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"line {i}\n" for i in range(300)) + f"leaked {KEY} and ghp_{'x' * 36}\n"
    )

    lines = (await api.client.get(f"/api/v1/tasks/{task_id}/logs", headers=AUTH)).text.splitlines()
    assert len(lines) == 200 and lines[0] == "line 101"
    assert lines[-1] == f"leaked {MASK} and {MASK}"
    lines = (
        await api.client.get(f"/api/v1/tasks/{task_id}/logs?tail=2", headers=AUTH)
    ).text.splitlines()
    assert lines == ["line 299", f"leaked {MASK} and {MASK}"]
    assert (await api.client.get(f"/api/v1/tasks/{task_id}/logs?tail=0", headers=AUTH)).text == ""
    assert_problem(await api.client.get(f"/api/v1/tasks/{task_id}/logs?tail=-1", headers=AUTH), 422)


async def test_logs_of_a_task_without_a_run_or_log_are_empty(api: Api) -> None:
    task_id = (await api.submit())["task"]["id"]
    r = await api.client.get(f"/api/v1/tasks/{task_id}/logs", headers=AUTH)
    assert r.status_code == 200 and r.text == ""
    task_id, _ = await _waiting_task(api)
    assert (await api.client.get(f"/api/v1/tasks/{task_id}/logs", headers=AUTH)).text == ""


async def test_logs_of_another_tasks_run_are_404(api: Api) -> None:
    first, run_id = await _waiting_task(api)
    other, _ = await _waiting_task(api)
    assert_problem(
        await api.client.get(f"/api/v1/tasks/{other}/logs?run={run_id}", headers=AUTH), 404, run_id
    )
    assert_problem(
        await api.client.get(f"/api/v1/tasks/{first}/logs?run=r_zzzzzzzz", headers=AUTH), 404
    )
    assert_problem(
        await api.client.get(f"/api/v1/tasks/{first}/logs?run=../../x", headers=AUTH), 422
    )
    assert_problem(await api.client.get("/api/v1/tasks/t_zzzzzzzz/logs", headers=AUTH), 404)
    assert (
        await api.client.get(f"/api/v1/tasks/{first}/logs?run={run_id}", headers=AUTH)
    ).status_code == 200


async def test_follow_streams_new_lines_until_the_run_ends(
    api: Api, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fab.api.routes.logs.POLL_S", 0.02)
    task_id, run_id = await _waiting_task(api)
    path = run_log_path(root, task_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("old 1\nold 2\npart")

    async def writer() -> None:
        await asyncio.sleep(0.1)
        with path.open("a") as f:
            f.write(f"ial\nnew with {KEY}\n")
        await asyncio.sleep(0.1)
        with path.open("a") as f:
            f.write("last\n")
        await asyncio.sleep(0.1)
        await api.rt.service.cancel(task_id, by="roma")

    job = asyncio.create_task(writer())
    async with asyncio.timeout(10):
        r = await api.client.get(f"/api/v1/tasks/{task_id}/logs?follow=1&tail=1", headers=AUTH)
    await job
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = [e for e in r.text.split("\n\n") if e]
    assert events == [
        "data: old 2",
        "data: partial",
        f"data: new with {MASK}",
        "data: last",
        "event: end\ndata: cancelled",
    ]


async def test_follow_ends_at_once_for_a_finished_task_and_waits_for_a_first_run(
    api: Api, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fab.api.routes.logs.POLL_S", 0.02)
    monkeypatch.setattr("fab.api.routes.logs.HEARTBEAT_S", 0.0)
    task_id = (await api.submit())["task"]["id"]

    async def later() -> None:
        await asyncio.sleep(0.1)
        await api.drain()  # creates the run; it waits for approval
        run_id = (await api.rt.repos.tasks.get(task_id)).current_run_id
        assert run_id is not None
        path = run_log_path(root, task_id, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("first run line\n")
        await asyncio.sleep(0.1)
        await api.rt.service.cancel(task_id, by="roma")

    job = asyncio.create_task(later())
    async with asyncio.timeout(10):
        r = await api.client.get(f"/api/v1/tasks/{task_id}/logs?follow=1", headers=AUTH)
    await job
    assert "data: first run line\n\n" in r.text and ": keep-alive\n\n" in r.text
    assert r.text.endswith("event: end\ndata: cancelled\n\n")

    async with asyncio.timeout(5):
        r = await api.client.get(f"/api/v1/tasks/{task_id}/logs?follow=1", headers=AUTH)
    assert r.text.endswith("event: end\ndata: cancelled\n\n")


# --- artifacts ----------------------------------------------------------------------------------


async def _add_artifact(api: Api, run_id: str, path: Path, name: str | None = None) -> Artifact:
    data = path.read_bytes() if path.exists() else b""
    artifact = Artifact(
        name=name or path.name,
        path=str(path),
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )
    await api.rt.repos.runs.add_artifact(run_id, artifact)
    return artifact


async def test_download_an_artifact(api: Api, root: Path) -> None:
    task_id, run_id = await _waiting_task(api)
    patch = root / task_id / f"{run_id}.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_bytes(b"<script>alert(1)</script>\ndiff --git a/x b/x\n")
    await _add_artifact(api, run_id, patch)

    r = await api.client.get(f"/api/v1/tasks/{task_id}/artifacts/{run_id}.patch", headers=AUTH)
    assert r.status_code == 200
    assert r.content == patch.read_bytes()
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"] == f'attachment; filename="{run_id}.patch"'
    r = await api.client.get(
        f"/api/v1/tasks/{task_id}/artifacts/{run_id}.patch?run={run_id}", headers=AUTH
    )
    assert r.status_code == 200


async def test_artifact_refusals(api: Api, root: Path, tmp_path: Path) -> None:
    task_id, run_id = await _waiting_task(api)
    other_id, _ = await _waiting_task(api)
    outside = tmp_path / "secret.txt"
    outside.write_text("not yours")
    await _add_artifact(api, run_id, outside, name="evil")
    sibling = root / other_id / "x.bin"  # another task's directory
    sibling.parent.mkdir(parents=True, exist_ok=True)
    sibling.write_text("other task")
    await _add_artifact(api, run_id, sibling, name="sibling")
    link = root / task_id / "link.bin"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    await _add_artifact(api, run_id, link, name="link")
    await _add_artifact(api, run_id, root / task_id / "gone.bin", name="gone")

    base = f"/api/v1/tasks/{task_id}/artifacts"
    for name in ["evil", "sibling", "link", "nope"]:
        r = await api.client.get(f"{base}/{name}", headers=AUTH)
        assert_problem(r, 404, "no artifact")
        assert "not yours" not in r.text
    assert_problem(await api.client.get(f"{base}/gone", headers=AUTH), 410, "no longer")
    assert_problem(await api.client.get(f"{base}/..%2F..%2Fsecret.txt", headers=AUTH), 404)
    assert_problem(
        await api.client.get(f"/api/v1/tasks/{other_id}/artifacts/evil?run={run_id}", headers=AUTH),
        404,
    )
    fresh = (await api.submit())["task"]["id"]
    assert_problem(await api.client.get(f"/api/v1/tasks/{fresh}/artifacts/x", headers=AUTH), 404)
    assert_problem(await api.client.get(f"{base}/evil", headers={}), 401)
