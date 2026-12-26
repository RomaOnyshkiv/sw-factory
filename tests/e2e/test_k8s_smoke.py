"""T23 / SC-10: `fab --deploy k8s` creates a k3d cluster with a fabric pod and a goose pod (plus
mongo), a task runs through it, and the data survives `--down` and a second deploy.

Same task as the docker smoke test (containers.py). The fake goose lives inside the projects
directory, which is the one host directory the pods can see. Runs only with FAB_K8S_TESTS=1;
it creates its own k3d cluster and deletes it after.
"""

# ruff: noqa: S603, S607  (k3d and kubectl with fixed argument lists)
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
from fab.deploy import NAMESPACE, deploy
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
        os.environ.get("FAB_K8S_TESTS") != "1", reason="set FAB_K8S_TESTS=1 (slow, makes a cluster)"
    ),
]


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Stack, Settings]]:
    for tool in ("docker", "k3d", "kubectl"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not installed")
    root = tmp_path.resolve()
    projects = root / "projects"
    goose_dir = projects / ".fake-goose"
    wrapper = install_fake_goose(goose_dir)
    name, port = f"fabsmoke{secrets.token_hex(3)}", free_port()
    for key, value in {
        "FAB_K3D_CLUSTER": name,
        "FAB_API_KEYS": f"ci:{KEY}",
        "FAB_RUNNER_TOKEN": secrets.token_hex(16),
        "GITHUB_TOKEN": FAKE_GITHUB_TOKEN,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("fab.deploy.Path.home", lambda: root / "home")  # the overlay goes here
    settings = Settings(
        api_keys={"ci": SecretStr(KEY)},
        runner_token=SecretStr(os.environ["FAB_RUNNER_TOKEN"]),
        api_port=port,
        projects_dir=projects,
        workspace_root=root / "unused",
    )
    goose_env = {"FAB_GOOSE_BIN": str(wrapper)}
    try:
        assert deploy(settings, "k8s", env_files=(), goose_env=goose_env) == 0
        yield Stack(f"http://127.0.0.1:{port}", projects, goose_dir), settings
    finally:
        logs = subprocess.run(
            ["kubectl", "--context", f"k3d-{name}", "-n", NAMESPACE, "logs", "deploy/fabric",
             "--tail", "100"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        print(logs.stdout[-20000:])
        subprocess.run(["k3d", "cluster", "delete", name], capture_output=True, check=False)


def test_a_task_runs_through_the_cluster_and_survives_down(
    cluster: tuple[Stack, Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, settings = cluster
    task_id = run_sample_task(stack)
    name = os.environ["FAB_K3D_CLUSTER"]
    secret = subprocess.run(
        ["kubectl", "--context", f"k3d-{name}", "-n", NAMESPACE, "get", "secret", "fab-goose",
         "-o", "jsonpath={.data}"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert "GITHUB_TOKEN" not in secret.stdout and "FAB_RUNNER_TOKEN" in secret.stdout

    assert deploy(settings, "k8s", down=True, env_files=()) == 0
    with stack.client() as c:
        assert not c.healthy()
    goose_env = {"FAB_GOOSE_BIN": str(stack.goose_dir / "goose")}
    assert deploy(settings, "k8s", env_files=(), goose_env=goose_env) == 0
    with stack.client() as c:
        assert c.show(task_id)["task"]["status"] == "completed"  # mongo's volume was kept
