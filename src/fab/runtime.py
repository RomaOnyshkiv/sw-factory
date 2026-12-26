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


def build_executor(settings: Settings) -> GooseExecutor:
    """SC-8: an empty ``FAB_GOOSE_MODEL``/``PROVIDER`` passes nothing, so goose's default wins."""
    if settings.mode is not Mode.LOCAL:
        raise NotImplementedError("docker/k8s modes need the goose-runner executor (T21)")
    return LocalGooseExecutor(
        goose_bin=settings.goose_bin,
        provider=settings.goose_provider,
        model=settings.goose_model,
        timeout_s=settings.stage_timeout_min * 60,
    )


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
    toolchain_check: ToolchainCheck = doctor,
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
        LocalWorkspaces(settings.workspace_root),
        None if provider is None else RepoWorkspaces(settings.workspace_root, provider),
    )
    stages = GooseStages(
        repos,
        registry=registry,
        executor=executor or build_executor(settings),
        workspaces=workspaces,
        loader=SourceLoader(jira),
        max_fix_attempts=settings.max_fix_attempts,
        checks=checks or LocalCheckRunner(default_timeout_s=settings.stage_timeout_min * 60),
        toolchain_check=toolchain_check,
        provider=provider,
        redact=redact,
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
    return Runtime(repos, registry, engine, worker, service, notifier)
