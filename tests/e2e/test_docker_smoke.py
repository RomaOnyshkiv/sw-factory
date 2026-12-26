"""T22 / SC-9: `fab --deploy docker` brings up fabric, goose and mongo; a task runs through them.

The real images and compose file, started the way `fab --deploy docker` starts them; only the
model is fake (the fake goose is mounted into the goose container). See containers.py for the task.

Slow (it builds the images and the checks install their tools from PyPI), so it runs only with
FAB_DOCKER_TESTS=1. It uses its own compose project, port and volumes, and removes them after.
"""

# ruff: noqa: S603  (docker with fixed argument lists)
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from fab.config import Settings
from fab.deploy import compose_command, deploy, find_compose
from tests.e2e.containers import (
    FAKE_GITHUB_TOKEN,
    KEY,
    Stack,
    free_port,
    install_fake_goose,
    run_sample_task,
)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("FAB_DOCKER_TESTS") != "1", reason="set FAB_DOCKER_TESTS=1 (slow)"
    ),
]


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    root = tmp_path.resolve()
    projects, goose_dir = root / "projects", root / "goose"
    projects.mkdir()
    wrapper = install_fake_goose(goose_dir)
    override = root / "compose.smoke.yaml"
    override.write_text(
        "services:\n"
        "  goose:\n"
        "    environment:\n"
        f"      FAB_GOOSE_BIN: {wrapper}\n"
        "    volumes:\n"
        f"      - {goose_dir}:{goose_dir}\n"
    )
    port = free_port()
    for name, value in {
        "FAB_COMPOSE_PROJECT": f"fabsmoke{secrets.token_hex(3)}",
        "FAB_API_KEYS": f"ci:{KEY}",
        "FAB_RUNNER_TOKEN": secrets.token_hex(16),
        "FAB_API_PORT": str(port),
        "FAB_PROJECTS_DIR": str(projects),
        "GITHUB_TOKEN": FAKE_GITHUB_TOKEN,  # the fabric gets it; the goose container must not
    }.items():
        monkeypatch.setenv(name, value)
    settings = Settings(
        api_keys={"ci": SecretStr(KEY)},
        runner_token=SecretStr(os.environ["FAB_RUNNER_TOKEN"]),
        api_port=port,
        projects_dir=projects,
        workspace_root=root / "unused",
    )
    files = [find_compose(), override]
    try:
        assert deploy(settings, "docker", env_files=(), overrides=[override]) == 0
        yield Stack(f"http://127.0.0.1:{port}", projects, goose_dir)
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


def test_a_task_runs_through_fabric_goose_and_mongo(stack: Stack) -> None:
    run_sample_task(stack)
