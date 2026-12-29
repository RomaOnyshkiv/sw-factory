"""The git wrapper and workspace providers on real repositories (edge cases; the flows are in
test_local_delivery)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from fab.domain.models import Destination, Run, Source, Task
from fab.engine import workspace as workspace_mod
from fab.engine.nodes.deliver import _message, _title
from fab.engine.workspace import (
    LocalWorkspaces,
    ScratchWorkspaces,
    WorkspaceError,
    branch_for,
    run_dir,
)
from fab.integrations.git import Git, GitError

pytestmark = pytest.mark.integration

GIT = shutil.which("git") or "git"


def sh(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - test helper, fixed argv
        [GIT, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = (tmp_path / "repo").resolve()
    path.mkdir()
    sh(path, "init", "-q", "--initial-branch=main")
    (path / "a.txt").write_text("a\n")
    sh(path, "add", "-A")
    sh(path, "-c", "user.email=d@x", "-c", "user.name=D", "commit", "-q", "-m", "one")
    return path


def task_for(dest: Path, source: Source | None = None) -> Task:
    return Task.new(
        source=source or Source.prompt("Add a thing"),
        destination=Destination.local(str(dest)),
        owner="roma",
    )


# --- Git ----------------------------------------------------------------------------------------


async def test_snapshot_and_changed_files_ignore_noise_and_leave_the_index_alone(
    repo: Path,
) -> None:
    g = Git()
    before = await g.snapshot(repo)
    (repo / "a.txt").write_text("changed\n")
    (repo / "new.py").write_text("x = 1\n")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "new.cpython-313.pyc").write_bytes(b"\0")
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "site.py").write_text("")

    assert await g.changed_files(repo, before) == ["a.txt", "new.py"]
    assert sh(repo, "diff", "--cached", "--name-only") == ""  # real index untouched
    assert "+changed" in await g.patch(repo, "HEAD")


async def test_a_stacks_build_outputs_are_neither_changes_nor_committed(repo: Path) -> None:
    g = Git()
    noise = ("build/**", "sdkconfig.old")
    before = await g.snapshot(repo, noise=noise)
    (repo / "main.c").write_text("int main(void) { return 0; }\n")
    (repo / "build" / "bootloader").mkdir(parents=True)
    (repo / "build" / "app.bin").write_bytes(b"\xe9firmware")
    (repo / "build" / "bootloader" / "bootloader.bin").write_bytes(b"\xe9")
    (repo / "sdkconfig.old").write_text("CONFIG_X=y\n")

    assert await g.changed_files(repo, before, noise=noise) == ["main.c"]
    assert "build/app.bin" in await g.changed_files(repo, before)  # without the stack's noise

    sha = await g.commit_all(repo, "add main", noise=noise)
    assert sha is not None
    assert sh(repo, "ls-tree", "-r", "--name-only", "HEAD").split() == ["a.txt", "main.c"]


async def test_stack_noise_the_project_already_ignores_is_not_an_error(repo: Path) -> None:
    """Regression (real esp32-idf run): git refuses an exclude pathspec naming an ignored path."""
    g = Git()
    noise = ("build/**", "sdkconfig.old", "target/**")  # target/ neither ignored nor present
    (repo / ".gitignore").write_text("build/\nsdkconfig.old\n")
    (repo / "build").mkdir()
    (repo / "build" / "app.bin").write_bytes(b"\xe9firmware")
    (repo / "sdkconfig.old").write_text("CONFIG_X=y\n")
    before = await g.snapshot(repo, noise=noise)
    (repo / "main.c").write_text("int main(void) { return 0; }\n")
    (repo / "target").mkdir()
    (repo / "target" / "out.o").write_bytes(b"\0")

    assert await g.changed_files(repo, before, noise=noise) == ["main.c"]
    assert await g.commit_all(repo, "add main", noise=noise) is not None
    assert sh(repo, "ls-tree", "-r", "--name-only", "HEAD").split() == [
        ".gitignore", "a.txt", "main.c",
    ]  # fmt: skip


async def test_commit_all_skips_empty_commits_and_uses_a_fallback_identity(
    tmp_path: Path,
) -> None:
    g = Git()
    path = tmp_path / "fresh"
    path.mkdir()
    await g.init(path)
    sh(path, "config", "user.email", "")  # no identity in this repository
    assert await g.commit_all(path, "nothing") is None
    sha = await g.commit_all(path, "baseline", allow_empty=True)
    assert sha is not None and await g.head(path) == sha
    assert sh(path, "log", "-1", "--format=%an <%ae>") == "fab <fab@localhost>"


async def test_failures_and_timeouts_raise_git_error(repo: Path) -> None:
    with pytest.raises(GitError, match=r"git rev-parse --verify nope failed \(128\)"):
        await Git().run(repo, "rev-parse", "--verify", "nope")
    slow = Git(binary=str(_sleeper(repo.parent)), timeout_s=0.2)
    with pytest.raises(GitError, match="timed out after 0.2s"):
        await slow.run(repo, "status")


def _sleeper(root: Path) -> Path:
    script = root / "slow-git"
    script.write_text("#!/bin/sh\nsleep 5\n")
    script.chmod(0o755)
    return script


async def test_toplevel_outside_a_repository_is_none(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert await Git().toplevel(plain) is None


# --- workspaces ---------------------------------------------------------------------------------


def test_branch_names_fall_back_when_the_title_has_no_words() -> None:
    task = task_for(Path("/srv/app"))
    assert branch_for(task, "Add CSV export") == "feature/add_csv_export"
    assert branch_for(task, "!!!") == "feature/add_thing"  # the short name, without stopwords
    nameless = task.model_copy(update={"short_name": "???"})
    assert branch_for(nameless, "!!!") == f"feature/fab_{task.id.lower()}"
    jira = task_for(Path("/srv/app"), Source.jira("ABC-12"))
    assert branch_for(jira, "ABC-12 Add user login") == "feature/ABC-12-add_user_login"


def test_a_given_summary_names_the_branch() -> None:
    task = Task.new(
        source=Source.prompt("ESP-IDF app for a classic ESP32 devkit: blink GPIO2"),
        destination=Destination.local("/srv/fw"),
        owner="roma",
        summary="esp32 blink with hil test",
    )
    assert branch_for(task, "ESP-IDF app for a classic ESP32 devkit") == (
        "feature/esp32_blink_with_hil_test"
    )
    assert task_for(Path("/srv/app")).summary is None  # no --summary: the title names it


async def test_branch_suffixes_run_out(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace_mod, "MAX_BRANCH_SUFFIX", 2)
    for name in ("feature/add_a_thing", "feature/add_a_thing_2"):
        sh(repo, "branch", name)
    task = task_for(repo)
    run = Run.new(task_id=task.id, attempt_no=1)

    with pytest.raises(WorkspaceError, match="all its numbered variants already exist"):
        await LocalWorkspaces(tmp_path / "ws").prepare(task, run, title="Add a thing")


async def test_worktree_failure_and_release_twice(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "ws"
    task = task_for(repo)
    run = Run.new(task_id=task.id, attempt_no=1)
    blocked = run_dir(root, task.id, run.id)
    blocked.mkdir(parents=True)
    (blocked / "junk").write_text("x")  # not empty: git refuses to put a worktree here

    provider = LocalWorkspaces(root)
    with pytest.raises(WorkspaceError, match="cannot create the worktree"):
        await provider.prepare(task, run, title="Add a thing")
    assert sh(repo, "branch", "--list", "feature/*") == ""  # no branch left behind
    shutil.rmtree(blocked)

    ws = await provider.prepare(task, run, title="Add a thing")
    assert ws.branch == "feature/add_a_thing"
    task = task.model_copy(update={"branch": ws.branch})
    run = run.model_copy(update={"base_commit": ws.base_commit, "workspace_path": ws.path})
    assert await provider.release(task, run, delivered=False) is None  # no work: no patch
    assert await provider.release(task, run, delivered=False) is None  # already released
    assert sh(repo, "branch", "--list", "feature/*") == ""


async def test_scratch_workspace_is_a_repository_once(tmp_path: Path) -> None:
    provider = ScratchWorkspaces(tmp_path / "ws")
    task = task_for(Path("/srv/app"))
    run = Run.new(task_id=task.id, attempt_no=1)
    first = await provider.prepare(task, run, title="x")
    again = await provider.prepare(task, run, title="x")
    assert first.path == again.path
    assert sh(first.path, "log", "--format=%s") == "baseline"
    assert await provider.release(task, run, delivered=False) is None


async def test_commit_message_variants(tmp_path: Path) -> None:
    jira = task_for(tmp_path, Source.jira("ABC-7"))
    run = Run.new(task_id=jira.id, attempt_no=1)
    assert _message(await _title(jira, tmp_path), jira, run).startswith("ABC-7\n")
    (tmp_path / ".fab").mkdir()
    (tmp_path / ".fab" / "requirements.md").write_text("# " + "word " * 30 + "\n")
    long = _message(await _title(jira, tmp_path), jira, run).splitlines()[0]
    assert long.startswith("ABC-7: word word") and long.endswith("…") and len(long) == 72


async def test_container_modes_confine_local_destinations(repo: Path, tmp_path: Path) -> None:
    task = task_for(repo)
    run = Run.new(task_id=task.id, attempt_no=1)
    with pytest.raises(WorkspaceError, match="need FAB_PROJECTS_DIR"):
        await LocalWorkspaces(tmp_path / "ws", confined=True).prepare(task, run, title="x")
    elsewhere = LocalWorkspaces(tmp_path / "ws", confined=True, confine_to=tmp_path / "projects")
    with pytest.raises(WorkspaceError, match="is not inside FAB_PROJECTS_DIR"):
        await elsewhere.prepare(task, run, title="x")
    sneaky = task.model_copy(
        update={"destination": task.destination.model_copy(
            update={"value": str(tmp_path / "projects" / ".." / repo.name)}
        )}
    )  # fmt: skip
    with pytest.raises(WorkspaceError, match="is not inside FAB_PROJECTS_DIR"):
        await elsewhere.prepare(sneaky, run, title="x")
    assert not (tmp_path / "ws").exists()  # refused before anything was created
    inside = LocalWorkspaces(tmp_path / "ws", confined=True, confine_to=repo.parent)
    ws = await inside.prepare(task, run, title="Add a thing")
    assert ws.path.is_dir()
