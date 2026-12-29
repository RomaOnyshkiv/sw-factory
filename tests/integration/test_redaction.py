"""SPEC §8 "mask secrets": one configured secret pushed through every place fab writes text.

Each configured secret value (GitHub token, Jira token, API key, webhook URL, runner token,
MongoDB password) must come out as ``[REDACTED]`` in:

- the run log file and the console log;
- everything stored in MongoDB (check output, run errors, questions and plans, event payloads),
  which is what the API, CLI and TUI read back;
- the commit message, pull request title and body;
- Jira comments;
- webhook and desktop notification payloads;
- ``fab --config``.

The values are not shaped like known tokens, so only by-value masking can catch them: the test
proves the configured secrets reach the redactor everywhere, not just the regexes.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from pydantic import SecretStr

from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.enums import CheckKind, InteractionKind, Stage, StageOutcome, Status
from fab.domain.models import (
    Check,
    Destination,
    Event,
    Interaction,
    Run,
    Source,
    StageRecord,
    Task,
)
from fab.engine.nodes.deliver import DeliverStage
from fab.engine.results import StageContext
from fab.integrations.git import Git
from fab.integrations.git_provider import RepoRef
from fab.integrations.jira import JiraWriteBack
from fab.logging import MASK, Redactor, install, run_context, run_log_path
from fab.notify.notifier import Notifier, build_notifier
from tests.integration.test_api import Db

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 28, tzinfo=UTC)
SECRETS = {
    "github": "canary-github-7c1e9a",
    "jira": "canary-jira-58b2f0",
    "api_key": "canary-apikey-a13d77",
    "webhook": "https://hooks.example.test/canary-webhook-4e5d",
    "runner": "canary-runner-token-9f0c2b11",
    "mongo": "canary-mongo-pw-31aa",
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        github_token=SecretStr(SECRETS["github"]),
        jira_base_url="https://acme.atlassian.net",
        jira_email="dev@acme.test",
        jira_api_token=SecretStr(SECRETS["jira"]),
        api_keys={"alice": SecretStr(SECRETS["api_key"])},
        webhook_url=SecretStr(SECRETS["webhook"]),
        runner_token=SecretStr(SECRETS["runner"]),
        mongo_uri=SecretStr(f"mongodb://fab:{SECRETS['mongo']}@mongo:27017/fab"),
        workspace_root=tmp_path / "ws",
    )


def leak() -> str:
    """A line that carries every secret, the way an error message or a test's output might."""
    return "debug dump: " + " ".join(f"{k}={v}" for k, v in SECRETS.items())


def assert_clean(text: str, where: str) -> None:
    found = [name for name, value in SECRETS.items() if value in text]
    assert not found, f"{where} leaks {found}"
    assert MASK in text, f"{where}: nothing was masked, so the secrets never got there"


# --- logs ----------------------------------------------------------------------------------------


@pytest.fixture
def fab_logging(settings: Settings) -> Iterator[None]:
    install(settings, console_level=logging.INFO)
    yield
    logger = logging.getLogger("fab")
    for handler in [h for h in logger.handlers if getattr(h, "_fab_installed", False)]:
        logger.removeHandler(handler)


def test_run_log_and_console(settings: Settings, fab_logging: None) -> None:
    console = io.StringIO()
    for handler in logging.getLogger("fab").handlers:
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "_fab_installed", False):
            handler.setStream(console)

    with run_context("t_redact1", "r_redact1"):
        logging.getLogger("fab.goose").info("%s", leak())
        logging.getLogger("fab.checks").warning("check said: %s", leak())

    run_log = run_log_path(settings.workspace_root, "t_redact1", "r_redact1")
    assert_clean(run_log.read_text(), "run log")
    assert_clean(console.getvalue(), "console log")


# --- MongoDB (what the API, CLI and TUI read back) -----------------------------------------------


async def test_everything_stored_in_mongo(db: Db, settings: Settings) -> None:
    repos = Repos(db, Redactor.from_settings(settings))
    task = Task.new(
        source=Source.prompt("Add X"), destination=Destination.local("/srv/app"), owner="r"
    )
    await repos.tasks.insert(task)
    run = Run.new(task_id=task.id, attempt_no=1)
    await repos.runs.insert(run)

    await repos.runs.add_check(
        run.id,
        Check(name="unit", kind=CheckKind.UNIT, command=["pytest"], exit_code=1,
              ok_exit_codes=[0], duration_s=1.0, log_tail=leak()),
    )  # fmt: skip
    await repos.runs.update(run.id, error=f"delivery failed: {leak()}")
    await repos.interactions.insert(
        Interaction.new(task_id=task.id, run_id=run.id, kind=InteractionKind.CLARIFICATION,
                        stage=Stage.PLAN, questions=[leak()], context=leak())
    )  # fmt: skip
    await repos.events.insert(
        Event.new(task_id=task.id, type="goose_output", payload={"lines": [leak()], "n": 1})
    )

    stored = []
    for name in ("tasks", "runs", "interactions", "events"):
        stored += [str(doc) async for doc in db[name].find()]
    assert_clean("\n".join(stored), "MongoDB")


