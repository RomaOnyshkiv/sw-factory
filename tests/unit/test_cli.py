"""`fab` CLI against a mocked API (T16): actions, usage rules, rendering and exit codes."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner, Result

from fab import __version__
from fab.cli import main as cli_main
from fab.cli.main import cli
from fab.client import FabClient, os_user

KEY = "cli-test-key-1234"
TASK = {
    "id": "t_abcdefgh",
    "short_name": "add csv export",
    "source": {"type": "prompt", "ref": "Add CSV export\nwith details", "content_hash": None},
    "destination": {"type": "local", "value": "/srv/app"},
    "owner": "roma",
    "status": "awaiting_input",
    "stack": "python",
    "stack_forced": True,
    "current_run_id": "r_abcdefgh",
    "branch": "feature/add_csv_export",
    "pr_url": None,
    "created_at": "2026-12-26T10:00:00Z",
    "updated_at": "2026-12-26T10:05:00Z",
}
RUN = {
    "id": "r_abcdefgh",
    "attempt_no": 1,
    "fix_attempts": 1,
    "error": None,
    "stage_history": [
        {"stage": "plan", "outcome": "succeeded", "started_at": "2026-12-26T10:00:00Z",
         "ended_at": "2026-12-26T10:01:09Z"},
        {"stage": "build", "outcome": "running", "started_at": "2026-12-26T10:01:09Z",
         "ended_at": None},
    ],
    "checks": [
        {"name": "pytest unit", "kind": "unit", "command": ["pytest"], "exit_code": 1,
         "ok_exit_codes": [0], "duration_s": 1.25, "log_tail": ""},
        {"name": "uv sync", "kind": "build", "command": ["uv"], "exit_code": 0,
         "ok_exit_codes": [0], "duration_s": 0.4, "log_tail": ""},
    ],
    "artifacts": [{"name": "r_abcdefgh.patch", "path": "/x", "sha256": "0" * 64, "size": 12}],
}  # fmt: skip
QUESTION = {"kind": "clarification", "stage": "plan", "questions": ["CSV or JSON?", "Headers?"],
            "context": None}  # fmt: skip


class FakeApi:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        self.healthy = True
        self.on("GET", "/healthz", lambda r: httpx.Response(200 if self.healthy else 503))

    def on(self, method: str, path: str, fn: Callable[[httpx.Request], httpx.Response]) -> None:
        self.routes[(method, path)] = fn

    def json(self, method: str, path: str, body: Any, status: int = 200) -> None:
        self.on(method, path, lambda r: httpx.Response(status, json=body))

    def problem(self, method: str, path: str, status: int, detail: str) -> None:
        body = {"type": "x", "title": "t", "status": status, "detail": detail}
        self.on(method, path, lambda r: httpx.Response(status, json=body))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        fn = self.routes.get((request.method, request.url.path))
        if fn is None:
            return httpx.Response(404, json={"detail": f"no route {request.url.path}"})
        return fn(request)

    def last(self, path: str) -> httpx.Request:
        return [r for r in self.requests if r.url.path == path][-1]


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeApi]:
    env = tmp_path / "test.env"
    env.write_text(f"FAB_API_KEYS=me:{KEY}\nFAB_WORKSPACE_ROOT={tmp_path / 'ws'}\n")
    monkeypatch.setenv("FAB_ENV_FILE", str(env))
    for name in ("FAB_API_KEY", "FAB_API_URL", "FAB_MODE", "FAB_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeApi()
    monkeypatch.setattr(
        cli_main,
        "make_client",
        lambda s: FabClient(s.client_url, s.client_key, transport=httpx.MockTransport(fake)),
    )
    yield fake


def run(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


# --- basics and usage ---------------------------------------------------------------------------


def test_version_flag_prints_version() -> None:
    result = run("--version")
    assert result.exit_code == 0
    assert result.output.strip() == f"fab {__version__}"


def test_no_action_prints_help_and_exits_with_usage_error() -> None:
    result = run()
    assert result.exit_code == 2
    assert "Usage: fab" in result.output and "Exit codes" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--list", "--show", "t_x"], "one action per call, not --list and --show"),
        (["--approve", "t_x", "--cancel", "t_x"], "--approve and --cancel"),
        (["--list", "--follow"], "--follow does not apply to --list; it goes with --logs"),
        (["--show", "t_x", "--dest", "/a"], "--dest does not apply to --show"),
        (["--approve", "t_x", "--comment", "no"], "--comment does not apply"),
        (["--list", "extra", "words"], "TEXT does not apply to --list"),
        (["--logs", "t_x", "--limit", "3"], "--limit does not apply"),
        (["--prompt", "x"], "exactly one destination"),
        (["--prompt", "x", "--dest", "/a", "--repo", "https://github.com/o/r"], "exactly one"),
        (["--answer", "t_x"], "give the answer as text or --answer-file"),
    ],
)
def test_usage_errors_exit_2(api: FakeApi, args: list[str], message: str) -> None:
    result = run(*args)
    assert result.exit_code == 2, result.output
    assert message in result.output
    assert not [r for r in api.requests if r.url.path.startswith("/api")]


def test_config_error_exits_78(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAB_MAX_FIX_ATTEMPTS", "0")
    result = run("--list")
    assert result.exit_code == 78 and "FAB_MAX_FIX_ATTEMPTS" in result.output


def test_config_masks_secrets(api: FakeApi) -> None:
    result = run("--config")
    assert result.exit_code == 0
    assert "FAB_API_KEYS=me:***" in result.output and KEY not in result.output


# --- submit -------------------------------------------------------------------------------------


def test_prompt_submit_sends_user_key_and_absolute_dest(
    api: FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.json("POST", "/api/v1/tasks", {"task": TASK | {"status": "queued"}, "run": None,
                                       "interaction": None}, status=201)  # fmt: skip
    monkeypatch.chdir(tmp_path)
    result = run("--prompt", "Add CSV export", "--dest", "app", "--stack", "python")
    assert result.exit_code == 0, result.output
    assert "t_abcdefgh queued: add csv export" in result.output
    assert "fab --logs t_abcdefgh --follow" in result.output
    req = api.last("/api/v1/tasks")
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert req.headers["x-fab-user"] == os_user()
    assert json.loads(req.content) == {
        "source": {"type": "prompt", "value": "Add CSV export"},
        "destination": {"type": "local", "value": str((tmp_path / "app").resolve())},
        "stack": "python",
    }


def test_jira_submit_to_a_repo(api: FakeApi) -> None:
    api.json("POST", "/api/v1/tasks", {"task": TASK}, status=201)
    result = run("--jira", "ABC-1", "--repo", "https://github.com/o/r", "--summary", "short")
    assert result.exit_code == 0
    assert json.loads(api.last("/api/v1/tasks").content) == {
        "source": {"type": "jira", "value": "ABC-1"},
        "destination": {"type": "repo", "value": "https://github.com/o/r"},
        "summary": "short",
    }


def test_file_submit_uploads_multipart(api: FakeApi, tmp_path: Path) -> None:
    spec = tmp_path / "req.md"
    spec.write_text("# CSV export\n")
    api.json("POST", "/api/v1/tasks", {"task": TASK}, status=201)
    result = run("--file", str(spec), "--dest", str(tmp_path))
    assert result.exit_code == 0, result.output
    req = api.last("/api/v1/tasks")
    assert req.headers["content-type"].startswith("multipart/form-data")
    body = req.content
    assert b'filename="req.md"' in body and b"# CSV export" in body
    assert b'name="destination_type"\r\n\r\nlocal' in body


def test_missing_file_is_a_usage_error() -> None:
    result = run("--file", "/no/such/file.md", "--dest", "/a")
    assert result.exit_code == 2 and "does not exist" in result.output


# --- list / show --------------------------------------------------------------------------------


def test_list_prints_the_id_task_status_run_table(api: FakeApi) -> None:
    rows = [
        {
            "id": "t_aaaaaaaa",
            "task": "add csv export",
            "status": "completed",
            "run_id": "r_11111111",
        },
        {"id": "t_bbbbbbbb", "task": "x", "status": "queued", "run_id": None},
    ]
    api.json("GET", "/api/v1/tasks", rows)
    result = run("--list", "--status", "completed", "--limit", "5")
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "id         | task           | status    | run id",
        "t_aaaaaaaa | add csv export | completed | r_11111111",
        "t_bbbbbbbb | x              | queued    | -",
    ]
    assert dict(api.last("/api/v1/tasks").url.params) == {"limit": "5", "status": "completed"}


def test_show_renders_timeline_checks_and_questions(api: FakeApi) -> None:
    api.json("GET", "/api/v1/tasks/t_abcdefgh", {"task": TASK, "run": RUN, "interaction": QUESTION})
    out = run("--show", "t_abcdefgh").output
    for part in [
        "t_abcdefgh  add csv export",
        "status       awaiting_input",
        "source       prompt: Add CSV export…",
        "stack        python (forced)",
        "branch       feature/add_csv_export",
        "run          r_abcdefgh (attempt 1, fix attempts 1)",
        "plan     succeeded",
        "69s",
        "build    running",
        "FAIL  unit        pytest unit",
        "pass  build       uv sync",
        "r_abcdefgh.patch  12 bytes",
        "1. CSV or JSON?",
        "2. Headers?",
        'fab --answer t_abcdefgh "..."',
    ]:
        assert part in out, part


def test_show_renders_an_approval(api: FakeApi) -> None:
    context = "\n".join(f"plan line {i}" for i in range(50))
    approval = {"kind": "plan_approval", "stage": "plan", "questions": [], "context": context}
    task = TASK | {"status": "awaiting_approval", "stack": None, "stack_forced": False}
    api.json("GET", "/api/v1/tasks/t_abcdefgh", {"task": task, "run": RUN | {"error": "boom"},
                                                 "interaction": approval})  # fmt: skip
    out = run("--show", "t_abcdefgh").output
    assert "waiting for your decision: plan approval" in out
    assert "plan line 39" in out and "plan line 40" not in out and "10 more lines" in out
    assert "fab --approve t_abcdefgh" in out and "stack        not chosen yet" in out
    assert "error        boom" in out


# --- actions ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "path", "body", "verb"),
    [
        (["--answer", "t_abcdefgh", "CSV,", "with", "headers"], "answer",
         {"answer": "CSV, with headers"}, "answered"),
        (["--approve", "t_abcdefgh"], "approve", None, "approved"),
        (["--reject", "t_abcdefgh", "--comment", "split it"], "reject",
         {"comment": "split it"}, "rejected"),
        (["--reject", "t_abcdefgh"], "reject", {"comment": None}, "rejected"),
        (["--cancel", "t_abcdefgh"], "cancel", None, "cancel requested"),
        (["--retry", "t_abcdefgh"], "retry", None, "queued again"),
    ],
)  # fmt: skip
def test_actions_post_and_report(
    api: FakeApi, args: list[str], path: str, body: Any, verb: str
) -> None:
    url = f"/api/v1/tasks/t_abcdefgh/{path}"
    api.json("POST", url, {"task": TASK | {"status": "planning"}})
    result = run(*args)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"t_abcdefgh {verb}: now planning"
    sent = api.last(url).content
    assert (json.loads(sent) if sent else None) == body


def test_answer_from_a_file(api: FakeApi, tmp_path: Path) -> None:
    answer = tmp_path / "a.md"
    answer.write_text("Use CSV.\n\nWith headers.\n")
    api.json("POST", "/api/v1/tasks/t_abcdefgh/answer", {"task": TASK})
    assert run("--answer", "t_abcdefgh", "--answer-file", str(answer)).exit_code == 0
    assert json.loads(api.last("/api/v1/tasks/t_abcdefgh/answer").content) == {
        "answer": "Use CSV.\n\nWith headers.\n"
    }
    assert run("--answer", "t_abcdefgh", "text", "--answer-file", str(answer)).exit_code == 2


# --- logs ---------------------------------------------------------------------------------------


def test_logs_tail(api: FakeApi) -> None:
    api.on("GET", "/api/v1/tasks/t_abcdefgh/logs", lambda r: httpx.Response(200, text="a\nb\n"))
    result = run("--logs", "t_abcdefgh", "--tail", "2")
    assert result.exit_code == 0 and result.output == "a\nb\n"
    assert api.last("/api/v1/tasks/t_abcdefgh/logs").url.params["tail"] == "2"


@pytest.mark.parametrize(("status", "code"), [("completed", 0), ("failed", 1), ("cancelled", 1)])
def test_logs_follow_streams_and_exits_by_outcome(api: FakeApi, status: str, code: int) -> None:
    sse = f": keep-alive\n\ndata: one\n\ndata: two: with colon\n\nevent: end\ndata: {status}\n\n"
    api.on(
        "GET",
        "/api/v1/tasks/t_abcdefgh/logs",
        lambda r: httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}),
    )
    result = CliRunner().invoke(cli, ["--logs", "t_abcdefgh", "--follow"])
    assert result.exit_code == code
    assert result.stdout == "one\ntwo: with colon\n"
    assert f"task t_abcdefgh is {status}" in result.stderr
    assert api.last("/api/v1/tasks/t_abcdefgh/logs").url.params["follow"] == "1"


def test_logs_follow_without_an_end_event_is_an_error(api: FakeApi) -> None:
    api.on(
        "GET", "/api/v1/tasks/t_abcdefgh/logs", lambda r: httpx.Response(200, text="data: x\n\n")
    )
    result = run("--logs", "t_abcdefgh", "--follow")
    assert result.exit_code == 3 and "ended before the run did" in result.output


def test_logs_follow_unknown_task(api: FakeApi) -> None:
    api.problem("GET", "/api/v1/tasks/t_zzzzzzzz/logs", 404, "no task t_zzzzzzzz")
    result = run("--logs", "t_zzzzzzzz", "--follow")
    assert result.exit_code == 1 and "fab: no task t_zzzzzzzz" in result.output


# --- errors and the server ----------------------------------------------------------------------


def test_refused_and_server_errors(api: FakeApi) -> None:
    api.problem("POST", "/api/v1/tasks/t_abcdefgh/approve", 409, "task waits for an answer")
    result = run("--approve", "t_abcdefgh")
    assert result.exit_code == 1 and "fab: task waits for an answer" in result.output
    api.on("GET", "/api/v1/tasks", lambda r: httpx.Response(500, text="oops"))
    result = run("--list")
    assert result.exit_code == 4 and "fab: oops" in result.output
    api.json("POST", "/api/v1/tasks", {"detail": "the request is not valid", "errors": [
        {"loc": ["body", "source", "type"], "msg": "bad"}]}, status=422)  # fmt: skip
    result = run("--prompt", "x", "--dest", "/a")
    assert result.exit_code == 1 and "the request is not valid (source.type: bad)" in result.output


def test_unreachable_server_outside_local_mode_exits_3(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.healthy = False
    monkeypatch.setenv("FAB_MODE", "docker")
    monkeypatch.setenv("FAB_API_KEYS", f"me:{KEY}")
    monkeypatch.setenv("FAB_RUNNER_TOKEN", "r" * 32)
    spawned: list[object] = []
    monkeypatch.setattr("fab.serve.spawn_background", lambda h: spawned.append(h) or 1)
    result = run("--list")
    assert result.exit_code == 3 and "no fab server answers" in result.output
    monkeypatch.setenv("FAB_MODE", "local")
    monkeypatch.setenv("FAB_API_URL", "http://fab.example:9000")
    result = run("--list")
    assert result.exit_code == 3 and "http://fab.example:9000" in result.output
    assert spawned == []


def test_local_mode_starts_a_missing_server(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    api.healthy = False
    api.json("GET", "/api/v1/tasks", [])

    def spawn(healthy: Callable[[], bool]) -> int:
        assert healthy() is False
        api.healthy = True
        return 4242

    monkeypatch.setattr("fab.serve.spawn_background", spawn)
    result = CliRunner().invoke(cli, ["--list"])
    assert result.exit_code == 0, result.output
    assert "starting one in the background" in result.stderr and "pid 4242" in result.stderr
    assert result.stdout.startswith("id | task | status | run id")


def test_failed_background_start_exits_3(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    from fab.serve import ServeError

    api.healthy = False

    def spawn(healthy: Callable[[], bool]) -> int:
        raise ServeError("the fab server exited with code 3")

    monkeypatch.setattr("fab.serve.spawn_background", spawn)
    result = run("--list")
    assert result.exit_code == 3 and "exited with code 3" in result.output


# --- stacks / doctor ----------------------------------------------------------------------------


def test_stacks_and_doctor_in_local_mode(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    result = run("--stacks")
    assert result.exit_code == 0 and "python" in result.output.split()
    from fab.stacks import base

    monkeypatch.setattr(base.doctor, "__defaults__", (lambda tool: None,))
    result = run("--doctor")
    assert result.exit_code == 1 and "python  missing: " in result.output
    monkeypatch.setattr(base.doctor, "__defaults__", (lambda tool: f"/usr/bin/{tool}",))
    result = run("--doctor")
    assert result.exit_code == 0 and "python  ok" in result.output
    assert not api.requests


def test_doctor_asks_the_server_outside_local_mode(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAB_MODE", "docker")
    monkeypatch.setenv("FAB_API_KEYS", f"me:{KEY}")
    monkeypatch.setenv("FAB_RUNNER_TOKEN", "r" * 32)
    api.json("GET", "/api/v1/stacks", [{"id": "python", "available": True, "missing_tools": []},
                                       {"id": "rust", "available": False,
                                        "missing_tools": ["cargo"]}])  # fmt: skip
    result = run("--doctor")
    assert result.exit_code == 1
    assert result.output.splitlines() == ["python  ok", "rust    missing: cargo"]


# --- client helpers -----------------------------------------------------------------------------


def test_os_user_is_sanitised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "Roma Onyshkiv")
    assert os_user() == "Roma_Onyshkiv"
    monkeypatch.setattr("getpass.getuser", lambda: "..")
    assert os_user() == "unknown"

    def broken() -> str:
        raise KeyError("no passwd entry")

    monkeypatch.setattr("getpass.getuser", broken)
    assert os_user() == "unknown"


def test_client_url_and_key_defaults(api: FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    from fab.config import Settings

    s = Settings(api_keys={"a": "k1-xxxxxx", "b": "k2-xxxxxx"}, api_host="0.0.0.0", api_port=9)  # type: ignore[arg-type]  # noqa: S104
    assert s.client_url == "http://127.0.0.1:9" and s.client_key == "k1-xxxxxx"
    s = Settings(api_host="::1", api_key="own-key-xx", api_url="https://fab.example/")  # type: ignore[arg-type]
    assert s.client_url == "https://fab.example" and s.client_key == "own-key-xx"
    assert Settings(api_host="::1").client_url == "http://[::1]:8420"
