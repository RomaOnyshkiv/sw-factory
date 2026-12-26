"""DELIVER (SPEC US-5), local destination: commit the run's work on its feature branch.

The work is committed in the run's worktree, so the commit lands on the feature branch in the
user's repository while their own checkout stays as it was. The worktree is then removed; the
branch stays. Nothing is ever pushed for a local destination.

Defence in depth (SPEC §8 "never deliver code whose verify did not pass"): the graph only routes
here after a passing VERIFY, and the stage checks that again before it commits.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.enums import DestinationType
from fab.domain.models import Run, Stage, StageOutcome, Task
from fab.engine.nodes.common import workspace_of
from fab.engine.nodes.intake import REQUIREMENTS_FILE
from fab.engine.results import Done, StageContext, StageFailed
from fab.engine.workspace import WorkspaceError, WorkspaceProvider
from fab.goose.protocol import FAB_DIR
from fab.integrations.git import Git, GitError
from fab.integrations.sources import title_of

SUBJECT_MAX = 72


class DeliverStage:
    def __init__(self, repos: Repos, workspaces: WorkspaceProvider, git: Git | None = None) -> None:
        self.repos = repos
        self.workspaces = workspaces
        self.git = git or Git()

    async def __call__(self, ctx: StageContext) -> Done:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        if task.destination.type is not DestinationType.LOCAL:
            raise StageFailed("repository destinations are not supported yet (clone + PR: T19)")
        if not _verified(run):
            raise StageFailed("refusing to deliver: the last verification did not pass")
        if not task.branch or not run.base_commit:
            raise StageFailed("the run has no feature branch to deliver on")
        workspace = workspace_of(run)

        try:
            sha = await self.git.commit_all(workspace, await _message(task, run, workspace))
            await self.workspaces.release(task, run, delivered=True)
        except (GitError, WorkspaceError) as exc:
            raise StageFailed(f"delivery failed: {exc}") from exc

        dest = task.destination.value
        head = (sha or run.base_commit)[:12]
        note = "" if sha else " (no changes to commit)"
        return Done(
            f"Delivered on branch {task.branch} in {dest} at {head}{note}.\n"
            f"Your checkout is unchanged; to look at it: git -C {dest} switch {task.branch}"
        )


def _verified(run: Run) -> bool:
    verifies = [r for r in run.stage_history if r.stage is Stage.VERIFY]
    return bool(verifies) and verifies[-1].outcome is StageOutcome.SUCCEEDED


async def _message(task: Task, run: Run, workspace: Path) -> str:
    requirements = workspace / FAB_DIR / REQUIREMENTS_FILE
    title = task.short_name
    if await asyncio.to_thread(requirements.is_file):
        text = await asyncio.to_thread(requirements.read_text, encoding="utf-8")
        title = title_of(text) or title
    if task.source.jira_key and not title.startswith(task.source.jira_key):
        title = f"{task.source.jira_key}: {title}"
    if len(title) > SUBJECT_MAX:
        title = title[: SUBJECT_MAX - 1].rstrip() + "…"
    checks = sorted({c.name for c in run.checks if c.passed})
    return (
        f"{title}\n\n"
        "Built and verified by fab (plan in SPEC.md and tasks/).\n"
        f"Checks passed: {', '.join(checks) or 'none'}\n\n"
        f"fab-task: {task.id}\nfab-run: {run.id}\n"
    )
