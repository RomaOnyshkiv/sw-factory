"""INTAKE (SPEC US-1, US-1a): prepare a run before goose plans it.

Runs at the start of the PLAN stage and is idempotent, because PLAN is re-entered after every
answer or rejection:

1. Load the requirements once and store their ``content_hash``.
2. Prepare the run's workspace (for a local destination: a worktree on the feature branch) and
   record it, the branch and its base commit. A copy of the requirements goes to
   ``.fab/requirements.md``.
3. Settle what is known about the stack *before* goose starts: a forced stack must be enabled and
   have its toolchain; otherwise the workspace is detected. An unusable stack fails the run
   with a clear message, before any goose time is spent.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fab.db.repos import Repos
from fab.domain.models import Run, Task
from fab.engine.results import StageFailed
from fab.engine.workspace import WorkspaceError, WorkspaceProvider, init_fab_dir
from fab.integrations.sources import Requirements, SourceError, SourceLoader, title_of
from fab.stacks.base import DoctorReport, StackProfile, doctor
from fab.stacks.registry import Registry, StackError

REQUIREMENTS_FILE = "requirements.md"

ToolchainCheck = Callable[[StackProfile], DoctorReport | Awaitable[DoctorReport]]
"""Sync (the host's PATH) or async (the goose container's, via goose_runner)."""


@dataclass(frozen=True)
class IntakeResult:
    workspace: Path
    title: str
    requirements: str
    stack: str | None
    """Forced stack, or the single stack detected in the workspace."""
    stack_forced: bool
    detected: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    """About the destination, e.g. uncommitted changes in the user's checkout."""


class Intake:
    def __init__(
        self,
        repos: Repos,
        loader: SourceLoader,
        workspaces: WorkspaceProvider,
        registry: Registry,
        *,
        toolchain_check: ToolchainCheck = doctor,
    ) -> None:
        self.repos = repos
        self.loader = loader
        self.workspaces = workspaces
        self.registry = registry
        self.toolchain_check = toolchain_check

    async def prepare(self, task: Task, run: Run) -> IntakeResult:
        # On a run's first PLAN the requirements are loaded before the workspace exists: a
        # Jira title names the feature branch. On resume they come from the stored copy.
        loaded = await self._load(task) if run.workspace_path is None else None
        try:
            ws = await self.workspaces.prepare(
                task, run, title=loaded.title if loaded else task.short_name
            )
        except WorkspaceError as exc:
            raise StageFailed(str(exc)) from exc
        workspace = ws.path
        if run.workspace_path != PurePosixPath(workspace) or run.base_commit != ws.base_commit:
            await self.repos.runs.update(
                run.id, workspace_path=PurePosixPath(workspace), base_commit=ws.base_commit
            )
        if ws.branch is not None and task.branch != ws.branch:
            await self.repos.tasks.update(task.id, branch=ws.branch)

        requirements = await self._requirements(task, workspace, loaded)

        if task.stack_forced and task.stack:
            await self.require_stack(task.stack)
            stack: str | None = task.stack
            detected: tuple[str, ...] = ()
        else:
            detected = tuple(await asyncio.to_thread(self.registry.detect, workspace))
            stack = detected[0] if len(detected) == 1 else None
            if stack is not None:
                await self.require_stack(stack)
        return IntakeResult(
            workspace=workspace,
            title=title_of(requirements) or task.short_name,
            requirements=requirements,
            stack=stack,
            stack_forced=task.stack_forced,
            detected=detected,
            warnings=ws.warnings,
        )

    async def require_stack(self, stack: str) -> StackProfile:
        """The stack must be enabled and its toolchain installed (US-1a), else the run fails."""
        try:
            profile = self.registry.get(stack)
        except StackError as exc:
            raise StageFailed(str(exc)) from exc
        checked = self.toolchain_check(profile)
        report = await checked if inspect.isawaitable(checked) else checked
        if not report.ok:
            raise StageFailed(
                f"stack {stack!r} needs {', '.join(report.missing)}, which is not installed; "
                "see `fab --doctor`"
            )
        return profile

    async def _load(self, task: Task) -> Requirements:
        try:
            loaded = await self.loader.load(task.source)
        except SourceError as exc:
            raise StageFailed(str(exc)) from exc
        if task.source.content_hash != loaded.source.content_hash:
            await self.repos.tasks.update(task.id, source=loaded.source)
        return loaded

    async def _requirements(self, task: Task, workspace: Path, loaded: Requirements | None) -> str:
        path = init_fab_dir(workspace) / REQUIREMENTS_FILE
        if loaded is None and path.is_file():  # resumed: keep what the plan was made from
            return await asyncio.to_thread(path.read_text, encoding="utf-8")
        loaded = loaded or await self._load(task)
        await asyncio.to_thread(path.write_text, loaded.markdown, encoding="utf-8")
        return loaded.markdown
