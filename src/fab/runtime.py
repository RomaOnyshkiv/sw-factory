"""Wire the fabric from :class:`~fab.config.Settings`: engine, worker and task service.

Every channel (``fab`` CLI, TUI, REST) builds one :class:`Runtime` and talks to its ``service``;
the process that serves runs ``worker.run()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver

from fab.config import Mode, Settings
from fab.db.repos import Repos
from fab.engine.cancel import CancelBoard
from fab.engine.checks import CheckRunner, LocalCheckRunner
from fab.engine.graph import Engine
from fab.engine.nodes.intake import ToolchainCheck
from fab.engine.stages import GooseStages
from fab.engine.worker import Worker
from fab.engine.workspace import DestinationWorkspaces, LocalWorkspaces, RepoWorkspaces
from fab.goose.executor import GooseExecutor, LocalGooseExecutor
from fab.goose.remote import (
    RemoteCheckRunner,
    RemoteGooseExecutor,
    RemoteToolchainCheck,
    RunnerClient,
)
from fab.integrations.git_provider import GitProvider
from fab.integrations.github import GitHubProvider
from fab.integrations.jira import JiraClient, JiraWriteBack
from fab.integrations.sources import SourceLoader
from fab.logging import Redactor
from fab.notify.notifier import Notifier, build_notifier
from fab.services.tasks import TaskService
from fab.stacks.base import doctor
from fab.stacks.registry import Registry


@dataclass(frozen=True)
class Runtime:
    repos: Repos
    registry: Registry
    engine: Engine
    worker: Worker
    service: TaskService
    notifier: Notifier
    toolchain_check: ToolchainCheck = doctor
    runner: RunnerClient | None = None
    """The goose runner (docker/k8s): ``/readyz`` also asks it."""


def build_executor(settings: Settings) -> GooseExecutor:
    """SC-8: an empty ``FAB_GOOSE_MODEL``/``PROVIDER`` passes nothing, so goose's default wins."""
    timeout_s = settings.stage_timeout_min * 60
    if settings.mode is Mode.LOCAL:
        return LocalGooseExecutor(
            goose_bin=settings.goose_bin,
            provider=settings.goose_provider,
            model=settings.goose_model,
            timeout_s=timeout_s,
        )
    return RemoteGooseExecutor(
        runner_client(settings),
        provider=settings.goose_provider,
        model=settings.goose_model,
        timeout_s=timeout_s,
    )


def runner_client(settings: Settings) -> RunnerClient:
    if settings.runner_token is None:  # Settings refuses this outside local mode
        raise ValueError("FAB_RUNNER_TOKEN is required for the goose runner")
    return RunnerClient(settings.goose_runner_url, settings.runner_token)


def build_checks(settings: Settings) -> CheckRunner:
    timeout_s = settings.stage_timeout_min * 60
    if settings.mode is Mode.LOCAL:
        return LocalCheckRunner(default_timeout_s=timeout_s)
    return RemoteCheckRunner(runner_client(settings), default_timeout_s=timeout_s)


def build_toolchain_check(settings: Settings) -> ToolchainCheck:
    """Local mode looks at the host's PATH; docker/k8s ask the goose container."""
    if settings.mode is Mode.LOCAL:
        return doctor
    return RemoteToolchainCheck(runner_client(settings))


def build_provider(settings: Settings) -> GitProvider | None:
    """GitHub when ``GITHUB_TOKEN`` is set; without it repository destinations fail at PLAN."""
    return None if settings.github_token is None else GitHubProvider(settings.github_token)


def build_jira(settings: Settings) -> JiraClient | None:
    """Jira when its URL, email and token are set (config checks they come together)."""
    if not (settings.jira_base_url and settings.jira_email and settings.jira_api_token):
        return None
    return JiraClient(settings.jira_base_url, settings.jira_email, settings.jira_api_token)


def build_runtime(
    settings: Settings,
    repos: Repos,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    registry: Registry | None = None,
    executor: GooseExecutor | None = None,
    checks: CheckRunner | None = None,
    toolchain_check: ToolchainCheck | None = None,
    worker_options: dict[str, Any] | None = None,
    notifier: Notifier | None = None,
    provider: GitProvider | None = None,
    jira: JiraClient | None = None,
) -> Runtime:
    registry = registry or Registry.from_entry_points(enabled=settings.enabled_stacks)
    cancels = CancelBoard()
    provider = provider or build_provider(settings)
    jira = jira if jira is not None else build_jira(settings)
    redact = Redactor.from_settings(settings)
    workspaces = DestinationWorkspaces(
        LocalWorkspaces(
            settings.workspace_root,
            confined=settings.mode is not Mode.LOCAL,
            confine_to=settings.projects_dir,
        ),
        None if provider is None else RepoWorkspaces(settings.workspace_root, provider),
    )
    toolchain_check = toolchain_check or build_toolchain_check(settings)
    stages = GooseStages(
        repos,
        registry=registry,
        executor=executor or build_executor(settings),
        workspaces=workspaces,
        loader=SourceLoader(jira),
        max_fix_attempts=settings.max_fix_attempts,
        checks=checks or build_checks(settings),
        toolchain_check=toolchain_check,
        provider=provider,
        redact=redact,
        workspace_root=settings.workspace_root,
        hil_port=settings.hil_port if settings.hil_enabled else None,
    )
    engine = Engine(
        repos, checkpointer, stages, max_fix_attempts=settings.max_fix_attempts, cancels=cancels
    )
    worker = Worker(
        repos,
        engine,
        cancels,
        max_concurrent=settings.max_concurrent_runs,
        **(worker_options or {}),
    )
    notifier = notifier if notifier is not None else build_notifier(settings)
    if jira is not None:
        notifier.add(
            JiraWriteBack(
                jira,
                repos,
                in_progress=settings.jira_status_in_progress,
                in_review=settings.jira_status_in_review,
                redact=redact,
            )
        )
    repos.tasks.observers.append(notifier.observe)
    service = TaskService(repos, engine, registry=registry)
    runner = None if settings.mode is Mode.LOCAL else runner_client(settings)
    return Runtime(
        repos, registry, engine, worker, service, notifier, toolchain_check, runner=runner
    )
