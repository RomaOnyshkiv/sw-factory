"""``fab --deploy docker|k8s [--down]`` (SPEC US-8, T22/T23).

Both targets run from a checkout of this repository (they build the images from it), check the
settings as the containers will see them before anything starts, and keep data on ``--down``.

docker: ``docker compose`` with ``deploy/docker/compose.yaml``: build, start fabric, goose and
mongo, wait until every health check passes (the fabric's is ``/readyz``, which also asks the
goose runner). Compose gets the same ``.env`` files fab reads, for interpolation only: each
container's variables are listed in compose.yaml.

k8s: a one-node k3d cluster (``deploy/k3d/cluster.yaml``) running the kustomize base in
``deploy/k8s/base`` through an overlay written to ``~/.fab/k8s/<cluster>/`` (your projects
directory, user id, image versions). The images are built with compose and imported into the
cluster; the Secrets are made from your ``.env`` with the same variable lists as compose and sent
to kubectl on stdin, never on a command line. kubectl always gets ``--context k3d-<cluster>``, so
no other cluster is touched. ``--down`` stops the cluster (``k3d cluster stop``): its volumes stay.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess  # nosec B404  (docker, k3d and kubectl with argument lists)
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from fab.config import Mode, Settings, default_env_files

COMPOSE = Path("deploy/docker/compose.yaml")
COMPOSE_HIL = Path("deploy/docker/compose.hil.yaml")
K3D_CONFIG = Path("deploy/k3d/cluster.yaml")
K8S_BASE = Path("deploy/k8s/base")
PROJECT = "fab"
CLUSTER = "fab"
NAMESPACE = "fab"
WAIT_TIMEOUT_S = 600
PUBLISH_TIMEOUT_S = 120
IMAGES = {"fabric": "fab-fabric:local", "goose": "fab-goose:local"}

# What each container gets from your .env (compose.yaml lists the same names; a test keeps them
# in step). The goose container never gets GitHub or Jira credentials.
FABRIC_VARS = (
    "FAB_RUNNER_TOKEN", "FAB_API_KEYS", "FAB_MAX_FIX_ATTEMPTS", "FAB_MAX_CONCURRENT_RUNS",
    "FAB_STAGE_TIMEOUT_MIN", "FAB_GOOSE_PROVIDER", "FAB_GOOSE_MODEL", "FAB_WEBHOOK_URL",
    "FAB_ENABLED_STACKS", "FAB_ESP32_TARGET", "FAB_HIL_ENABLED", "FAB_HIL_PORT", "GITHUB_TOKEN",
    "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_STATUS_IN_PROGRESS",
    "JIRA_STATUS_IN_REVIEW",
)  # fmt: skip
GOOSE_VARS = (
    "FAB_RUNNER_TOKEN", "GOOSE_PROVIDER", "GOOSE_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OLLAMA_HOST",
)  # fmt: skip
STOPPING = "unused-when-stopping"
"""compose interpolates the whole file even to build or stop; these placeholders are not used."""

Runner = Callable[..., subprocess.CompletedProcess[Any]]


class DeployError(Exception):
    pass


def find_checkout(start: Path | None = None) -> Path:
    """The root of the checkout fab runs from (or the one around ``start``)."""
    here = Path(__file__).resolve()
    cwd = (start or Path.cwd()).resolve()
    for base in (*here.parents, cwd, *cwd.parents):
        if (base / COMPOSE).is_file():
            return base
    raise DeployError(
        "fab --deploy needs a checkout of the sw-factory repository "
        f"(it builds the images from {COMPOSE})"
    )


def find_compose(start: Path | None = None) -> Path:
    return find_checkout(start) / COMPOSE


def container_settings(settings: Settings, mode: Mode) -> Settings:
    """The settings as the fabric container will load them; ``DeployError`` names the problem."""
    values = {
        name: getattr(settings, name) for name in type(settings).model_fields if name != "mode"
    }
    try:
        return Settings.model_validate({**values, "mode": mode})
    except ValidationError as exc:
        problems = "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
        raise DeployError(f"settings are not ready for {mode.value} mode: {problems}") from None


def projects_dir(settings: Settings) -> Path:
    return settings.projects_dir or Path.home() / ".fab" / "projects"


def compose_env(settings: Settings, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment ``docker compose`` runs with: the caller's, plus the host user's ids (so
    files the containers write in FAB_PROJECTS_DIR belong to you) and the projects directory."""
    env = dict(os.environ if environ is None else environ)
    env["FAB_PROJECTS_DIR"] = str(projects_dir(settings))
    env.setdefault("FAB_UID", str(os.getuid()))
    env.setdefault("FAB_GID", str(os.getgid()))
    env.setdefault("FAB_COMPOSE_PROJECT", PROJECT)
    # no provenance attestation: it carries a timestamp, so every build would get a new image id
    # and every deploy would replace containers whose code did not change
    env.setdefault("BUILDX_NO_DEFAULT_ATTESTATIONS", "1")
    return env


