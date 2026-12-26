"""Local delivery end to end (SPEC US-5, SC-18): real git, real Engine + Mongo, fake goose.

Each test builds a destination on disk, runs a task through every stage with the ``toy`` stack
from ``test_verify_fix``, and then inspects the destination with plain git commands.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.mongodb import MongoDBSaver
from pymongo.asynchronous.database import AsyncDatabase

from fab.db.repos import Repos
from fab.domain.models import Destination, Run, Source, Stage, StageOutcome, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine, RunOutcome
from fab.engine.nodes.deliver import DeliverStage
from fab.engine.results import StageContext, StageFailed
from fab.engine.stages import GooseStages
from fab.engine.workspace import NO_PROVIDER, DestinationWorkspaces, LocalWorkspaces, run_dir
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.sources import SourceLoader
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.integration.test_verify_fix import (
    TESTS,
    ToyProfile,
    ask,
    build_turn,
    plan_turn,
    toolchain_ok,
)

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
BRANCH = "feature/add_an_add_function"


GIT = shutil.which("git") or "git"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - test helper, fixed argv
        [GIT, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "--initial-branch=main")
    git(path, "config", "user.email", "dev@example.com")
    git(path, "config", "user.name", "Dev")
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "initial")
    return path


def files_in(repo: Path, ref: str) -> set[str]:
    return set(git(repo, "ls-tree", "-r", "--name-only", ref).splitlines())


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@dataclass
class Harness:
    db: Db
    engine: Engine
    goose: FakeGoose
    root: Path

    @property
    def repos(self) -> Repos:
        return Repos(self.db)

    async def task(self, dest: Path | str, source: Source | None = None) -> Task:
        destination = (
            Destination.repo(dest) if isinstance(dest, str) else Destination.local(str(dest))
        )
        task = Task.new(
            source=source or Source.prompt("Add an add() function"),
            destination=destination,
            owner="roma",
        )
        await self.repos.tasks.insert(task)
        return task

    async def run(self, dest: Path | str) -> tuple[Task, RunOutcome]:
        task = await self.task(dest)
        out = await self.engine.start(task.id)
        if out.status is not Status.AWAITING_APPROVAL:
            return task, out
        return task, await self.engine.decide(task.id, approved=True, by="roma")

    async def error(self, out: RunOutcome) -> str | None:
        return (await self.repos.runs.get(out.run_id)).error


@pytest.fixture
def make_harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path) -> Any:
    def make() -> Harness:
        root = tmp_path / "workspaces"
        goose = make_fake_goose(tmp_path / "goose")
        repos = Repos(db)
        stages = GooseStages(
            repos,
            registry=Registry([ToyProfile()]),
            executor=LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1),
            workspaces=DestinationWorkspaces(LocalWorkspaces(root), None),
            loader=SourceLoader(),
            max_fix_attempts=3,
            checks=LocalCheckRunner(default_timeout_s=120, kill_grace_s=1),
            toolchain_check=toolchain_ok,
        )
        engine = Engine(repos, checkpointer, stages, max_fix_attempts=3)
        return Harness(db, engine, goose, root)

    return make


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    return (tmp_path / "dest").resolve()


# --- existing repository ------------------------------------------------------------------------


async def test_existing_repo_gets_a_feature_branch_and_the_checkout_is_untouched(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"README.md": "# app\n", "lib.py": "X = 1\n"})
    main_before = git(dest, "rev-parse", "main")
    h.goose.set_turns(plan_turn(), build_turn())

    task, out = await h.run(dest)

    assert out.status is Status.COMPLETED, await h.error(out)
    # SC-18: the user's checkout is exactly as it was
    assert git(dest, "branch", "--show-current") == "main"
    assert git(dest, "rev-parse", "main") == main_before
    assert git(dest, "status", "--porcelain") == ""
    assert sorted(p.name for p in dest.iterdir()) == [".git", "README.md", "lib.py"]

    # the work is one commit on the feature branch, on top of main
    assert git(dest, "rev-parse", f"{BRANCH}~1") == main_before
    delivered = files_in(dest, BRANCH)
    assert {"app.py", "SPEC.md", "tasks/todo.md", "tests/test_app.py", "README.md"} <= delivered
    assert not any(p.startswith(".fab") or "__pycache__" in p for p in delivered)
    message = git(dest, "log", "-1", "--format=%B", BRANCH)
    assert message.startswith("Add an add() function\n")
    assert f"fab-task: {task.id}" in message and "Checks passed: compile" in message
    assert git(dest, "log", "-1", "--format=%an <%ae>", BRANCH) == "Dev <dev@example.com>"

    # the worktree is gone, the branch stays
    workspace = run_dir(h.root, task.id, out.run_id)
    assert not workspace.exists()
    assert len(git(dest, "worktree", "list").splitlines()) == 1
    stored = await h.repos.tasks.get(task.id)
    run = await h.repos.runs.get(out.run_id)
    assert stored.branch == BRANCH and run.base_commit == main_before
    assert all(c["cwd"] == str(workspace) for c in h.goose.calls())  # goose ran only there


async def test_uncommitted_changes_are_warned_about_and_left_alone(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    head = git(dest, "rev-parse", "HEAD")
    (dest / "lib.py").write_text("X = 2  # work in progress\n")
    (dest / "scratch.txt").write_text("mine\n")
    h.goose.set_turns(plan_turn(), build_turn())
    task = await h.task(dest)

    out = await h.engine.start(task.id)

    assert out.interaction is not None
    context = out.interaction.context or ""
    assert f"Warning: {dest} has uncommitted changes (2 paths)" in context
    assert f"based on HEAD {head[:12]}" in context

    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED, await h.error(out)
    assert (dest / "lib.py").read_text() == "X = 2  # work in progress\n"
    assert (dest / "scratch.txt").read_text() == "mine\n"
    assert git(dest, "show", f"{BRANCH}:lib.py") == "X = 1"  # based on HEAD, not the dirty tree
    assert "scratch.txt" not in files_in(dest, BRANCH)


async def test_taken_branch_name_gets_a_suffix(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    git(dest, "branch", BRANCH)
    taken = git(dest, "rev-parse", BRANCH)
    h.goose.set_turns(plan_turn(), build_turn())

    task, out = await h.run(dest)

    assert out.status is Status.COMPLETED, await h.error(out)
    assert (await h.repos.tasks.get(task.id)).branch == f"{BRANCH}_2"
    assert git(dest, "rev-parse", BRANCH) == taken  # the existing branch is not touched
    assert "app.py" in files_in(dest, f"{BRANCH}_2")


async def test_existing_tests_are_protected_from_the_first_build_turn(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"tests/test_old.py": "def test_old():\n    assert True\n"})
    h.goose.set_turns(
        plan_turn(),
        build_turn(delete=["tests/test_old.py"]),
        build_turn(prompt_contains="`tests/test_old.py` was deleted")
        | {"write": {**build_turn()["write"], "tests/test_old.py": TESTS}},
    )

    _, out = await h.run(dest)

    assert out.status is Status.COMPLETED, await h.error(out)
    assert (await h.repos.runs.get(out.run_id)).fix_attempts == 1


async def test_resumed_plan_reuses_the_worktree(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    h.goose.set_turns(ask("Floats too?"), plan_turn(), build_turn())
    task = await h.task(dest)

    out = await h.engine.start(task.id)
    assert out.status is Status.AWAITING_INPUT
    out = await h.engine.answer(task.id, "yes", by="roma")
    assert out.status is Status.AWAITING_APPROVAL, await h.error(out)
    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED, await h.error(out)
    assert git(dest, "branch", "--list", "feature/*").split() == [BRANCH]


# --- destinations that are not repositories yet -------------------------------------------------


async def test_plain_directory_is_initialised_with_a_baseline(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    dest.mkdir()
    (dest / "notes.md").write_text("# notes\n")
    h.goose.set_turns(plan_turn(), build_turn())
    task = await h.task(dest)

    out = await h.engine.start(task.id)

    assert out.interaction is not None
    assert "was not a git repository: initialised it with a baseline commit on main" in (
        out.interaction.context or ""
    )
    assert git(dest, "log", "--format=%s", "main") == "baseline"
    assert files_in(dest, "main") == {"notes.md"}

    out = await h.engine.decide(task.id, approved=True, by="roma")

    assert out.status is Status.COMPLETED, await h.error(out)
    assert git(dest, "branch", "--show-current") == "main"
    assert git(dest, "status", "--porcelain") == ""
    assert {"notes.md", "app.py"} <= files_in(dest, BRANCH)


@pytest.mark.parametrize("exists", [False, True], ids=["missing", "empty"])
async def test_missing_or_empty_path_is_created(
    make_harness: Any, dest: Path, exists: bool
) -> None:
    h: Harness = make_harness()
    if exists:
        dest.mkdir()
    h.goose.set_turns(plan_turn(), build_turn())

    _, out = await h.run(dest / "new" if not exists else dest)

    target = dest / "new" if not exists else dest
    assert out.status is Status.COMPLETED, await h.error(out)
    assert git(target, "log", "--format=%s", "main") == "baseline"
    assert files_in(target, "main") == set()
    assert "app.py" in files_in(target, BRANCH)


# --- failure, cancel and refusals ---------------------------------------------------------------


async def test_failed_run_saves_a_patch_and_removes_worktree_and_branch(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    h.goose.set_turns(plan_turn(), {"exit_code": 3})

    task, out = await h.run(dest)

    assert out.status is Status.FAILED
    assert not run_dir(h.root, task.id, out.run_id).exists()
    assert git(dest, "branch", "--list", "feature/*") == ""  # an empty branch is not kept
    assert git(dest, "status", "--porcelain") == ""
    run = await h.repos.runs.get(out.run_id)
    [artifact] = run.artifacts
    patch = Path(artifact.path)
    assert artifact.name == f"{out.run_id}.patch" and patch.is_file()
    assert "+++ b/SPEC.md" in patch.read_text()
    assert artifact.size == patch.stat().st_size


async def test_cancel_releases_the_worktree(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    h.goose.set_turns(plan_turn())
    task = await h.task(dest)
    out = await h.engine.start(task.id)
    assert run_dir(h.root, task.id, out.run_id).is_dir()

    await h.engine.cancel(task.id, by="roma")

    assert (await h.repos.tasks.get(task.id)).status is Status.CANCELLED
    assert not run_dir(h.root, task.id, out.run_id).exists()
    assert git(dest, "branch", "--list", "feature/*") == ""


async def test_destination_inside_a_repository_is_refused(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"sub/lib.py": "X = 1\n"})
    h.goose.set_turns(plan_turn())

    _, out = await h.run(dest / "sub")

    error = await h.error(out)
    assert out.status is Status.FAILED
    assert error is not None and f"is inside the git repository {dest}" in error
    assert h.goose.calls() == []


async def test_repository_without_commits_is_refused(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    dest.mkdir()
    git(dest, "init", "-q")

    _, out = await h.run(dest)

    assert await h.error(out) == f"plan failed: {dest} has no commits yet: commit something first"


async def test_destination_that_is_a_file_is_refused(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    dest.write_text("not a dir")

    _, out = await h.run(dest)

    assert await h.error(out) == f"plan failed: destination {dest} exists and is not a directory"


async def test_repository_destinations_need_a_github_token(make_harness: Any) -> None:
    h: Harness = make_harness()

    _, out = await h.run("https://github.com/acme/app")

    assert await h.error(out) == f"plan failed: {NO_PROVIDER}"


async def test_deliver_refuses_without_a_passing_verify(make_harness: Any, dest: Path) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    h.goose.set_turns(plan_turn())
    task = await h.task(dest)
    out = await h.engine.start(task.id)
    deliver = DeliverStage(h.repos, LocalWorkspaces(h.root))
    ctx = StageContext(task_id=task.id, run_id=out.run_id)

    with pytest.raises(StageFailed, match="the last verification did not pass"):
        await deliver(ctx)

    await h.repos.runs.end_stage(out.run_id, Stage.PLAN, StageOutcome.SUCCEEDED)
    await h.repos.runs.start_stage(out.run_id, Stage.VERIFY)
    await h.repos.runs.end_stage(out.run_id, Stage.VERIFY, StageOutcome.SUCCEEDED)
    await h.repos.tasks.update(task.id, branch=None)
    with pytest.raises(StageFailed, match="no feature branch"):
        await deliver(ctx)


async def test_rejected_delivery_commit_fails_and_keeps_the_work_as_a_patch(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    make_repo(dest, {"lib.py": "X = 1\n"})
    hook = dest / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'commits frozen' >&2\nexit 1\n")
    hook.chmod(0o755)  # the user's own hook still applies to fab's commit
    h.goose.set_turns(plan_turn(), build_turn())

    task, out = await h.run(dest)

    assert out.status is Status.FAILED
    error = await h.error(out)
    assert error is not None and error.startswith("deliver failed: delivery failed: git commit")
    assert "commits frozen" in error
    run = await h.repos.runs.get(out.run_id)
    assert "+++ b/app.py" in Path(run.artifacts[0].path).read_text()
    assert git(dest, "branch", "--list", "feature/*") == ""
    assert not run_dir(h.root, task.id, out.run_id).exists()


async def test_deliver_refuses_repository_destinations_without_a_provider(
    make_harness: Any, dest: Path
) -> None:
    h: Harness = make_harness()
    task = await h.task("https://github.com/acme/app")
    run = Run.new(task_id=task.id, attempt_no=1)
    await h.repos.runs.insert(run)

    with pytest.raises(StageFailed, match="need GITHUB_TOKEN"):
        await DeliverStage(h.repos, LocalWorkspaces(h.root))(
            StageContext(task_id=task.id, run_id=run.id)
        )
