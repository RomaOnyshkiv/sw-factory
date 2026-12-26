"""T19: GitProvider + GitHubProvider, and delivery to a repository destination (SPEC US-5, SC-2).

The GitHub REST API is mocked with respx; ``git`` is real, with a temporary bare repository as
the remote (the provider's ``clone_url`` points at it).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx
import pytest
import respx
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import SecretStr
from pymongo.asynchronous.database import AsyncDatabase

from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.domain.models import Check, Destination, Run, Source, Stage, StageOutcome, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine, RunOutcome
from fab.engine.nodes.deliver import PR_BODY_MAX, DeliverStage, pr_body
from fab.engine.results import StageContext
from fab.engine.stages import GooseStages
from fab.engine.workspace import DestinationWorkspaces, LocalWorkspaces, RepoWorkspaces, run_dir
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.git import Git
from fab.integrations.git_provider import ProviderError, RepoRef, check_pushable
from fab.integrations.github import TOKEN_ENV, GitHubProvider
from fab.integrations.sources import SourceLoader
from fab.logging import Redactor
from fab.proc import child_env
from fab.runtime import build_provider
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.integration.test_local_delivery import files_in, git, make_repo
from tests.integration.test_verify_fix import ToyProfile, ask, build_turn, plan_turn, toolchain_ok

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
TOKEN = "ghp_" + "T" * 36
API = "https://api.github.test"
REPO = RepoRef("acme", "app")
URL = "https://github.com/acme/app"
BRANCH = "feature/add_an_add_function"
PR = "https://github.com/acme/app/pull/7"
GIT = shutil.which("git") or "git"


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """A bare repository with one commit on ``main``, standing in for github.com/acme/app."""
    src = make_repo(tmp_path / "src", {"README.md": "# app\n", "lib.py": "X = 1\n"})
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(bare))
    return bare


def provider(remote: Path) -> GitHubProvider:
    return GitHubProvider(SecretStr(TOKEN), api_url=API, clone_url=lambda _: str(remote))


def mock_repo(router: respx.MockRouter, *, taken: set[str] = frozenset()) -> None:  # type: ignore[assignment]
    router.get(f"{API}/repos/acme/app").mock(
        return_value=httpx.Response(200, json={"default_branch": "main"})
    )

    def ref(request: httpx.Request) -> httpx.Response:
        name = request.url.path.split("/git/ref/heads/", 1)[1]
        return httpx.Response(200 if name in taken else 404, json={})

    router.get(url__regex=rf"{API}/repos/acme/app/git/ref/heads/.+").mock(side_effect=ref)


# --- names and rules --------------------------------------------------------------------------


def test_repo_ref_from_a_normalised_destination() -> None:
    ref = RepoRef.from_url(Destination.repo("git@github.com:acme/app.git").value)
    assert ref == REPO and ref.slug == "acme/app"
    for bad in ["https://github.com/acme", "https://github.com/acme/../x", "/srv/app"]:
        with pytest.raises(ProviderError):
            RepoRef.from_url(bad)


@pytest.mark.parametrize(
    ("branch", "default", "words"),
    [
        ("main", "main", "default branch"),
        ("develop", "develop", "default branch"),
        ("master", "trunk", "default branch"),
        ("fix/x", "main", "only feature/"),
        ("feature/", "main", "only feature/"),
        ("feature/../main", "main", "only feature/"),
    ],
)
def test_only_feature_branches_are_pushable(branch: str, default: str, words: str) -> None:
    with pytest.raises(ProviderError, match=words):
        check_pushable(branch, default)
    check_pushable("feature/ok", "main")


# --- credentials ------------------------------------------------------------------------------


def credential(env: dict[str, str], cwd: Path, action: str, data: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed argv
        [GIT, "credential", action],
        cwd=cwd,
        env=env,
        input=data,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout


def test_the_token_reaches_git_only_through_the_credential_helper(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = home / "stored-credentials"
    # the user's own helper would store whatever git gets: ours must switch it off
    (home / ".gitconfig").write_text(f"[credential]\n\thelper = store --file={store}\n")
    p = GitHubProvider(SecretStr(TOKEN))
    extra = p.git_env()
    assert [k for k, v in extra.items() if TOKEN in v] == [TOKEN_ENV]  # not in the helper config
    env = child_env(os.environ) | {"HOME": str(home), "GIT_TERMINAL_PROMPT": "0"} | extra

    out = credential(env, tmp_path, "fill", "protocol=https\nhost=github.com\n\n")
    assert f"password={TOKEN}" in out and "username=x-access-token" in out
    credential(env, tmp_path, "approve", out)
    assert not store.exists() or TOKEN not in store.read_text()

    other = credential(env, tmp_path, "fill", "protocol=https\nhost=evil.example\n\n")
    assert TOKEN not in other  # the helper is scoped to github.com


# --- REST -------------------------------------------------------------------------------------


@respx.mock
async def test_api_calls_carry_the_token_and_the_api_version() -> None:
    route = respx.get(f"{API}/repos/acme/app").mock(
        return_value=httpx.Response(200, json={"default_branch": "trunk"})
    )
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    assert await p.default_branch(REPO) == "trunk"
    headers = route.calls.last.request.headers
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["accept"] == "application/vnd.github+json"


@respx.mock
async def test_branch_exists_asks_for_the_ref() -> None:
    mock_repo(respx.mock, taken={"feature/x"})
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    assert await p.branch_exists(REPO, "feature/x") is True
    assert await p.branch_exists(REPO, "feature/y") is False


@respx.mock
async def test_open_pr_posts_and_returns_the_url() -> None:
    route = respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": PR, "number": 7})
    )
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    url = await p.open_pr(REPO, branch="feature/x", base="main", title="T", body="B")
    assert url == PR
    assert json.loads(route.calls.last.request.content) == {
        "title": "T",
        "head": "feature/x",
        "base": "main",
        "body": "B",
    }
    with pytest.raises(ProviderError, match="default branch"):
        await p.open_pr(REPO, branch="main", base="main", title="T", body="B")


@respx.mock
async def test_open_pr_finds_the_one_already_open() -> None:
    respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(
            422,
            json={
                "message": "Validation Failed",
                "errors": [{"message": "A pull request already exists for acme:feature/x."}],
            },
        )
    )
    listed = respx.get(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(200, json=[{"html_url": PR}])
    )
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    assert await p.open_pr(REPO, branch="feature/x", base="main", title="T", body="B") == PR
    assert listed.calls.last.request.url.params["head"] == "acme:feature/x"


@pytest.mark.parametrize(
    ("response", "words"),
    [
        (httpx.Response(401, json={"message": "Bad credentials"}), "rejected GITHUB_TOKEN (401)"),
        (httpx.Response(404, json={"message": "Not Found"}), "Not Found (404); check that"),
        (httpx.Response(403, text="<html>"), "(403); check that"),
        (
            httpx.Response(
                422, json={"message": "Validation Failed", "errors": [{"message": "No commits"}]}
            ),
            "Validation Failed; No commits (422)",
        ),
    ],
)
@respx.mock
async def test_api_errors_are_plain_and_never_show_the_token(
    response: httpx.Response, words: str
) -> None:
    respx.post(f"{API}/repos/acme/app/pulls").mock(return_value=response)
    respx.get(f"{API}/repos/acme/app/pulls").mock(return_value=httpx.Response(200, json=[]))
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    with pytest.raises(ProviderError) as err:
        await p.open_pr(REPO, branch="feature/x", base="main", title="T", body="B")
    assert words in str(err.value) and TOKEN not in str(err.value)


@respx.mock
async def test_unreachable_github() -> None:
    respx.get(f"{API}/repos/acme/app").mock(side_effect=httpx.ConnectError(f"no {TOKEN}"))
    p = GitHubProvider(SecretStr(TOKEN), api_url=API)
    with pytest.raises(ProviderError, match="not reachable") as err:
        await p.default_branch(REPO)
    assert TOKEN not in str(err.value)


# --- clone and push ---------------------------------------------------------------------------


@respx.mock
async def test_clone_then_push_a_feature_branch_without_force(remote: Path, tmp_path: Path) -> None:
    mock_repo(respx.mock)
    p, g = provider(remote), Git()
    work = tmp_path / "ws" / "clone"
    work.parent.mkdir()
    await p.clone(REPO, work)
    assert (work / "lib.py").is_file()
    assert git(work, "config", "--get", "remote.origin.url") == str(remote)  # no token in it
    assert TOKEN not in (work / ".git" / "config").read_text()

    await g.switch_create(work, "feature/x")
    (work / "new.py").write_text("Y = 2\n")
    await g.commit_all(work, "add new")
    await p.push_branch(REPO, work, "feature/x")
    assert "new.py" in files_in(remote, "feature/x")

    # diverges from the pushed branch (CI runners have no git identity: give one)
    git(
        work,
        "-c",
        "user.name=Dev",
        "-c",
        "user.email=dev@example.com",
        "commit",
        "-q",
        "--amend",
        "-m",
        "rewritten",
    )
    with pytest.raises(ProviderError, match="cannot push feature/x"):
        await p.push_branch(REPO, work, "feature/x")
    assert git(remote, "log", "-1", "--format=%s", "feature/x") == "add new"

    with pytest.raises(ProviderError, match="default branch"):
        await p.push_branch(REPO, work, "main")


async def test_cloning_a_missing_repository_fails_plainly(tmp_path: Path) -> None:
    p = provider(tmp_path / "nope.git")
    with pytest.raises(ProviderError, match="cannot clone acme/app"):
        await p.clone(REPO, tmp_path / "clone")


# --- PR body ----------------------------------------------------------------------------------


async def test_pr_body_has_checks_spec_and_plan_within_the_limit(tmp_path: Path) -> None:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "SPEC.md").write_text("# Spec\n\n" + "s" * 100_000)
    (tmp_path / "tasks" / "plan.md").write_text("# Plan\n\nstep 1\n")
    task = Task.new(source=Source.prompt("Add X"), destination=Destination.repo(URL), owner="roma")
    run = Run.new(task_id=task.id, attempt_no=1).model_copy(
        update={
            "checks": [
                Check(name="unit", kind=CheckKind.UNIT, command=["x"], exit_code=1, duration_s=1),
                Check(name="unit", kind=CheckKind.UNIT, command=["x"], exit_code=0, duration_s=2),
            ]
        }
    )
    body = await pr_body(task, run, tmp_path, "Add X")
    assert len(body) <= PR_BODY_MAX
    assert "| unit | passed | 2.0s |" in body and "FAILED" not in body
    assert "<summary>Spec (SPEC.md)</summary>" in body and "cut here" in body
    assert f"Task `{task.id}`, run `{run.id}`" in body
    # the spec was cut to leave room for the plan
    assert "<summary>Plan (tasks/plan.md)</summary>" in body and "step 1" in body


# --- end to end (SC-2) ------------------------------------------------------------------------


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

    async def run(self, prompt: str = "Add an add() function") -> tuple[Task, RunOutcome]:
        task = Task.new(
            source=Source.prompt(prompt), destination=Destination.repo(URL), owner="roma"
        )
        await self.repos.tasks.insert(task)
        out = await self.engine.start(task.id)
        if out.status is Status.AWAITING_APPROVAL:
            out = await self.engine.decide(task.id, approved=True, by="roma")
        return await self.repos.tasks.get(task.id), out

    async def error(self, out: RunOutcome) -> str | None:
        return (await self.repos.runs.get(out.run_id)).error


@pytest.fixture
def harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path, remote: Path) -> Harness:
    root = tmp_path / "workspaces"
    goose = make_fake_goose(tmp_path / "goose")
    repos = Repos(db)
    gh = provider(remote)
    stages = GooseStages(
        repos,
        registry=Registry([ToyProfile()]),
        executor=LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1),
        workspaces=DestinationWorkspaces(LocalWorkspaces(root), RepoWorkspaces(root, gh)),
        loader=SourceLoader(),
        max_fix_attempts=3,
        checks=LocalCheckRunner(default_timeout_s=120, kill_grace_s=1),
        toolchain_check=toolchain_ok,
        provider=gh,
        redact=Redactor([TOKEN]),
    )
    engine = Engine(repos, checkpointer, stages, max_fix_attempts=3)
    return Harness(db, engine, goose, root)


@respx.mock
async def test_sc2_repo_destination_pushes_the_branch_and_opens_a_pr(
    harness: Harness, remote: Path
) -> None:
    mock_repo(respx.mock)
    pulls = respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": PR})
    )
    main_before = git(remote, "rev-parse", "main")
    harness.goose.set_turns(plan_turn(), build_turn())

    task, out = await harness.run(f"Add an add() function\n\nnever leak {TOKEN}")

    assert out.status is Status.COMPLETED, await harness.error(out)
    assert task.branch == BRANCH and task.pr_url == PR
    # one commit on the pushed feature branch, on top of the untouched default branch
    assert git(remote, "rev-parse", "main") == main_before
    assert git(remote, "rev-parse", f"{BRANCH}~1") == main_before
    assert {"app.py", "SPEC.md", "tasks/plan.md", "lib.py"} <= files_in(remote, BRANCH)
    assert not any(p.startswith(".fab") for p in files_in(remote, BRANCH))

    sent = json.loads(pulls.calls.last.request.content)
    assert (sent["head"], sent["base"]) == (BRANCH, "main")
    assert sent["title"] == "Add an add() function"
    body = sent["body"]
    assert "| compile | passed |" in body and "# Spec" in body and "# Plan" in body
    assert TOKEN not in json.dumps(sent)

    assert not run_dir(harness.root, task.id, out.run_id).exists()  # the clone is gone


@respx.mock
async def test_a_branch_taken_on_the_remote_gets_a_suffix(harness: Harness, remote: Path) -> None:
    mock_repo(respx.mock, taken={BRANCH})
    respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": PR})
    )
    harness.goose.set_turns(plan_turn(), build_turn())

    task, out = await harness.run()

    assert out.status is Status.COMPLETED, await harness.error(out)
    assert task.branch == f"{BRANCH}_2"
    assert "app.py" in files_in(remote, f"{BRANCH}_2")


@respx.mock
async def test_a_failed_pr_fails_the_run_and_keeps_the_work(harness: Harness, remote: Path) -> None:
    mock_repo(respx.mock)
    respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(403, json={"message": "Resource not accessible"})
    )
    harness.goose.set_turns(plan_turn(), build_turn())

    task, out = await harness.run()

    assert out.status is Status.FAILED
    error = await harness.error(out) or ""
    assert "Resource not accessible (403)" in error and TOKEN not in error
    assert task.pr_url is None
    run = await harness.repos.runs.get(out.run_id)
    assert "+++ b/app.py" in Path(run.artifacts[0].path).read_text()
    assert not run_dir(harness.root, task.id, run.id).exists()
    # the pushed branch stays on the remote: fab never deletes remote branches
    assert "app.py" in files_in(remote, BRANCH)


async def test_an_unreachable_repository_fails_at_plan(harness: Harness, tmp_path: Path) -> None:
    shutil.rmtree(tmp_path / "remote.git")
    with respx.mock:
        mock_repo(respx.mock)
        task, out = await harness.run()
    assert out.status is Status.FAILED
    assert (await harness.error(out) or "").startswith("plan failed: cannot clone acme/app")


@respx.mock
async def test_a_resumed_run_reuses_its_clone(harness: Harness, remote: Path) -> None:
    mock_repo(respx.mock)
    respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": PR})
    )
    harness.goose.set_turns(ask("Floats too?"), plan_turn(), build_turn())
    task = Task.new(
        source=Source.prompt("Add an add() function"), destination=Destination.repo(URL), owner="r"
    )
    await harness.repos.tasks.insert(task)

    out = await harness.engine.start(task.id)
    assert out.status is Status.AWAITING_INPUT
    clone = run_dir(harness.root, task.id, out.run_id)
    marker = clone / ".fab" / "still-here"
    marker.write_text("x")
    out = await harness.engine.answer(task.id, "yes", by="roma")
    assert out.status is Status.AWAITING_APPROVAL, await harness.error(out)
    assert marker.exists()  # not cloned again
    out = await harness.engine.decide(task.id, approved=True, by="roma")
    assert out.status is Status.COMPLETED, await harness.error(out)
    assert (await harness.repos.tasks.get(task.id)).pr_url == PR


def test_runtime_builds_the_github_provider_from_the_token(tmp_path: Path) -> None:
    assert build_provider(Settings(workspace_root=tmp_path)) is None
    gh = build_provider(Settings(workspace_root=tmp_path, GITHUB_TOKEN=TOKEN))
    assert isinstance(gh, GitHubProvider)


async def test_pr_body_for_a_jira_task_with_two_huge_files(tmp_path: Path) -> None:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "SPEC.md").write_text("s" * 100_000)
    (tmp_path / "tasks" / "plan.md").write_text("p" * 100_000)
    task = Task.new(source=Source.jira("ABC-7"), destination=Destination.repo(URL), owner="roma")
    run = Run.new(task_id=task.id, attempt_no=1)
    body = await pr_body(task, run, tmp_path, "ABC-7: Add X")
    assert len(body) <= PR_BODY_MAX
    assert "Jira: ABC-7" in body and "No checks ran." in body
    assert body.count("cut here") == 2  # both shown, each cut to half the room


async def test_an_empty_remote_repository_is_refused(harness: Harness, tmp_path: Path) -> None:
    shutil.rmtree(tmp_path / "remote.git")
    git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(tmp_path / "remote.git"))
    with respx.mock:
        mock_repo(respx.mock)
        _, out = await harness.run()
    assert (
        await harness.error(out) == "plan failed: acme/app has no commits yet: push something first"
    )


@respx.mock
async def test_no_changes_means_nothing_is_pushed(
    harness: Harness, remote: Path, tmp_path: Path
) -> None:
    mock_repo(respx.mock)
    pulls = respx.post(f"{API}/repos/acme/app/pulls")
    gh = provider(remote)
    workspaces = RepoWorkspaces(harness.root, gh)
    task = Task.new(
        source=Source.prompt("Do nothing"), destination=Destination.repo(URL), owner="r"
    )
    run = Run.new(task_id=task.id, attempt_no=1)
    repos = harness.repos
    await repos.tasks.insert(task)
    await repos.runs.insert(run)
    ws = await workspaces.prepare(task, run, title="Do nothing")
    await repos.tasks.update(task.id, branch=ws.branch)
    await repos.runs.update(
        run.id,
        workspace_path=PurePosixPath(ws.path),
        base_commit=ws.base_commit,
    )
    await repos.runs.start_stage(run.id, Stage.VERIFY)
    await repos.runs.end_stage(run.id, Stage.VERIFY, StageOutcome.SUCCEEDED)

    done = await DeliverStage(repos, workspaces, provider=gh)(StageContext(task.id, run.id))

    assert done.summary.startswith("No changes to deliver: nothing was pushed")
    assert pulls.call_count == 0
    assert git(remote, "branch", "--list", "feature/*") == ""
    assert not ws.path.exists()