def hil_compose(settings: Settings, compose: Path) -> list[Path]:
    """``compose.hil.yaml`` (device passthrough) when HIL is on with a local device path."""
    port = settings.hil_port or ""
    if settings.hil_enabled and port.startswith("/dev/"):
        return [compose.parent / COMPOSE_HIL.name]
    return []


def compose_command(
    compose: Path | Sequence[Path], env_files: Sequence[Path], *args: str, docker: str = "docker"
) -> list[str]:
    cmd = [docker, "compose"]
    for file in [compose] if isinstance(compose, Path) else compose:
        cmd += ["-f", str(file)]
    for env_file in env_files:
        if env_file.is_file():
            cmd += ["--env-file", str(env_file)]
    return [*cmd, *args]


def env_values(env_files: Iterable[Path], environ: Mapping[str, str]) -> dict[str, str]:
    """The variables as compose interpolation sees them: env files in order, then the process
    environment on top. Empty values count as unset."""
    merged: dict[str, str] = {}
    for env_file in env_files:
        if env_file.is_file():
            merged.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
    merged.update(environ)
    return {k: v for k, v in merged.items() if v.strip()}


def split_image(ref: str) -> dict[str, str]:
    """``ghcr.io/o/fab-goose:v1`` -> kustomize's ``newName``/``newTag`` (or ``digest``)."""
    if "@" in ref:
        name, _, digest = ref.partition("@")
        return {"newName": name, "digest": digest}
    name, sep, tag = ref.rpartition(":")
    if sep and "/" not in tag:
        return {"newName": name, "newTag": tag}
    return {"newName": ref}


def registry_images(values: Mapping[str, str]) -> dict[str, str] | None:
    """``FAB_FABRIC_IMAGE`` + ``FAB_GOOSE_IMAGE`` (e.g. the GHCR images CI publishes): pull them
    instead of building. Both or neither."""
    chosen = {name: values.get(f"FAB_{name.upper()}_IMAGE", "") for name in IMAGES}
    if not any(chosen.values()):
        return None
    if not all(chosen.values()):
        raise DeployError("set both FAB_FABRIC_IMAGE and FAB_GOOSE_IMAGE, or neither (build here)")
    return chosen


def _ready(url: str) -> bool:
    try:
        return httpx.get(url, timeout=5).is_success
    except httpx.HTTPError:
        return False


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise DeployError(f"{name} is not installed or not on PATH")
    return path


def deploy(
    settings: Settings,
    target: str,
    *,
    down: bool = False,
    env_files: Sequence[Path] | None = None,
    run: Runner = subprocess.run,
    echo: Callable[[str], None] = print,
    compose: Path | None = None,
    overrides: Sequence[Path] = (),
    goose_env: Mapping[str, str] | None = None,
) -> int:
    """The exit code of the last command. ``overrides``: extra compose files; ``goose_env``:
    extra goose container variables in k8s (both for tests)."""
    files = [Path(f) for f in (default_env_files() if env_files is None else env_files)]
    if target == "docker":
        return _docker(settings, down, files, run, echo, compose or find_compose(), overrides)
    if target == "k8s":
        k8s = K8s(settings, files, run, echo, checkout=find_checkout(), goose_env=goose_env)
        return k8s.go(down=down)
    raise DeployError(f"unknown deploy target {target!r}: use docker or k8s")


