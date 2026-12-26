"""REST API (T14): bearer auth, every task endpoint, uploads, problem details, probes, OpenAPI."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import SecretStr
from pymongo.asynchronous.database import AsyncDatabase

from fab.api.app import create_app
from fab.api.auth import match_key
from fab.api.uploads import UploadError, safe_name, store
from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.models import Source, SourceType, Status
from fab.engine.cancel import CancelBoard
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine
from fab.engine.results import Done, NeedInput
from fab.engine.worker import Worker
from fab.integrations.sources import MAX_FILE_BYTES
from fab.notify.notifier import Notifier
from fab.runtime import Runtime
from fab.services.tasks import TaskService
from fab.stacks.base import DoctorReport
from fab.stacks.registry import Registry
from tests.fixtures.stages import ScriptedStages
from tests.unit.test_stacks_registry import DummyProfile

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
KEY = "k-" + "x" * 30
OTHER_KEY = "k-" + "y" * 30
AUTH = {"Authorization": f"Bearer {KEY}"}
PROBLEM = "application/problem+json"


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


class Api:
    def __init__(self, client: httpx.AsyncClient, rt: Runtime, stages: ScriptedStages) -> None:
        self.client = client
        self.rt = rt
        self.stages = stages

    async def submit(
        self, prompt: str = "Add CSV export", dest: str = "/srv/app", **kw: Any
    ) -> Any:
        body = {
            "source": {"type": "prompt", "value": prompt},
            "destination": {"type": "local", "value": dest},
        }
        r = await self.client.post("/api/v1/tasks", json=body | kw, headers=AUTH)
        assert r.status_code == 201, r.text
        return r.json()

    async def drain(self) -> None:
        await self.rt.worker.drain(timeout_s=10)


@pytest.fixture
async def api(db: Db, checkpointer: MongoDBSaver, tmp_path: Path) -> AsyncIterator[Api]:
    repos = Repos(db)
    stages = ScriptedStages(plan_results=[Done("plan ok")] * 5)
    cancels = CancelBoard()
    engine = Engine(repos, checkpointer, stages, max_fix_attempts=3, cancels=cancels)
    worker = Worker(repos, engine, cancels, worker_id="w", lease_s=5, heartbeat_s=0.05, poll_s=0.05)
    registry = Registry([DummyProfile("dummy")])
    rt = Runtime(
        repos, registry, engine, worker, TaskService(repos, engine, registry=registry), Notifier()
    )
    settings = Settings(
        api_keys={"alice": SecretStr(KEY), "ci": SecretStr(OTHER_KEY)},
        workspace_root=tmp_path / "ws",
    )
    app = create_app(rt, settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://fab.test") as client:
        yield Api(client, rt, stages)


def assert_problem(r: httpx.Response, status: int, detail_part: str = "") -> dict[str, Any]:
    assert r.status_code == status, r.text
    assert r.headers["content-type"].startswith(PROBLEM)
    body: dict[str, Any] = r.json()
    assert body["status"] == status
    assert body["type"].startswith("https://")
    assert body["title"]
    assert detail_part in body.get("detail", "")
    return body


# --- auth ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {KEY}"},
        {"Authorization": "Bearer "},
        {"Authorization": KEY},
    ],
)
async def test_api_requires_a_valid_bearer_key(api: Api, headers: dict[str, str]) -> None:
    for method, path in [
        ("GET", "/api/v1/tasks"),
        ("GET", "/api/v1/stacks"),
        ("POST", "/api/v1/tasks"),
    ]:
        r = await api.client.request(method, path, headers=headers, json={})
        body = assert_problem(r, 401, "API key")
        assert r.headers["www-authenticate"].startswith("Bearer")
        assert KEY not in r.text and "detail" in body


async def test_any_configured_key_works_and_names_the_caller(api: Api) -> None:
    task = (await api.submit())["task"]
    assert task["owner"] == "alice"
    r = await api.client.post(
        "/api/v1/tasks",
        json={
            "source": {"type": "prompt", "value": "x"},
            "destination": {"type": "local", "value": "/a"},
        },
        headers={"Authorization": f"bearer {OTHER_KEY}"},
    )
    assert r.status_code == 201 and r.json()["task"]["owner"] == "ci"


async def test_x_fab_user_names_the_human_and_is_validated(api: Api) -> None:
    task = await api.submit()
    assert task["task"]["owner"] == "alice"
    r = await api.client.post(
        "/api/v1/tasks",
        json={
            "source": {"type": "prompt", "value": "y"},
            "destination": {"type": "local", "value": "/a"},
        },
        headers=AUTH | {"X-Fab-User": "roma"},
    )
    assert r.json()["task"]["owner"] == "roma"
    r = await api.client.get("/api/v1/tasks", headers=AUTH | {"X-Fab-User": "../evil name"})
    assert_problem(r, 400, "X-Fab-User")


def test_match_key_is_exact() -> None:
    keys = {"a": SecretStr("abc"), "b": SecretStr("abcd")}
    assert match_key(keys, "abc") == "a"
    assert match_key(keys, "abcd") == "b"
    assert match_key(keys, "ab") is None
    assert match_key(keys, "abc ") is None
    assert match_key({}, "abc") is None


# --- probes and docs ----------------------------------------------------------------------------


async def test_probes_need_no_auth(api: Api) -> None:
    r = await api.client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    r = await api.client.get("/readyz")
    assert r.status_code == 200 and r.json() == {"status": "ready"}


async def test_readyz_is_503_when_mongo_does_not_answer(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down() -> None:
        raise ConnectionError("no route to host")

    monkeypatch.setattr(api.rt.repos, "ping", down)
    assert_problem(await api.client.get("/readyz"), 503, "MongoDB")

    async def hang() -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(api.rt.repos, "ping", hang)
    monkeypatch.setattr("fab.api.app.READY_TIMEOUT_S", 0.05)
    assert_problem(await api.client.get("/readyz"), 503)


async def test_readyz_asks_the_goose_runner_in_container_modes(api: Api) -> None:
    class Runner:
        up = False

        async def healthy(self) -> bool:
            return self.up

    runner = Runner()
    object.__setattr__(api.rt, "runner", runner)  # Runtime is frozen
    assert_problem(await api.client.get("/readyz"), 503, "goose runner is not reachable")
    runner.up = True
    assert (await api.client.get("/readyz")).status_code == 200


async def test_stacks_can_ask_an_async_toolchain_check(api: Api) -> None:
    async def remote(profile: Any) -> DoctorReport:
        return DoctorReport(stack=profile.id, present=tuple(profile.toolchain), missing=())

    object.__setattr__(api.rt, "toolchain_check", remote)
    r = await api.client.get("/api/v1/stacks", headers=AUTH)
    assert r.json() == [{"id": "dummy", "available": True, "missing_tools": []}]


async def test_openapi_lists_every_endpoint_and_both_create_bodies(api: Api) -> None:
    r = await api.client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    spec = (await api.client.get("/openapi.json")).json()
    paths = spec["paths"]
    for path in [
        "/api/v1/tasks",
        "/api/v1/tasks/{task_id}",
        "/api/v1/tasks/{task_id}/answer",
        "/api/v1/tasks/{task_id}/approve",
        "/api/v1/tasks/{task_id}/reject",
        "/api/v1/tasks/{task_id}/cancel",
        "/api/v1/tasks/{task_id}/retry",
        "/api/v1/stacks",
        "/healthz",
        "/readyz",
    ]:
        assert path in paths, path
    content = paths["/api/v1/tasks"]["post"]["requestBody"]["content"]
    assert set(content) == {"application/json", "multipart/form-data"}
    assert "TaskCreate" in spec["components"]["schemas"]


# --- submit, list, show -------------------------------------------------------------------------


async def test_submit_prompt_then_list_and_show(api: Api) -> None:
    r = await api.client.post(
        "/api/v1/tasks",
        json={
            "source": {"type": "prompt", "value": "Add CSV export to reports"},
            "destination": {"type": "repo", "value": "git@github.com:org/app.git"},
        },
        headers=AUTH,
    )
    assert r.status_code == 201
    detail = r.json()
    task = detail["task"]
    assert task["status"] == "queued" and task["short_name"] == "add csv export reports"
    assert task["destination"] == {"type": "repo", "value": "https://github.com/org/app"}
    assert detail["run"] is None and detail["interaction"] is None
    assert r.headers["location"] == f"http://fab.test/api/v1/tasks/{task['id']}"

    rows = (await api.client.get("/api/v1/tasks", headers=AUTH)).json()
    assert rows == [
        {"id": task["id"], "task": "add csv export reports", "status": "queued", "run_id": None}
    ]
    shown = (await api.client.get(f"/api/v1/tasks/{task['id']}", headers=AUTH)).json()
    assert shown["task"]["id"] == task["id"]


async def test_submit_jira_and_forced_stack(api: Api) -> None:
    r = await api.client.post(
        "/api/v1/tasks",
        json={
            "source": {"type": "jira", "value": "abc-123"},
            "destination": {"type": "local", "value": "/srv/app"},
            "stack": "dummy",
        },
        headers=AUTH,
    )
    task = r.json()["task"]
    assert r.status_code == 201
    assert task["source"]["ref"] == "ABC-123"
    assert task["stack"] == "dummy" and task["stack_forced"] is True


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (
            {
                "source": {"type": "prompt", "value": "x"},
                "destination": {"type": "local", "value": "/a"},
                "stack": "cobol",
            },
            "cobol",
        ),
        (
            {
                "source": {"type": "prompt", "value": "x"},
                "destination": {"type": "local", "value": "rel/path"},
            },
            "absolute",
        ),
        (
            {
                "source": {"type": "prompt", "value": "x"},
                "destination": {"type": "repo", "value": "https://gitlab.com/a/b"},
            },
            "GitHub",
        ),
        (
            {
                "source": {"type": "jira", "value": "not a key"},
                "destination": {"type": "local", "value": "/a"},
            },
            "invalid source",
        ),
        (
            {
                "source": {"type": "file", "value": "/etc/passwd"},
                "destination": {"type": "local", "value": "/a"},
            },
            "uploaded",
        ),
        (
            {
                "source": {"type": "prompt", "value": "   "},
                "destination": {"type": "local", "value": "/a"},
            },
            "invalid source",
        ),
    ],
)
async def test_submit_rejects_invalid_requests(api: Api, body: dict[str, Any], detail: str) -> None:
    r = await api.client.post("/api/v1/tasks", json=body, headers=AUTH)
    assert_problem(r, 422, detail)
    assert await api.rt.repos.tasks.list() == []


async def test_submit_schema_errors_list_the_fields(api: Api) -> None:
    r = await api.client.post("/api/v1/tasks", json={"source": {"type": "email"}}, headers=AUTH)
    body = assert_problem(r, 422)
    locs = {tuple(e["loc"]) for e in body["errors"]}
    assert ("source", "type") in locs and ("destination",) in locs
    r = await api.client.post(
        "/api/v1/tasks", content=b"{not json", headers=AUTH | {"Content-Type": "application/json"}
    )
    assert_problem(r, 422)
    r = await api.client.post(
        "/api/v1/tasks", content=b"x", headers=AUTH | {"Content-Type": "text/plain"}
    )
    assert_problem(r, 415, "content type")


async def test_list_filters_and_limits(api: Api) -> None:
    ids = [(await api.submit(f"task {i}"))["task"]["id"] for i in range(3)]
    await api.client.post(f"/api/v1/tasks/{ids[0]}/cancel", headers=AUTH)
    rows = (await api.client.get("/api/v1/tasks?status=cancelled", headers=AUTH)).json()
    assert [row["id"] for row in rows] == [ids[0]]
    rows = (await api.client.get("/api/v1/tasks?limit=2", headers=AUTH)).json()
    assert len(rows) == 2
    assert_problem(await api.client.get("/api/v1/tasks?limit=0", headers=AUTH), 422)
    assert_problem(await api.client.get("/api/v1/tasks?status=bogus", headers=AUTH), 422)


async def test_unknown_task_is_404(api: Api) -> None:
    for method, path in [
        ("GET", "/api/v1/tasks/t_zzzzzzzz"),
        ("POST", "/api/v1/tasks/t_zzzzzzzz/approve"),
        ("POST", "/api/v1/tasks/t_zzzzzzzz/cancel"),
        ("POST", "/api/v1/tasks/t_zzzzzzzz/retry"),
    ]:
        assert_problem(await api.client.request(method, path, headers=AUTH), 404, "no task")
    assert_problem(await api.client.get("/api/v1/nope", headers=AUTH), 404)


# --- human in the loop over REST ----------------------------------------------------------------


async def test_answer_then_approve_drives_the_run(api: Api) -> None:
    api.stages.plan_results = [NeedInput(["CSV or JSON?"]), Done("plan ok")]
    task_id = (await api.submit())["task"]["id"]
    await api.drain()

    shown = (await api.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()
    assert shown["task"]["status"] == "awaiting_input"
    assert shown["interaction"]["questions"] == ["CSV or JSON?"]
    assert shown["run"]["id"] == shown["task"]["current_run_id"]

    r = await api.client.post(f"/api/v1/tasks/{task_id}/approve", headers=AUTH)
    assert_problem(r, 409, "answer")
    assert_problem(
        await api.client.post(f"/api/v1/tasks/{task_id}/answer", json={"answer": ""}, headers=AUTH),
        422,
    )

    r = await api.client.post(
        f"/api/v1/tasks/{task_id}/answer",
        json={"answer": "CSV"},
        headers=AUTH | {"X-Fab-User": "roma"},
    )
    assert r.status_code == 200 and r.json()["task"]["pending_resume"] is True
    await api.drain()
    assert api.stages.calls["plan"][-1].answer == "CSV"

    shown = (await api.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()
    assert shown["task"]["status"] == "awaiting_approval"
    assert shown["interaction"]["kind"] == "plan_approval"
    r = await api.client.post(f"/api/v1/tasks/{task_id}/answer", json={"answer": "x"}, headers=AUTH)
    assert_problem(r, 409, "decision")

    assert (
        await api.client.post(f"/api/v1/tasks/{task_id}/approve", headers=AUTH)
    ).status_code == 200
    assert_problem(await api.client.post(f"/api/v1/tasks/{task_id}/approve", headers=AUTH), 409)
    await api.drain()
    done = (await api.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()
    assert done["task"]["status"] == "completed" and done["interaction"] is None
    answered = api.rt.repos.interactions.col.find({"task_id": task_id}).sort("created_at", 1)
    assert [i["answered_by"] async for i in answered] == ["roma", "alice"]


async def test_reject_with_and_without_a_comment(api: Api) -> None:
    task_id = (await api.submit())["task"]["id"]
    await api.drain()
    r = await api.client.post(
        f"/api/v1/tasks/{task_id}/reject", json={"comment": "split it"}, headers=AUTH
    )
    assert r.status_code == 200
    await api.drain()
    assert api.stages.calls["plan"][-1].feedback == "split it"
    r = await api.client.post(f"/api/v1/tasks/{task_id}/reject", headers=AUTH)
    assert r.status_code == 200
    await api.drain()
    assert (await api.rt.repos.tasks.get(task_id)).status is Status.AWAITING_APPROVAL


async def test_cancel_and_retry(api: Api) -> None:
    task_id = (await api.submit())["task"]["id"]
    assert_problem(
        await api.client.post(f"/api/v1/tasks/{task_id}/retry", headers=AUTH), 409, "queued"
    )
    r = await api.client.post(f"/api/v1/tasks/{task_id}/cancel", headers=AUTH)
    assert r.status_code == 200 and r.json()["task"]["status"] == "cancelled"
    assert_problem(
        await api.client.post(f"/api/v1/tasks/{task_id}/cancel", headers=AUTH), 409, "already"
    )
    r = await api.client.post(f"/api/v1/tasks/{task_id}/retry", headers=AUTH)
    assert r.status_code == 200 and r.json()["task"]["status"] == "queued"
    await api.drain()
    assert (await api.rt.repos.tasks.get(task_id)).status is Status.AWAITING_APPROVAL


async def test_stacks_reports_missing_tools(api: Api) -> None:
    r = await api.client.get("/api/v1/stacks", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == [
        {"id": "dummy", "available": False, "missing_tools": ["dummy-cc", "dummy-ld"]}
    ]


async def test_unexpected_errors_are_a_generic_500(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(**_: Any) -> None:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(api.rt.service, "list", boom)
    r = await api.client.get("/api/v1/tasks", headers=AUTH)
    assert_problem(r, 500, "internal error")
    assert "secret internals" not in r.text


# --- multipart uploads --------------------------------------------------------------------------


def _form(dest: str = "/srv/app", **extra: str) -> dict[str, str]:
    return {"destination_type": "local", "destination": dest} | extra


async def test_upload_a_requirements_file(api: Api, tmp_path: Path) -> None:
    r = await api.client.post(
        "/api/v1/tasks",
        files={
            "file": ("../../etc/CSV Export spec.MD", b"# CSV export\n\nAdd it.", "text/markdown")
        },
        data=_form(stack="dummy"),
        headers=AUTH,
    )
    assert r.status_code == 201, r.text
    task = r.json()["task"]
    stored = Path(task["source"]["ref"])
    assert task["source"]["type"] == SourceType.FILE.value
    assert stored.is_relative_to((tmp_path / "ws" / ".uploads").resolve())
    assert stored.name == "CSV_Export_spec.md"
    assert stored.read_bytes() == b"# CSV export\n\nAdd it."
    assert task["short_name"] == "csv export spec" and task["stack"] == "dummy"
    Source.file(str(stored))  # still a valid file source


@pytest.mark.parametrize(
    ("files", "data", "status", "detail"),
    [
        ({"file": ("spec.exe", b"MZ", "application/octet-stream")}, _form(), 415, ".exe"),
        ({"file": ("spec", b"text", "text/plain")}, _form(), 415, "(none)"),
        ({"file": ("spec.md", b"", "text/markdown")}, _form(), 422, "empty"),
        (
            {"file": ("spec.md", b"x", "text/markdown")},
            {"destination": "/a"},
            422,
            "destination_type",
        ),
        ({"file": ("spec.md", b"x", "text/markdown")}, _form(dest="relative"), 422, "absolute"),
        ({"other": ("spec.md", b"x", "text/markdown")}, _form(), 422, "'file' part"),
        ({"file": ("spec.md", b"x", "text/markdown")}, _form(stack="cobol"), 422, "cobol"),
    ],
)
async def test_upload_rejections(
    api: Api, tmp_path: Path, files: dict[str, Any], data: dict[str, str], status: int, detail: str
) -> None:
    r = await api.client.post("/api/v1/tasks", files=files, data=data, headers=AUTH)
    assert_problem(r, status, detail)
    uploads = tmp_path / "ws" / ".uploads"
    assert not uploads.exists() or not any(uploads.iterdir())
    assert await api.rt.repos.tasks.list() == []


async def test_upload_too_large_is_413(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fab.api.uploads.MAX_FILE_BYTES", 10)
    r = await api.client.post(
        "/api/v1/tasks",
        files={"file": ("spec.md", b"x" * 11, "text/markdown")},
        data=_form(),
        headers=AUTH,
    )
    assert_problem(r, 413)
    r = await api.client.post(
        "/api/v1/tasks",
        content=b"x",
        headers=AUTH
        | {
            "Content-Type": "multipart/form-data; boundary=b",
            "Content-Length": str(MAX_FILE_BYTES * 2),
        },
    )
    assert_problem(r, 413)


def test_safe_name() -> None:
    assert safe_name("../../a b/../My Spec.MD") == "My_Spec.md"
    assert safe_name("C:\\Users\\x\\req.docx") == "req.docx"
    assert safe_name("....pdf") == "requirements.pdf"
    assert len(safe_name("a" * 500 + ".txt")) <= 80
    with pytest.raises(UploadError):
        safe_name(None)
    with pytest.raises(UploadError):
        safe_name("x.md.sh")


def test_store_cleans_up_when_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    monkeypatch.setattr("fab.api.uploads.MAX_FILE_BYTES", 3)
    monkeypatch.setattr("fab.api.uploads.CHUNK", 2)
    with pytest.raises(UploadError):
        store(tmp_path, "a.md", io.BytesIO(b"abcd"))
    assert list((tmp_path / ".uploads").iterdir()) == []
    path = store(tmp_path, "a.md", io.BytesIO(b"abc"))
    assert path.read_bytes() == b"abc" and (path.parent.stat().st_mode & 0o777) == 0o700
