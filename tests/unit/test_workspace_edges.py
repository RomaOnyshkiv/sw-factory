"""Workspace providers on their error and edge paths, with fakes for git and GitHub."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from fab.domain.models import Destination, Run, Source, Task
from fab.engine.workspace import (
    MAX_BRANCH_SUFFIX,
    LocalWorkspaces,
    RepoWorkspaces,
    WorkspaceError,
    run_dir,
)
from fab.integrations.git import Git, GitError
from fab.integrations.git_provider import RepoRef

URL = "https://github.com/acme/app"


def task_for(destination: Destination) -> Task:
    return Task.new(source=Source.prompt("Add a thing"), destination=destination, owner="roma")


class Taken:
    """A GitHub stand-in that only knows which branches exist."""

    def __init__(self, branches: set[str]) -> None:
        self.branches = branches

    async def branch_exists(self, repo: RepoRef, branch: str) -> bool:
        return branch in self.branches


def repo_workspaces(tmp_path: Path, branches: set[str] | None = None) -> RepoWorkspaces:
    return RepoWorkspaces(tmp_path / "ws", Taken(branches or set()))  # type: ignore[arg-type]


async def test_each_provider_refuses_the_other_kind_of_destination(tmp_path: Path) -> None:
    repo_task, local_task = task_for(Destination.repo(URL)), task_for(Destination.local("/x"))
    with pytest.raises(WorkspaceError, match="only handles local destinations"):
        await LocalWorkspaces(tmp_path).prepare(
            repo_task, Run.new(task_id=repo_task.id, attempt_no=1), title="t"
        )
    with pytest.raises(WorkspaceError, match="only handles repository destinations"):
        await repo_workspaces(tmp_path).prepare(
            local_task, Run.new(task_id=local_task.id, attempt_no=1), title="t"
        )


async def test_taken_branch_names_get_the_next_free_suffix_until_none_is_left(
    tmp_path: Path,
) -> None:
    repo = RepoRef("acme", "app")
    two_taken = repo_workspaces(tmp_path, {"feature/x", "feature/x_2"})
    assert await two_taken._free_branch(repo, "feature/x") == "feature/x_3"

    every = {"feature/x"} | {f"feature/x_{n}" for n in range(2, MAX_BRANCH_SUFFIX + 1)}
    with pytest.raises(WorkspaceError, match="all its numbered variants already exist"):
        await repo_workspaces(tmp_path, every)._free_branch(repo, "feature/x")


async def test_releasing_a_clone_keeps_a_patch_only_for_undelivered_work(tmp_path: Path) -> None:
    workspaces = repo_workspaces(tmp_path)
    task = task_for(Destination.repo(URL))
    run = Run.new(task_id=task.id, attempt_no=1)
    assert await workspaces.release(task, run, delivered=False) is None  # nothing was cloned

    clone = run_dir(workspaces.root, task.id, run.id)
    clone.mkdir(parents=True)
    assert await workspaces.release(task, run, delivered=False) is None  # no base commit yet
    assert not clone.exists()

    clone.mkdir(parents=True)
    based = run.model_copy(update={"base_commit": "abc123"})
    assert await workspaces.release(task, based, delivered=True) is None  # delivered: no patch
    assert not clone.exists()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - test setup, fixed argv
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class NoWorktree(Git):
    """``git worktree add`` fails before creating the branch."""

    async def worktree_add(self, *args: Any, **kwargs: Any) -> None:
        raise GitError("worktree add failed: disk full")


async def test_a_failed_worktree_leaves_no_branch_behind(tmp_path: Path) -> None:
    dest = tmp_path / "app"
    dest.mkdir()
    git(dest, "init", "-q", "--initial-branch=main")
    git(
        dest,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    task = task_for(Destination.local(str(dest)))
    workspaces = LocalWorkspaces(tmp_path / "ws", NoWorktree())

    with pytest.raises(WorkspaceError, match="cannot create the worktree .*disk full"):
        await workspaces.prepare(task, Run.new(task_id=task.id, attempt_no=1), title="Add X")

    assert git(dest, "branch", "--format=%(refname:short)").split() == ["main"]


class NoChanges(Git):
    async def patch(self, cwd: Path, base: str) -> str:
        return "\n"


async def test_an_undelivered_clone_without_changes_leaves_no_patch(tmp_path: Path) -> None:
    workspaces = RepoWorkspaces(tmp_path / "ws", Taken(set()), NoChanges())  # type: ignore[arg-type]
    task = task_for(Destination.repo(URL))
    run = Run.new(task_id=task.id, attempt_no=1).model_copy(update={"base_commit": "abc123"})
    clone = run_dir(workspaces.root, task.id, run.id)
    clone.mkdir(parents=True)

    assert await workspaces.release(task, run, delivered=False) is None
    assert not clone.exists() and not list(clone.parent.glob("*.patch"))