def _docker(
    settings: Settings,
    down: bool,
    files: Sequence[Path],
    run: Runner,
    echo: Callable[[str], None],
    compose: Path,
    overrides: Sequence[Path],
) -> int:
    docker = _tool("docker")
    stack = [compose, *hil_compose(settings, compose), *overrides]
    env = compose_env(settings)
    if down:
        for name in ("FAB_RUNNER_TOKEN", "FAB_API_KEYS"):
            env.setdefault(name, STOPPING)
        echo("fab: stopping the docker stack (volumes are kept)...")
        done = run(compose_command(stack, files, "down", docker=docker), env=env, check=False)
        return int(done.returncode)

    container_settings(settings, Mode.DOCKER)
    Path(env["FAB_PROJECTS_DIR"]).mkdir(parents=True, exist_ok=True)
    pulled = registry_images(env_values(files, env))
    how = ["--no-build", "--pull", "missing"] if pulled else ["--build"]
    verb = "pulling" if pulled else "building"
    echo(f"fab: {verb} and starting fabric, goose and mongo ({compose})...")
    up = compose_command(
        stack,
        files,
        "up", "-d", *how, "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S),
        docker=docker,
    )  # fmt: skip
    done = run(up, env=env, check=False)
    if done.returncode != 0:
        echo(
            "fab: the stack did not become healthy; see "
            f"`docker compose -f {compose} logs fabric goose`"
        )
        return int(done.returncode)
    echo(
        f"fab: ready at http://127.0.0.1:{settings.api_port} (local destinations go under "
        f"{env['FAB_PROJECTS_DIR']}). Set FAB_MODE=docker in .env so the CLI asks the server."
    )
    return 0


# --- k8s (k3d) ----------------------------------------------------------------------------------


def secret(name: str, values: Mapping[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in sorted(values.items())},
    }


def secrets_manifest(values: Mapping[str, str], goose_env: Mapping[str, str]) -> dict[str, Any]:
    """Namespace + the two Secrets, as one List for ``kubectl apply -f -``."""
    fabric = {k: values[k] for k in FABRIC_VARS if k in values}
    goose = {**{k: values[k] for k in GOOSE_VARS if k in values}, **goose_env}
    return {
        "apiVersion": "v1",
        "kind": "List",
        "items": [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}},
            secret("fab-fabric", fabric),
            secret("fab-goose", goose),
        ],
    }


def config_hash(secret_manifest: Mapping[str, Any]) -> str:
    """Changes when the Secret's values change, so the pod is replaced and reads them again."""
    data = json.dumps(secret_manifest["data"], sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()[:16]


def _deployment_patch(
    name: str,
    projects: Path,
    uid: int,
    gid: int,
    annotations: Mapping[str, str],
    env: Mapping[str, str],
) -> dict[str, Any]:
    container: dict[str, Any] = {
        "name": name,
        "volumeMounts": [{"name": "projects", "mountPath": str(projects)}],
    }
    if env:
        container["env"] = [{"name": k, "value": v} for k, v in sorted(env.items())]
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name},
        "spec": {
            "template": {
                # a new image (same tag) or new settings change these: the pod is replaced
                "metadata": {"annotations": dict(annotations)},
                "spec": {
                    "securityContext": {"runAsUser": uid, "runAsGroup": gid},
                    "containers": [container],
                    "volumes": [
                        {
                            "name": "projects",
                            "hostPath": {"path": str(projects), "type": "Directory"},
                        }
                    ],
                },
            }
        },
    }


