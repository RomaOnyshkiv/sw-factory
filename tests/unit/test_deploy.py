"""T22–T24: `fab --deploy docker|k8s [--down]`: the commands it runs and the settings it checks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from pydantic import SecretStr

from fab.cli.main import EXIT_CONFIG, cli
from fab.config import Mode, Settings
from fab.deploy import (
    FABRIC_VARS,
    GOOSE_VARS,
    DeployError,
    K8s,
    compose_command,
    compose_env,
    config_hash,
    container_settings,
    deploy,
    env_values,
    find_checkout,
    find_compose,
    overlay,
    registry_images,
    secrets_manifest,
    split_image,
)

KEYS = {"ci": SecretStr("a-real-key-123")}
TOKEN = SecretStr("runner-token-0123456789")


class Recorder:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, cmd: list[str], *, check: bool, **kw: Any) -> Any:
        self.calls.append((cmd, kw.get("env") or {}))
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
    with pytest.raises(DeployError, match="unknown deploy target"):
        deploy(ready, "nomad", run=Recorder())
    monkeypatch.setattr("fab.deploy.shutil.which", lambda name: None)
    with pytest.raises(DeployError, match="docker is not installed"):
        deploy(ready, "docker", run=Recorder())
    with pytest.raises(DeployError, match="is not installed"):
        deploy(ready, "k8s", run=Recorder())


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


# --- k8s ---------------------------------------------------------------------------------------


def test_compose_and_k8s_give_each_container_the_same_variables() -> None:
    compose = yaml.safe_load(find_compose().read_text())
    for service, names in (("fabric", FABRIC_VARS), ("goose", GOOSE_VARS)):
        environment = compose["services"][service]["environment"]
        from_env = {k for k, v in environment.items() if str(v).startswith("${" + k)}
        from_env -= {"FAB_PROJECTS_DIR"}  # fab --deploy sets it
        assert from_env == set(names), service
    assert not {"GITHUB_TOKEN", "JIRA_API_TOKEN", "JIRA_EMAIL"} & set(GOOSE_VARS)


def test_secrets_split_by_container_and_stay_off_the_command_line(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GITHUB_TOKEN=ghp_file\nFAB_RUNNER_TOKEN=from-file-0123456789\nANTHROPIC_API_KEY=sk-a\n"
        "GOOSE_MODEL=\nJIRA_API_TOKEN=jira  # inline comment\n"
    )
    values = env_values(
        [env_file, tmp_path / "missing.env"], {"FAB_RUNNER_TOKEN": "from-env-01234567"}
    )
    assert values["FAB_RUNNER_TOKEN"] == "from-env-01234567"  # the process environment wins
    assert "GOOSE_MODEL" not in values  # empty means unset
    assert values["JIRA_API_TOKEN"] == "jira"
    manifest = secrets_manifest(values, {"FAB_GOOSE_BIN": "/x/goose"})
    namespace, fabric, goose = manifest["items"]
    assert namespace["kind"] == "Namespace"
    assert set(fabric["data"]) == {"GITHUB_TOKEN", "FAB_RUNNER_TOKEN", "JIRA_API_TOKEN"}
    assert set(goose["data"]) == {"FAB_RUNNER_TOKEN", "ANTHROPIC_API_KEY", "FAB_GOOSE_BIN"}
    assert config_hash(fabric) != config_hash(goose)
    assert config_hash(fabric) == config_hash(secrets_manifest(values, {})["items"][1])


def test_overlay_adds_projects_user_and_stamps(tmp_path: Path) -> None:
    base = find_checkout() / "deploy" / "k8s" / "base"
    k = overlay(
        base, tmp_path, projects=Path("/Users/me/p"), uid=501, gid=20,
        image_ids={"fabric": "sha256:f", "goose": "sha256:g"},
        config_hashes={"fabric": "cf", "goose": "cg"}, mongo_image="mongo:4.4.18",
    )  # fmt: skip
    assert (tmp_path / k["resources"][0]).resolve() == base.resolve()
    assert k["images"] == [{"name": "mongo", "newName": "mongo", "newTag": "4.4.18"}]
    fabric, goose = (json.loads(p["patch"]) for p in k["patches"])
    spec = fabric["spec"]["template"]["spec"]
    assert spec["securityContext"] == {"runAsUser": 501, "runAsGroup": 20}
    assert spec["volumes"][0]["hostPath"] == {"path": "/Users/me/p", "type": "Directory"}
    assert spec["containers"][0]["env"] == [{"name": "FAB_PROJECTS_DIR", "value": "/Users/me/p"}]
    assert "env" not in goose["spec"]["template"]["spec"]["containers"][0]
    assert goose["spec"]["template"]["metadata"]["annotations"] == {
        "fab.dev/image-id": "sha256:g", "fab.dev/config-hash": "cg",
    }  # fmt: skip


class ClusterFake:
    """docker, k3d and kubectl as the deploy sees them."""

    def __init__(self, clusters: list[dict[str, Any]]) -> None:
        self.clusters = clusters
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, cmd: list[str], *, check: bool, **kw: Any) -> Any:
        self.calls.append((cmd, kw))
        tool, args = Path(cmd[0]).name, cmd[1:]
        out = ""
        if tool == "k3d" and args[:2] == ["cluster", "list"]:
            out = json.dumps(self.clusters)
        elif tool == "docker" and args[:2] == ["image", "inspect"]:
            out = f"sha256:{args[-1]}\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    def commands(self) -> list[str]:
        return [" ".join([Path(c[0]).name, *c[1:4]]) for c, _ in self.calls]


def make_k8s(ready: Settings, tmp_path: Path, fake: ClusterFake) -> K8s:
    return K8s(
        ready, [], fake, lambda _: None, checkout=find_checkout(),
        environ={"FAB_RUNNER_TOKEN": "env-token-0123456789", "GITHUB_TOKEN": "ghp_x"},
        state_dir=tmp_path / "state", probe=lambda url: True,
    )  # fmt: skip


def test_k8s_first_deploy_creates_the_cluster(ready: Settings, tmp_path: Path) -> None:
    fake = ClusterFake([])
    assert make_k8s(ready, tmp_path, fake).go(down=False) == 0
    assert fake.commands() == [
        "k3d cluster list -o",
        "docker compose -f " + str(find_compose()),
        "k3d cluster create --config",
        "k3d image import -c",
        "docker image inspect --format",
        "docker image inspect --format",
        "kubectl --context k3d-fab apply",
        "kubectl --context k3d-fab apply",
        "kubectl --context k3d-fab -n",
        "kubectl --context k3d-fab -n",
        "kubectl --context k3d-fab -n",
    ]
    create = next(kw for c, kw in fake.calls if c[1:3] == ["cluster", "create"])
    assert create["env"]["FAB_K3D_CLUSTER"] == "fab" and create["env"]["FAB_API_PORT"] == "8420"
    secrets_call = next(kw for c, kw in fake.calls if c[-3:] == ["apply", "-f", "-"])
    assert "ghp_x" not in " ".join(c for cmd, _ in fake.calls for c in cmd)  # stdin only
    assert json.loads(secrets_call["input"])["kind"] == "List"
    for cmd, _ in fake.calls:
        if Path(cmd[0]).name == "kubectl":
            assert cmd[1:3] == ["--context", "k3d-fab"]  # never your current context
    written = (tmp_path / "state" / "kustomization.yaml").read_text()
    assert "sha256:fab-fabric:local" in written and str(tmp_path / "projects") in written


def test_k8s_running_cluster_is_reused_and_stopped_one_started(
    ready: Settings, tmp_path: Path
) -> None:
    running = ClusterFake([{"name": "fab", "serversRunning": 1}])
    make_k8s(ready, tmp_path, running).go(down=False)
    assert not any("create" in c or "start" in c for c in running.commands())
    stopped = ClusterFake([{"name": "fab", "serversRunning": 0}])
    make_k8s(ready, tmp_path, stopped).go(down=False)
    assert "k3d cluster start fab" in stopped.commands()


def test_k8s_down_stops_and_never_deletes(ready: Settings, tmp_path: Path) -> None:
    fake = ClusterFake([{"name": "fab", "serversRunning": 1}])
    assert make_k8s(ready, tmp_path, fake).go(down=True) == 0
    assert fake.commands()[-1] == "k3d cluster stop fab"
    assert not any("delete" in c for c in fake.commands())
    absent = ClusterFake([])
    assert make_k8s(ready, tmp_path, absent).go(down=True) == 0
    assert absent.commands() == ["k3d cluster list -o"]


def test_k8s_failures_name_the_command(ready: Settings, tmp_path: Path) -> None:
    class Failing(ClusterFake):
        def __call__(self, cmd: list[str], *, check: bool, **kw: Any) -> Any:
            done = super().__call__(cmd, check=check, **kw)
            if cmd[1:3] == ["image", "import"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="x\nno space left")
            return done

    with pytest.raises(DeployError, match="`k3d image import` failed: no space left"):
        make_k8s(ready, tmp_path, Failing([])).go(down=False)


def test_k8s_waits_until_the_published_port_answers(ready: Settings, tmp_path: Path) -> None:
    answers = iter([False, False, True])
    seen: list[str] = []

    def probe(url: str) -> bool:
        seen.append(url)
        return next(answers)

    k8s = K8s(
        ready, [], ClusterFake([{"name": "fab", "serversRunning": 1}]), lambda _: None,
        checkout=find_checkout(), environ={}, state_dir=tmp_path / "s", probe=probe,
        sleep=lambda _: None,
    )  # fmt: skip
    assert k8s.go(down=False) == 0
    assert seen == ["http://127.0.0.1:8420/readyz"] * 3


def test_k8s_gives_up_when_the_port_never_answers(
    ready: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fab.deploy.PUBLISH_TIMEOUT_S", -1)
    k8s = K8s(
        ready, [], ClusterFake([{"name": "fab", "serversRunning": 1}]), lambda _: None,
        checkout=find_checkout(), environ={}, state_dir=tmp_path / "s", probe=lambda url: False,
        sleep=lambda _: None,
    )  # fmt: skip
    with pytest.raises(DeployError, match="does not answer"):
        k8s.go(down=False)


# --- published images (T24) --------------------------------------------------------------------

GHCR = {
    "FAB_FABRIC_IMAGE": "ghcr.io/romaonyshkiv/fab-fabric:v0.2.0",
    "FAB_GOOSE_IMAGE": "ghcr.io/romaonyshkiv/fab-goose:v0.2.0",
}


@pytest.mark.parametrize(
    ("ref", "parts"),
    [
        ("mongo:4.4.18", {"newName": "mongo", "newTag": "4.4.18"}),
        ("ghcr.io/o/fab-goose:v1", {"newName": "ghcr.io/o/fab-goose", "newTag": "v1"}),
        ("registry:5000/fab-goose", {"newName": "registry:5000/fab-goose"}),
        ("ghcr.io/o/x@sha256:ab", {"newName": "ghcr.io/o/x", "digest": "sha256:ab"}),
    ],
)
def test_split_image(ref: str, parts: dict[str, str]) -> None:
    assert split_image(ref) == parts


def test_published_images_both_or_neither() -> None:
    assert registry_images({}) is None
    assert registry_images(GHCR) == {
        "fabric": GHCR["FAB_FABRIC_IMAGE"], "goose": GHCR["FAB_GOOSE_IMAGE"],
    }  # fmt: skip
    with pytest.raises(DeployError, match="both FAB_FABRIC_IMAGE and FAB_GOOSE_IMAGE"):
        registry_images({"FAB_GOOSE_IMAGE": GHCR["FAB_GOOSE_IMAGE"]})


def test_docker_pulls_published_images_instead_of_building(
    ready: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in GHCR.items():
        monkeypatch.setenv(key, value)
    run = Recorder()
    deploy(ready, "docker", env_files=(), run=run, echo=lambda _: None,
           compose=tmp_path / "c.yaml")  # fmt: skip
    [(cmd, _)] = run.calls
    assert "--build" not in cmd and cmd[cmd.index("up") :][:5] == [
        "up", "-d", "--no-build", "--pull", "missing",
    ]  # fmt: skip


def test_k8s_pulls_and_imports_published_images(ready: Settings, tmp_path: Path) -> None:
    fake = ClusterFake([{"name": "fab", "serversRunning": 1}])
    k8s = K8s(
        ready, [], fake, lambda _: None, checkout=find_checkout(), environ=dict(GHCR),
        state_dir=tmp_path / "s", probe=lambda url: True,
    )  # fmt: skip
    assert k8s.go(down=False) == 0
    commands = [cmd for cmd, _ in fake.calls]
    assert [c[1:] for c in commands if c[1] == "pull"] == [
        ["pull", GHCR["FAB_FABRIC_IMAGE"]], ["pull", GHCR["FAB_GOOSE_IMAGE"]],
    ]  # fmt: skip
    assert not any(c[1] == "compose" for c in commands)  # nothing built
    imported = next(c for c in commands if c[1:3] == ["image", "import"])
    assert imported[-2:] == list(GHCR.values())
    written = json.loads((tmp_path / "s" / "kustomization.yaml").read_text().split("\n", 1)[1])
    assert {
        "name": "fab-goose",
        "newName": "ghcr.io/romaonyshkiv/fab-goose",
        "newTag": "v0.2.0",
    } in (written["images"])


@pytest.mark.parametrize(
    ("enabled", "port", "expected"),
    [
        (True, "/dev/ttyUSB0", ["compose.hil.yaml"]),
        (True, "rfc2217://host.docker.internal:4000", []),  # a network port needs no device
        (False, None, []),
    ],
)
def test_hil_device_passthrough_only_for_a_local_device(
    ready: Settings, tmp_path: Path, enabled: bool, port: str | None, expected: list[str]
) -> None:
    settings = ready.model_copy(update={"hil_enabled": enabled, "hil_port": port})
    run = Recorder()
    deploy(settings, "docker", env_files=[], run=run, echo=lambda _: None,
           compose=tmp_path / "compose.yaml")  # fmt: skip
    [(cmd, _)] = run.calls
    files = [Path(cmd[i + 1]).name for i, arg in enumerate(cmd) if arg == "-f"]
    assert files == ["compose.yaml", *expected]


def test_the_hil_compose_file_passes_the_device_through() -> None:
    import yaml

    hil = yaml.safe_load((find_checkout() / "deploy/docker/compose.hil.yaml").read_text())
    goose = hil["services"]["goose"]
    assert goose["devices"][0].endswith(":${FAB_HIL_PORT}")
    assert goose["group_add"] == ["${FAB_HIL_GID:-20}"]
