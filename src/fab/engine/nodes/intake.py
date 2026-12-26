"""INTAKE (SPEC US-1, US-1a): prepare a run before goose plans it.

Runs at the start of the PLAN stage and is idempotent, because PLAN is re-entered after every
answer or rejection:

1. Prepare the run's workspace and record it on the run.
2. Load the requirements once into ``.fab/requirements.md`` and store their ``content_hash``.
3. Settle what is known about the stack *before* goose starts: a forced stack must be enabled and
   have its toolchain; otherwise the workspace is detected. An unusable stack fails the run
   with a clear message, before any goose time is spent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fab.db.repos import Repos
from fab.domain.models import Run, Task
from fab.engine.results import StageFailed
from fab.engine.workspace import WorkspaceProvider, init_fab_dir
from fab.integrations.sources import SourceError, SourceLoader, title_of
from fab.stacks.base import DoctorReport, StackProfile, doctor
from fab.stacks.registry import Registry, StackError

REQUIREMENTS_FILE = "requirements.md"

ToolchainCheck = Callable[[StackProfile], DoctorReport]


@dataclass(frozen=True)
class IntakeResult:
    workspace: Path
    title: str
    requirements: str
    stack: str | None
    """Forced stack, or the single stack detected in the workspace."""
    stack_forced: bool
    detected: tuple[str, ...]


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
        workspace = await self.workspaces.prepare(task, run)
        if run.workspace_path != PurePosixPath(workspace):
            await self.repos.runs.update(run.id, workspace_path=PurePosixPath(workspace))

        requirements = await self._requirements(task, workspace)

        if task.stack_forced and task.stack:
            self.require_stack(task.stack)
            stack: str | None = task.stack
            detected: tuple[str, ...] = ()
        else:
            detected = tuple(await asyncio.to_thread(self.registry.detect, workspace))
            stack = detected[0] if len(detected) == 1 else None
            if stack is not None:
                self.require_stack(stack)
        return IntakeResult(
            workspace=workspace,
            title=title_of(requirements) or task.short_name,
            requirements=requirements,
            stack=stack,
            stack_forced=task.stack_forced,
            detected=detected,
        )

    def require_stack(self, stack: str) -> StackProfile:
        """The stack must be enabled and its toolchain installed (US-1a), else the run fails."""
        try:
            profile = self.registry.get(stack)
        except StackError as exc:
            raise StageFailed(str(exc)) from exc
        report = self.toolchain_check(profile)
        if not report.ok:
            raise StageFailed(
                f"stack {stack!r} needs {', '.join(report.missing)}, which is not installed; "
                "see `fab --doctor`"
            )
        return profile

    async def _requirements(self, task: Task, workspace: Path) -> str:
        path = init_fab_dir(workspace) / REQUIREMENTS_FILE
        if path.is_file():  # resumed: keep what the plan was made from
            return await asyncio.to_thread(path.read_text, encoding="utf-8")
        try:
            loaded = await self.loader.load(task.source)
        except SourceError as exc:
            raise StageFailed(str(exc)) from exc
        await asyncio.to_thread(path.write_text, loaded.markdown, encoding="utf-8")
        if task.source.content_hash != loaded.source.content_hash:
            await self.repos.tasks.update(task.id, source=loaded.source)
        return loaded.markdown
