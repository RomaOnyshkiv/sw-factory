"""Shared by the docker and k8s smoke tests: the fake goose for a container, and one whole task
(plan -> approve -> build -> verify with the real python checks -> local delivery)."""

# ruff: noqa: S603, S607  (git with fixed argument lists)
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fab.client import FabClient

FIXTURES = Path(__file__).parents[1] / "fixtures"
SAMPLE = FIXTURES / "sample_projects" / "python" / "passing"
KEY = "container-smoke-key-123456"
FAKE_GITHUB_TOKEN = "ghp_not_a_real_token_for_smoke"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def install_fake_goose(goose_dir: Path) -> Path:
    """A `goose` wrapper for the goose image's own python3 (paths are the same in the container)."""
    (goose_dir / "state").mkdir(parents=True)
    shutil.copy(FIXTURES / "fake_goose.py", goose_dir / "fake_goose.py")
    wrapper = goose_dir / "goose"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'FAKE_GOOSE_SCENARIO="{goose_dir}/scenario.yaml" FAKE_GOOSE_STATE="{goose_dir}/state" '
        f'exec python3 "{goose_dir}/fake_goose.py" "$@"\n'
    )
    wrapper.chmod(0o755)
    return wrapper


@dataclass
class Stack:
    url: str
    projects: Path
    goose_dir: Path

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
                assert current not in ("failed", "cancelled"), detail
                assert time.monotonic() < deadline, current
                time.sleep(1)


def _sample_files() -> dict[str, str]:
    return {
        str(path.relative_to(SAMPLE)): path.read_text()
        for path in sorted(SAMPLE.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def run_sample_task(stack: Stack) -> str:
    """One whole task through the stack; returns its id once it is completed and verified."""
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
        task_id: str = c.submit(
            source_type="prompt", value="Add an add() function", destination_type="local",
            destination=str(dest),
        )["task"]["id"]  # fmt: skip
    stack.wait_for(task_id, "awaiting_approval", timeout_s=180)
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
    for call in calls:
        assert "GITHUB_TOKEN" not in call["env"]
        assert "FAB_RUNNER_TOKEN" not in call["env"]
        assert "GOOSE_PROVIDER" not in call["env"]  # empty: dropped
    return task_id
