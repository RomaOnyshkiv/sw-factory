"""The goose-backed implementation of :class:`~fab.engine.results.Stages`: one object that wires
INTAKE/PLAN/BUILD/VERIFY/FIX/DELIVER to their shared dependencies."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.models import Artifact
from fab.engine.checks import CheckRunner, LocalCheckRunner
from fab.engine.nodes.build import BuildStage
from fab.engine.nodes.deliver import DeliverStage
from fab.engine.nodes.fix import FixStage
from fab.engine.nodes.intake import Intake, ToolchainCheck
from fab.engine.nodes.plan import PlanStage
from fab.engine.nodes.verify import VerifyStage
from fab.engine.results import (
    Done,
    NeedFlashApproval,
    NeedInput,
    NeedScopeApproval,
    StageContext,
    VerifyReport,
)
from fab.engine.workspace import WorkspaceProvider
from fab.goose.executor import GooseExecutor
from fab.integrations.git import Git
from fab.integrations.git_provider import GitProvider
from fab.integrations.sources import SourceLoader
from fab.stacks.base import doctor
from fab.stacks.registry import Registry


class GooseStages:
    def __init__(
        self,
        repos: Repos,
        *,
        registry: Registry,
        executor: GooseExecutor,
        workspaces: WorkspaceProvider,
        loader: SourceLoader,
        max_fix_attempts: int,
        checks: CheckRunner | None = None,
        git: Git | None = None,
        toolchain_check: ToolchainCheck = doctor,
        provider: GitProvider | None = None,
        redact: Callable[[str], str] | None = None,
        workspace_root: Path | None = None,
        hil_port: str | None = None,
    ) -> None:
        self.repos = repos
        self.workspaces = workspaces
        git = git or Git()
        checks = checks or LocalCheckRunner()
        intake = Intake(repos, loader, workspaces, registry, toolchain_check=toolchain_check)
        self._plan = PlanStage(repos, intake, executor, registry)
        self._build = BuildStage(
            repos, intake, executor, max_fix_attempts=max_fix_attempts, checks=checks
        )
        self._verify = VerifyStage(
            repos,
            intake,
            checks=checks,
            workspace_root=workspace_root,
            hil_port=hil_port,
            git=git,
        )
        self._fix = FixStage(repos, intake, executor, max_fix_attempts=max_fix_attempts, git=git)
        self._deliver = DeliverStage(
            repos, workspaces, git, provider=provider, redact=redact, registry=registry
        )

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        return await self._plan(ctx)

    async def build(self, ctx: StageContext) -> Done | NeedInput:
        return await self._build(ctx)

    async def verify(self, ctx: StageContext) -> VerifyReport | NeedFlashApproval:
        return await self._verify(ctx)

    async def fix(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        return await self._fix(ctx)

    async def deliver(self, ctx: StageContext) -> Done:
        return await self._deliver(ctx)

    async def cleanup(self, ctx: StageContext) -> None:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        if run.workspace_path is None:
            return  # failed before a workspace existed
        patch = await self.workspaces.release(task, run, delivered=False)
        if patch is not None:
            await self.repos.runs.add_artifact(run.id, await _artifact(patch))


async def _artifact(path: Path) -> Artifact:
    data = await asyncio.to_thread(path.read_bytes)
    return Artifact(
        name=path.name, path=str(path), sha256=hashlib.sha256(data).hexdigest(), size=len(data)
    )
