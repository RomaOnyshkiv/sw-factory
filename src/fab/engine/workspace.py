"""Where a run's files live (SPEC §8: goose never runs outside ``FAB_WORKSPACE_ROOT/<task>/<run>``).

Every workspace is a git work tree, so FIX can tell which files goose changed.

- :class:`LocalWorkspaces` (SPEC US-5, local destination): the run gets a ``git worktree`` of the
  destination repository on the task's feature branch, inside the run directory. The user's own
  checkout is never touched. A destination that is not a repository yet is ``git init``-ed with a
  ``baseline`` commit on ``main`` first; a missing or empty one is created.
- :class:`ScratchWorkspaces`: a fresh repository per run, for tests and dry runs.

``release`` ends a run's use of its workspace. The worktree goes away and the branch stays if
it was delivered; otherwise the work is saved as ``<run>.patch`` next to the run directory and the
untouched branch is deleted, so a retry can use the name again.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from fab.domain.enums import DestinationType
from fab.domain.models import Run, Task
from fab.domain.naming import branch_name
from fab.goose.protocol import FAB_DIR
from fab.integrations.git import Git, GitError

MAX_BRANCH_SUFFIX = 99


class WorkspaceError(Exception):
    pass


@dataclass(frozen=True)
class Workspace:
    path: Path
    branch: str | None = None
    base_commit: str | None = None
    warnings: tuple[str, ...] = ()
    """For the human, e.g. uncommitted changes in their checkout (shown with the plan)."""


class WorkspaceProvider(Protocol):
    async def prepare(self, task: Task, run: Run, *, title: str) -> Workspace:
        """Create (or reuse, on resume) the run's workspace. ``title`` names a new branch."""
        ...

    async def release(self, task: Task, run: Run, *, delivered: bool) -> Path | None:
        """Finish with the run's workspace; returns the saved patch of undelivered work, if any."""
        ...


def run_dir(root: Path, task_id: str, run_id: str) -> Path:
    root = root.expanduser().resolve()
    path = (root / task_id / run_id).resolve()
    if not path.is_relative_to(root) or path == root:
        raise WorkspaceError(f"workspace {path} escapes FAB_WORKSPACE_ROOT {root}")
    return path


def init_fab_dir(workspace: Path) -> Path:
    """Create ``.fab/`` with a ``.gitignore`` so the fabric's files are never committed."""
    fab = workspace / FAB_DIR
    fab.mkdir(parents=True, exist_ok=True)
    ignore = fab / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# fab working files: never committed\n*\n")
    return fab


def branch_for(task: Task, title: str) -> str:
    key = task.source.jira_key
    summary = title.removeprefix(key).strip(" :-") if key else title
    for candidate in (summary, task.short_name):
        try:
            return branch_name(candidate, jira_key=key)
        except ValueError:
            continue
    return branch_name(f"fab {task.id}")


class ScratchWorkspaces:
    """A new repository per run with an empty ``baseline`` commit; nothing is delivered."""

    def __init__(self, root: Path, git: Git | None = None) -> None:
        self.root = root
        self.git = git or Git()

    async def prepare(self, task: Task, run: Run, *, title: str) -> Workspace:
        path = run_dir(self.root, task.id, run.id)
        await asyncio.to_thread(path.mkdir, parents=True, exist_ok=True)
        if await self.git.toplevel(path) != path:
            await self.git.init(path)
            await self.git.commit_all(path, "baseline", allow_empty=True)
        await asyncio.to_thread(init_fab_dir, path)
        return Workspace(path)

    async def release(self, task: Task, run: Run, *, delivered: bool) -> Path | None:
        return None  # kept for inspection; FAB_WORKSPACE_ROOT is the fabric's own space


class LocalWorkspaces:
    def __init__(self, root: Path, git: Git | None = None) -> None:
        self.root = root
        self.git = git or Git()

    async def prepare(self, task: Task, run: Run, *, title: str) -> Workspace:
        path = run_dir(self.root, task.id, run.id)
        repo, notes = await self._repository(task)
        warnings = [*notes, *await self._dirty_warning(repo)]
        if run.workspace_path is not None and await asyncio.to_thread(path.is_dir):
            # resumed: the worktree and its branch already exist
            return Workspace(path, task.branch, run.base_commit, tuple(warnings))

        base = await self.git.head(repo)
        if base is None:
            raise WorkspaceError(f"{repo} has no commits yet: commit something first")
        branch = await self._free_branch(repo, task.branch or branch_for(task, title))
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        try:
            await self.git.worktree_add(repo, path, branch, base)
        except GitError as exc:
            # git may have created the branch before failing: don't leave it behind
            if await self.git.rev(repo, branch) == base:
                await self.git.delete_branch(repo, branch)
            raise WorkspaceError(f"cannot create the worktree for {repo}: {exc}") from exc
        await asyncio.to_thread(init_fab_dir, path)
        return Workspace(path, branch, base, tuple(warnings))

    async def release(self, task: Task, run: Run, *, delivered: bool) -> Path | None:
        path = run_dir(self.root, task.id, run.id)
        if not await asyncio.to_thread(path.is_dir):
            return None  # already released
        repo = Path(task.destination.value)
        patch: Path | None = None
        if not delivered and run.base_commit:
            diff = await self.git.patch(path, run.base_commit)
            if diff.strip():
                patch = path.parent / f"{run.id}.patch"
                await asyncio.to_thread(patch.write_text, diff, encoding="utf-8")
        await self.git.worktree_remove(repo, path)
        # only fab commits on the branch, and only at delivery: an undelivered branch that still
        # points at its base holds nothing of anyone's, so it is deleted
        if (
            not delivered
            and task.branch
            and run.base_commit
            and await self.git.rev(repo, task.branch) == run.base_commit
        ):
            await self.git.delete_branch(repo, task.branch)
        return patch

    # --- helpers --------------------------------------------------------------------------------

    async def _repository(self, task: Task) -> tuple[Path, list[str]]:
        """The destination as a repository root, creating and initialising it when needed."""
        if task.destination.type is not DestinationType.LOCAL:
            raise WorkspaceError("repository destinations are not supported yet (clone + PR: T19)")
        dest = Path(task.destination.value)
        if await asyncio.to_thread(dest.exists) and not await asyncio.to_thread(dest.is_dir):
            raise WorkspaceError(f"destination {dest} exists and is not a directory")
        await asyncio.to_thread(dest.mkdir, parents=True, exist_ok=True)
        dest = await asyncio.to_thread(dest.resolve)

        top = await self.git.toplevel(dest)
        if top == dest:
            return dest, []
        if top is not None:
            raise WorkspaceError(
                f"destination {dest} is inside the git repository {top}: "
                "use the repository root as the destination"
            )
        await self.git.init(dest)
        await self.git.commit_all(dest, "baseline", allow_empty=True)
        return dest, [
            f"{dest} was not a git repository: initialised it with a baseline commit on main"
        ]

    async def _dirty_warning(self, repo: Path) -> list[str]:
        changes = await self.git.dirty(repo)
        if not changes:
            return []
        head = (await self.git.head(repo) or "")[:12]
        return [
            f"{repo} has uncommitted changes ({len(changes)} paths); the feature branch is based "
            f"on HEAD {head} and does not include them"
        ]

    async def _free_branch(self, repo: Path, branch: str) -> str:
        if not await self.git.branch_exists(repo, branch):
            return branch
        for n in range(2, MAX_BRANCH_SUFFIX + 1):
            candidate = f"{branch}_{n}"
            if not await self.git.branch_exists(repo, candidate):
                return candidate
        raise WorkspaceError(f"branch {branch} and all its numbered variants already exist")