def overlay(
    base: Path,
    where: Path,
    *,
    projects: Path,
    uid: int,
    gid: int,
    image_ids: Mapping[str, str],
    config_hashes: Mapping[str, str],
    mongo_image: str | None = None,
    images: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The kustomization that turns the base into your cluster. ``images``: registry refs that
    replace ``fab-fabric:local`` / ``fab-goose:local``."""

    def stamp(name: str) -> dict[str, str]:
        return {"fab.dev/image-id": image_ids[name], "fab.dev/config-hash": config_hashes[name]}

    patches = [
        _deployment_patch(
            "fabric", projects, uid, gid, stamp("fabric"), {"FAB_PROJECTS_DIR": str(projects)}
        ),
        _deployment_patch("goose", projects, uid, gid, stamp("goose"), {}),
    ]
    kustomization: dict[str, Any] = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": [os.path.relpath(base, where)],
        "patches": [{"patch": json.dumps(p)} for p in patches],
    }
    replaced = [
        {"name": IMAGES[name].partition(":")[0], **split_image(ref)}
        for name, ref in (images or {}).items()
    ]
    if mongo_image:
        replaced.append({"name": "mongo", **split_image(mongo_image)})
    if replaced:
        kustomization["images"] = replaced
    return kustomization


class K8s:
    def __init__(
        self,
        settings: Settings,
        env_files: Sequence[Path],
        run: Runner,
        echo: Callable[[str], None],
        *,
        checkout: Path,
        goose_env: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
        state_dir: Path | None = None,
        probe: Callable[[str], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.env_files = env_files
        self.run = run
        self.echo = echo
        self.checkout = checkout
        self.goose_env = dict(goose_env or {})
        self.environ = dict(os.environ if environ is None else environ)
        self.cluster = self.environ.get("FAB_K3D_CLUSTER") or CLUSTER
        self.context = f"k3d-{self.cluster}"
        self.state_dir = state_dir or Path.home() / ".fab" / "k8s" / self.cluster
        self.tools: dict[str, str] = {}
        self.probe = probe or _ready
        self.images: dict[str, str] = dict(IMAGES)
        self.sleep = sleep

    def _call(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        done = self.run(cmd, check=False, **kw)
        if done.returncode != 0:
            stderr = done.stderr if isinstance(done.stderr, str) else ""
            last = stderr.strip().splitlines()[-1:]
            what = " ".join([Path(cmd[0]).name, *cmd[1:3]])
            raise DeployError(f"`{what}` failed" + (f": {last[0]}" if last else ""))
        return done

    def kubectl(self, *args: str, **kw: Any) -> subprocess.CompletedProcess[Any]:
        return self._call([self.tools["kubectl"], "--context", self.context, *args], **kw)

    def go(self, *, down: bool) -> int:
        self.tools = {name: _tool(name) for name in ("docker", "k3d", "kubectl")}
        state = self.cluster_state()
        if down:
            if state is None:
                self.echo(f"fab: there is no k3d cluster {self.cluster}")
                return 0
            self.echo(f"fab: stopping the k3d cluster {self.cluster} (its volumes are kept)...")
            self._call([self.tools["k3d"], "cluster", "stop", self.cluster])
            return 0

        container_settings(self.settings, Mode.K8S)
        env = compose_env(self.settings, self.environ)
        projects = Path(env["FAB_PROJECTS_DIR"])
        projects.mkdir(parents=True, exist_ok=True)
        values = env_values(self.env_files, self.environ)
        self.images = registry_images(values) or dict(IMAGES)
        if registry_images(values):
            self.pull()
        else:
            self.build(env)
        self.ensure_cluster(state, env)
        image_ids = self.import_images()
        manifest = secrets_manifest(values, self.goose_env)
        self.kubectl("apply", "-f", "-", input=json.dumps(manifest), text=True,
                     capture_output=True)  # fmt: skip
        _, fabric, goose = manifest["items"]
        hashes = {"fabric": config_hash(fabric), "goose": config_hash(goose)}
        self.write_overlay(
            projects, env, image_ids, hashes, values.get("FAB_MONGO_IMAGE"),
            images=registry_images(values),
        )  # fmt: skip
        self.echo("fab: applying the manifests and waiting for the pods...")
        self.kubectl("apply", "-k", str(self.state_dir), capture_output=True, text=True)
        for workload in ("statefulset/mongo", "deployment/goose", "deployment/fabric"):
            self.kubectl(
                "-n", NAMESPACE, "rollout", "status", workload, f"--timeout={WAIT_TIMEOUT_S}s",
                capture_output=True, text=True,
            )  # fmt: skip
        url = f"http://127.0.0.1:{self.settings.api_port}"
        # the pods are ready; k3s's load balancer publishes the port a few seconds later
        deadline = time.monotonic() + PUBLISH_TIMEOUT_S
        while not self.probe(f"{url}/readyz"):
            if time.monotonic() > deadline:
                raise DeployError(f"the pods are ready but {url}/readyz does not answer")
            self.sleep(1)
        self.echo(
            f"fab: ready at {url} in k3d cluster "
            f"{self.cluster} (kubectl --context {self.context} -n {NAMESPACE} get pods). "
            "Set FAB_MODE=k8s in .env so the CLI asks the server."
        )
        return 0

    def cluster_state(self) -> str | None:
        """``running``, ``stopped`` or ``None`` (no such cluster)."""
        done = self._call([self.tools["k3d"], "cluster", "list", "-o", "json"],
                          capture_output=True, text=True)  # fmt: skip
        for cluster in json.loads(done.stdout or "[]"):
            if cluster.get("name") == self.cluster:
                return "running" if cluster.get("serversRunning", 0) > 0 else "stopped"
        return None

    def build(self, env: dict[str, str]) -> None:
        self.echo("fab: building the fabric and goose images...")
        build_env = {**env}
        for name in ("FAB_RUNNER_TOKEN", "FAB_API_KEYS"):
            build_env.setdefault(name, STOPPING)
        cmd = compose_command(
            self.checkout / COMPOSE, self.env_files, "build", "fabric", "goose",
            docker=self.tools["docker"],
        )  # fmt: skip
        self._call(cmd, env=build_env)

    def pull(self) -> None:
        """Pull with your docker login (no pull secret in the cluster), then import as usual."""
        self.echo("fab: pulling " + ", ".join(self.images.values()) + "...")
        for ref in self.images.values():
            self._call([self.tools["docker"], "pull", ref], capture_output=True, text=True)

    def ensure_cluster(self, state: str | None, env: dict[str, str]) -> None:
        k3d = self.tools["k3d"]
        if state == "running":
            return
        if state == "stopped":
            self.echo(f"fab: starting the k3d cluster {self.cluster}...")
            self._call([k3d, "cluster", "start", self.cluster, "--wait"])
            return
        self.echo(f"fab: creating the k3d cluster {self.cluster}...")
        cluster_env = {
            **env,
            "FAB_K3D_CLUSTER": self.cluster,
            "FAB_API_PORT": str(self.settings.api_port),
            "FAB_PUBLISH_ADDR": env.get("FAB_PUBLISH_ADDR") or "127.0.0.1",
        }
        self._call(
            [k3d, "cluster", "create", "--config", str(self.checkout / K3D_CONFIG)],
            env=cluster_env, capture_output=True, text=True,
        )  # fmt: skip

    def import_images(self) -> dict[str, str]:
        self.echo("fab: importing the images into the cluster...")
        self._call(
            [self.tools["k3d"], "image", "import", "-c", self.cluster, *self.images.values()],
            capture_output=True, text=True,
        )  # fmt: skip
        ids = {}
        for name, image in self.images.items():
            done = self._call(
                [self.tools["docker"], "image", "inspect", "--format", "{{.Id}}", image],
                capture_output=True, text=True,
            )  # fmt: skip
            ids[name] = done.stdout.strip()
        return ids

    def write_overlay(
        self,
        projects: Path,
        env: Mapping[str, str],
        image_ids: Mapping[str, str],
        config_hashes: Mapping[str, str],
        mongo_image: str | None,
        *,
        images: Mapping[str, str] | None = None,
    ) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        kustomization = overlay(
            self.checkout / K8S_BASE,
            self.state_dir,
            projects=projects,
            uid=int(env["FAB_UID"]),
            gid=int(env["FAB_GID"]),
            image_ids=image_ids,
            config_hashes=config_hashes,
            mongo_image=mongo_image,
            images=images,
        )
        path = self.state_dir / "kustomization.yaml"
        path.write_text(
            "# Written by `fab --deploy k8s`; regenerated on every deploy.\n"
            + json.dumps(kustomization, indent=2)
            + "\n"
        )
        return path
