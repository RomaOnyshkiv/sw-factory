"""``fab --deploy docker|k8s [--down]`` (SPEC US-8, T22).

docker: ``docker compose`` with ``deploy/docker/compose.yaml`` from this checkout. It builds the
images, starts fabric, goose and mongo, and waits until every health check passes (the fabric's
is ``/readyz``, which also asks the goose runner). ``--down`` stops the stack and keeps its
volumes: tasks, workspaces and caches survive.

Before anything starts, the settings are checked as the containers will see them (real API keys,
a runner token), so a bad ``.env`` fails here with fab's own message rather than in a container
log. Compose gets the same ``.env`` files fab reads, for interpolation only: each container's
variables are listed in compose.yaml.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404  (docker compose with an argument list)
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from fab.config import Mode, Settings, default_env_files

COMPOSE = Path("deploy/docker/compose.yaml")
PROJECT = "fab"
WAIT_TIMEOUT_S = 600

Runner = Callable[..., subprocess.CompletedProcess[Any]]


class DeployError(Exception):
    pass


def find_compose(start: Path | None = None) -> Path:
    """compose.yaml of the checkout fab runs from (or the one around ``start``)."""
    here = Path(__file__).resolve()
    for base in (*here.parents, *(start or Path.cwd()).resolve().parents, start or Path.cwd()):
        candidate = base / COMPOSE
        if candidate.is_file():
            return candidate
    raise DeployError(
        "fab --deploy needs a checkout of the sw-factory repository "
        f"(it builds the images from {COMPOSE})"
    )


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


def compose_env(settings: Settings, environ: dict[str, str] | None = None) -> dict[str, str]:
    """The environment ``docker compose`` runs with: the caller's, plus the host user's ids (so
    files the containers write in FAB_PROJECTS_DIR belong to you) and the projects directory."""
    env = dict(os.environ if environ is None else environ)
    projects = settings.projects_dir or Path.home() / ".fab" / "projects"
    env["FAB_PROJECTS_DIR"] = str(projects)
    env.setdefault("FAB_UID", str(os.getuid()))
    env.setdefault("FAB_GID", str(os.getgid()))
    env.setdefault("FAB_COMPOSE_PROJECT", PROJECT)
    return env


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
) -> int:
    """Returns the exit code of ``docker compose``. ``overrides``: extra compose files (tests)."""
    if target == "k8s":
        raise DeployError("--deploy k8s is not available yet (T23); use --deploy docker")
    if target != "docker":
        raise DeployError(f"unknown deploy target {target!r}: use docker or k8s")
    docker = shutil.which("docker")
    if docker is None:
        raise DeployError("docker is not installed or not on PATH")
    compose = compose or find_compose()
    stack = [compose, *overrides]
    files = [Path(f) for f in (default_env_files() if env_files is None else env_files)]
    env = compose_env(settings)
    if down:
        # compose interpolates the whole file even to stop it; these values are not used
        for name in ("FAB_RUNNER_TOKEN", "FAB_API_KEYS"):
            env.setdefault(name, "unused-when-stopping")
        echo("fab: stopping the docker stack (volumes are kept)...")
        done = run(compose_command(stack, files, "down", docker=docker), env=env, check=False)
        return int(done.returncode)

    container_settings(settings, Mode.DOCKER)
    Path(env["FAB_PROJECTS_DIR"]).mkdir(parents=True, exist_ok=True)
    echo(f"fab: building and starting fabric, goose and mongo ({compose})...")
    up = compose_command(
        stack,
        files,
        "up", "-d", "--build", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S),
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
