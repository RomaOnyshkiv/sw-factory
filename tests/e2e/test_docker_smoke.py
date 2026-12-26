"""T22 / SC-9: `fab --deploy docker` brings up fabric, goose and mongo; a task runs through them.

The real images and compose file, started the way `fab --deploy docker` starts them; only the
model is fake (the fake goose is mounted into the goose container). The task goes plan -> approve
-> build -> verify (the real python checks, run in the goose container through goose_runner) ->
local delivery into a directory under FAB_PROJECTS_DIR on this machine.

Slow (it builds the images and the checks install their tools from PyPI), so it runs only with
FAB_DOCKER_TESTS=1. It uses its own compose project, port and volumes, and removes them after.
"""

# ruff: noqa: S603, S607  (docker and git with fixed argument lists)
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from fab.client import FabClient
from fab.config import Settings
from fab.deploy import compose_command, deploy, find_compose

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("FAB_DOCKER_TESTS") != "1", reason="set FAB_DOCKER_TESTS=1 (slow)"
    ),
]

FIXTURES = Path(__file__).parents[1] / "fixtures"
SAMPLE = FIXTURES / "sample_projects" / "python" / "passing"
KEY = "docker-smoke-key-123456"
FAKE_TOKEN = "ghp_not_a_real_token_for_smoke"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Stack:
    url: str
    projects: Path
    goose_dir: Path
    project: str

    def client(self) -> FabClient:
        return FabClient(self.url, KEY)

    def set_turns(self, *turns: dict[str, Any]) -> None:
        # JSON: the goose image has no PyYAML, and JSON is valid YAML for the fake anyway
        (self.goose_dir / "scenario.yaml").write_text(json.dumps({"turns": list(turns)}))

    def calls(self) -> list[dict[str, Any]]:
        log = self.goose_dir / "state" / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()]

    def wait_for(self, task_id: str, status: str, timeout_s: float = 600) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        with self.client() as c:
            while True:
                detail = c.show(task_id)
                current = detail["task"]["status"]
                if current == status:
                    return detail
                assert current not in ("failed", "cancelled") or status == current, detail
                assert time.monotonic() < deadline, current
                time.sleep(1)


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    root = tmp_path.resolve()
    projects, goose_dir = root / "projects", root / "goose"
    projects.mkdir()
    (goose_dir / "state").mkdir(parents=True)
    shutil.copy(FIXTURES / "fake_goose.py", goose_dir / "fake_goose.py")
    wrapper = goose_dir / "goose"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'FAKE_GOOSE_SCENARIO="{goose_dir}/scenario.yaml" FAKE_GOOSE_STATE="{goose_dir}/state" '
        f'exec python3 "{goose_dir}/fake_goose.py" "$@"\n'
    )
    wrapper.chmod(0o755)
    override = root / "compose.smoke.yaml"
    override.write_text(
        "services:\n"
        "  goose:\n"
        "    environment:\n"
        f"      FAB_GOOSE_BIN: {wrapper}\n"
        "    volumes:\n"
        f"      - {goose_dir}:{goose_dir}\n"
    )
    project, port = f"fabsmoke{secrets.token_hex(3)}", _free_port()
    for name, value in {
        "FAB_COMPOSE_PROJECT": project,
        "FAB_API_KEYS": f"ci:{KEY}",
        "FAB_RUNNER_TOKEN": secrets.token_hex(16),
        "FAB_API_PORT": str(port),
        "GITHUB_TOKEN": FAKE_TOKEN,  # the fabric gets it; the goose container must not
        "FAB_PROJECTS_DIR": str(projects),
    }.items():
        monkeypatch.setenv(name, value)
    settings = Settings(
        api_keys={"ci": SecretStr(KEY)},
        runner_token=SecretStr(os.environ["FAB_RUNNER_TOKEN"]),
        api_port=port,
        projects_dir=projects,
        workspace_root=root / "unused",
    )
    compose = find_compose()
    files = [compose, override]
    try:
        assert deploy(settings, "docker", env_files=(), overrides=[override]) == 0
        yield Stack(f"http://127.0.0.1:{port}", projects, goose_dir, project)
    finally:
        logs = subprocess.run(
            compose_command(files, (), "logs", "--no-color", "--tail", "100", "fabric", "goose"),
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        print(logs.stdout[-20000:])
        subprocess.run(
            compose_command(files, (), "down", "--volumes", "--remove-orphans"),
            capture_output=True, check=False,
        )  # fmt: skip


def _sample_files() -> dict[str, str]:
    return {
        str(path.relative_to(SAMPLE)): path.read_text()
        for path in sorted(SAMPLE.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_a_task_runs_through_fabric_goose_and_mongo(stack: Stack) -> None:
    with stack.client() as c:
        assert c.healthy()
        stacks = {s["id"]: s for s in c.stacks()}
        assert stacks["python"]["available"], stacks  # answered by the goose container
    stack.set_turns(
        {
            "stdout": ["planning in the goose container"],
            "write": {
                "SPEC.md": "# Spec\n\nAn add() function.\n",
                "tasks/plan.md": "# Plan\n",
                "tasks/todo.md": "- [ ] T1: add()\n",
                ".fab/stage_done.json": {"stage": "plan", "summary": "planned", "stack": "python"},
            },
        },
        {"write": {**_sample_files(), ".fab/stage_done.json": {"stage": "build", "summary": "ok"}}},
    )
    dest = stack.projects / "app"
    with stack.client() as c:
        task_id = c.submit(
            source_type="prompt", value="Add an add() function", destination_type="local",
            destination=str(dest),
        )["task"]["id"]  # fmt: skip
    stack.wait_for(task_id, "awaiting_approval", timeout_s=120)
    with stack.client() as c:
        c.approve(task_id)
    detail = stack.wait_for(task_id, "completed")

    checks = detail["run"]["checks"]
    for ch in checks:
        print(f"check {ch['name']}: exit {ch['exit_code']} in {ch['duration_s']:.1f}s")
    assert checks and all(ch["exit_code"] in ch["ok_exit_codes"] for ch in checks), checks
    assert {"pytest unit", "ruff check", "mypy", "bandit"} <= {ch["name"] for ch in checks}
    branch = detail["task"]["branch"]
    delivered = subprocess.run(
        ["git", "-C", str(dest), "show", f"{branch}:src/sample/__init__.py"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert delivered.returncode == 0, delivered.stderr  # committed on the feature branch

    calls = stack.calls()
    assert [Path(call["cwd"]).is_relative_to("/workspaces") for call in calls] == [True, True]
    assert all("GITHUB_TOKEN" not in call["env"] for call in calls)
    assert all("FAB_RUNNER_TOKEN" not in call["env"] for call in calls)
    assert all("GOOSE_PROVIDER" not in call["env"] for call in calls)  # empty: dropped
