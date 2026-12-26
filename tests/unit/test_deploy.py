"""T22: `fab --deploy docker [--down]` builds the compose commands and checks settings first."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from fab.cli.main import EXIT_CONFIG, cli
from fab.config import Mode, Settings
from fab.deploy import (
    DeployError,
    compose_command,
    compose_env,
    container_settings,
    deploy,
    find_compose,
)

KEYS = {"ci": SecretStr("a-real-key-123")}
TOKEN = SecretStr("runner-token-0123456789")


class Recorder:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, cmd: list[str], *, env: dict[str, str], check: bool) -> Any:
        self.calls.append((cmd, env))
        return subprocess.CompletedProcess(cmd, self.code)


@pytest.fixture
def ready(tmp_path: Path) -> Settings:
    return Settings(
        api_keys=KEYS,
        runner_token=TOKEN,
        workspace_root=tmp_path / "ws",
        projects_dir=tmp_path / "projects",
    )


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fab.deploy.shutil.which", lambda name: f"/usr/bin/{name}")


def test_the_checkout_has_a_compose_file() -> None:
    compose = find_compose()
    assert compose.name == "compose.yaml" and compose.parent.name == "docker"


def test_compose_outside_a_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fab.deploy.__file__", str(tmp_path / "site" / "fab" / "deploy.py"))
    with pytest.raises(DeployError, match="needs a checkout of the sw-factory repository"):
        find_compose(tmp_path)


def test_up_builds_waits_and_passes_the_env_files(ready: Settings, tmp_path: Path) -> None:
    env_file, missing = tmp_path / ".env", tmp_path / "nope.env"
    env_file.write_text("FAB_API_KEYS=ci:a-real-key-123\n")
    run, out = Recorder(), []
    code = deploy(
        ready, "docker", env_files=[missing, env_file], run=run, echo=out.append,
        compose=tmp_path / "compose.yaml",
    )  # fmt: skip
    assert code == 0
    [(cmd, env)] = run.calls
    assert cmd[:4] == ["/usr/bin/docker", "compose", "-f", str(tmp_path / "compose.yaml")]
    assert cmd[4:6] == ["--env-file", str(env_file)]  # files that do not exist are skipped
    assert cmd[6:] == ["up", "-d", "--build", "--wait", "--wait-timeout", "600"]
    assert env["FAB_PROJECTS_DIR"] == str(tmp_path / "projects")
    assert (tmp_path / "projects").is_dir()  # created as you, not by Docker as root
    assert env["FAB_UID"].isdigit() and env["FAB_GID"].isdigit()
    assert "ready at http://127.0.0.1:8420" in out[-1]


def test_down_keeps_the_volumes(ready: Settings, tmp_path: Path) -> None:
    run = Recorder()
    deploy(ready, "docker", down=True, env_files=(), run=run, echo=lambda _: None,
           compose=tmp_path / "c.yaml")  # fmt: skip
    [(cmd, env)] = run.calls
    assert cmd[-1] == "down" and "--volumes" not in cmd and "-v" not in cmd
    assert env["FAB_RUNNER_TOKEN"]  # compose needs a value to read the file, even to stop


def test_a_failed_up_points_at_the_logs(ready: Settings, tmp_path: Path) -> None:
    out: list[str] = []
    code = deploy(ready, "docker", env_files=(), run=Recorder(1), echo=out.append,
                  compose=tmp_path / "c.yaml")  # fmt: skip
    assert code == 1 and "logs fabric goose" in out[-1]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"api_keys": None}, "placeholder 'change-me'"),
        ({"runner_token": None}, "FAB_RUNNER_TOKEN"),
    ],
)
def test_settings_are_checked_as_the_containers_see_them(
    ready: Settings, changes: dict[str, Any], message: str, tmp_path: Path
) -> None:
    values = {name: getattr(ready, name) for name in type(ready).model_fields}
    values.update({k: v for k, v in changes.items() if v is not None})
    for key, value in changes.items():
        if value is None:
            values.pop(key)
    settings = Settings.model_validate(values)
    run = Recorder()
    with pytest.raises(DeployError, match=message):
        deploy(settings, "docker", env_files=(), run=run, compose=tmp_path / "c.yaml")
    assert run.calls == []  # nothing started
    assert container_settings(ready, Mode.DOCKER).mode is Mode.DOCKER


def test_projects_dir_defaults_under_home(tmp_path: Path) -> None:
    env = compose_env(Settings(workspace_root=tmp_path), {"HOME": "/h", "FAB_UID": "7"})
    assert env["FAB_PROJECTS_DIR"] == str(Path.home() / ".fab" / "projects")
    assert env["FAB_UID"] == "7"  # an explicit value wins


def test_targets(ready: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(DeployError, match="not available yet"):
        deploy(ready, "k8s", run=Recorder())
    monkeypatch.setattr("fab.deploy.shutil.which", lambda name: None)
    with pytest.raises(DeployError, match="docker is not installed"):
        deploy(ready, "docker", run=Recorder())


def test_compose_command_takes_override_files(tmp_path: Path) -> None:
    cmd = compose_command([tmp_path / "a.yaml", tmp_path / "b.yaml"], (), "ps")
    assert cmd == ["docker", "compose", "-f", str(tmp_path / "a.yaml"),
                   "-f", str(tmp_path / "b.yaml"), "ps"]  # fmt: skip


def test_cli_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[str, bool]] = []

    def fake(settings: Settings, target: str, *, down: bool, echo: Any) -> int:
        seen.append((target, down))
        return 0

    monkeypatch.setattr("fab.deploy.deploy", fake)
    (tmp_path / "empty.env").write_text("")
    monkeypatch.setenv("FAB_ENV_FILE", str(tmp_path / "empty.env"))
    runner = CliRunner()
    assert runner.invoke(cli, ["--deploy", "docker"]).exit_code == 0
    assert runner.invoke(cli, ["--deploy", "docker", "--down"]).exit_code == 0
    assert seen == [("docker", False), ("docker", True)]
    assert runner.invoke(cli, ["--list", "--down"]).exit_code == 2  # --down goes with --deploy

    def broken(*_: Any, **__: Any) -> int:
        raise DeployError("settings are not ready")

    monkeypatch.setattr("fab.deploy.deploy", broken)
    result = runner.invoke(cli, ["--deploy", "docker"])
    assert result.exit_code == EXIT_CONFIG and "settings are not ready" in result.output