# --- delivery: commit, pull request --------------------------------------------------------------


class RecordingGit(Git):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    async def commit_all(
        self, cwd: Path, message: str, *, allow_empty: bool = False, noise: Any = ()
    ) -> str:
        self.messages.append(message)
        return "a" * 40


class RecordingGitHub:
    def __init__(self) -> None:
        self.prs: list[tuple[str, str]] = []

    async def default_branch(self, repo: RepoRef) -> str:
        return "main"

    async def push_branch(self, repo: RepoRef, workdir: Path, branch: str) -> None:
        return None

    async def open_pr(self, repo: RepoRef, *, branch: str, base: str, title: str, body: str) -> str:
        self.prs.append((title, body))
        return "https://github.com/acme/app/pull/1"


class KeepWorkspaces:
    async def release(self, task: Task, run: Run, *, delivered: bool) -> None:
        return None


async def test_commit_message_and_pull_request(db: Db, settings: Settings, tmp_path: Path) -> None:
    repos = Repos(db)  # patterns only: the delivery stage must mask the configured values itself
    workspace = tmp_path / "clone"
    (workspace / ".fab").mkdir(parents=True)
    (workspace / ".fab" / "requirements.md").write_text(f"# Rotate {SECRETS['github']}\n")
    (workspace / "SPEC.md").write_text(f"# Spec\n\n{leak()}\n")
    task = Task.new(source=Source.prompt("Rotate"), destination=Destination.repo("https://github.com/acme/app"),
                    owner="r").model_copy(update={"branch": "feature/rotate"})  # fmt: skip
    run = Run.new(task_id=task.id, attempt_no=1).model_copy(
        update={
            "workspace_path": PurePosixPath(workspace.as_posix()),
            "base_commit": "b" * 40,
            "stage_history": [
                StageRecord(
                    stage=Stage.VERIFY, outcome=StageOutcome.SUCCEEDED, started_at=T0, ended_at=T0
                )
            ],
        }  # fmt: skip
    )
    await repos.tasks.insert(task)
    await repos.runs.insert(run)
    git, github = RecordingGit(), RecordingGitHub()
    stage = DeliverStage(
        repos, KeepWorkspaces(), git, provider=github,  # type: ignore[arg-type]
        redact=Redactor.from_settings(settings),
    )  # fmt: skip

    await stage(StageContext(task_id=task.id, run_id=run.id))

    [message] = git.messages
    [(title, body)] = github.prs
    assert_clean(message, "commit message")
    assert_clean(title, "pull request title")
    assert_clean(body, "pull request body")


# --- notifications -------------------------------------------------------------------------------


class RecordingJira:
    def __init__(self) -> None:
        self.comments: list[str] = []

    async def comment(self, key: str, text: str) -> None:
        self.comments.append(text)

    async def move_to(self, key: str, status: str) -> bool:
        return True


async def test_jira_comment(db: Db, settings: Settings) -> None:
    repos = Repos(db)  # patterns only: the Jira sink must mask the configured values itself
    task = Task.new(
        source=Source.jira("ABC-1"), destination=Destination.local("/srv/app"), owner="r"
    )
    run = Run.new(task_id=task.id, attempt_no=1)
    task = task.model_copy(update={"current_run_id": run.id, "status": Status.BUILDING})
    await repos.tasks.insert(task)
    await repos.runs.insert(run)
    plan = Interaction.new(task_id=task.id, run_id=run.id, kind=InteractionKind.PLAN_APPROVAL,
                           stage=Stage.PLAN, context=f"Plan: {leak()}")  # fmt: skip
    await repos.interactions.insert(plan)
    await repos.interactions.answer(plan.id, "approve", by="roma")
    jira = RecordingJira()
    sink = JiraWriteBack(jira, repos, in_progress="In Progress", in_review="In Review",  # type: ignore[arg-type]
                    redact=Redactor.from_settings(settings))  # fmt: skip

    await sink.send(task, {"previous_status": Status.AWAITING_APPROVAL.value})

    [comment] = jira.comments
    assert_clean(comment, "Jira comment")


class RecordingSink:
    name = "recording"
    statuses = frozenset(Status)

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    async def send(self, task: Task, payload: dict[str, Any]) -> None:
        self.payloads.append(payload)


async def test_webhook_and_desktop_payloads(settings: Settings) -> None:
    sink = RecordingSink()
    notifier = Notifier([sink], redact=build_notifier(settings).redact)
    task = Task.new(
        source=Source.prompt("Add X"), destination=Destination.local("/srv/app"), owner="r"
    )
    task = task.model_copy(update={"status": Status.FAILED, "branch": f"feature/{leak()}"})

    notifier.observe(task, Status.BUILDING)
    await notifier.aclose()

    [payload] = sink.payloads
    assert_clean(str(payload), "notification payload")


# --- fab --config --------------------------------------------------------------------------------


def test_config_display(settings: Settings) -> None:
    shown = "\n".join(f"{k}={v}" for k, v in settings.display().items())
    found = [name for name, value in SECRETS.items() if value in shown]
    assert not found, f"fab --config leaks {found}"
