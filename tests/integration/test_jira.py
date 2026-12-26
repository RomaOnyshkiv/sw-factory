"""T20: Jira source (fetch + ADF → markdown) and write-back (comments, transitions), SC-3.

The Jira REST API is mocked with respx; the end-to-end runs use the fake goose, real git and,
for the repository destination, the bare-repo GitHub stand-in from ``test_github``.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from langgraph.checkpoint.mongodb import MongoDBSaver
from pydantic import SecretStr
from pymongo.asynchronous.database import AsyncDatabase

from fab.config import Settings
from fab.db.repos import Repos
from fab.domain.models import Destination, Source, Status, Task
from fab.engine.checkpointer import create_checkpointer
from fab.engine.checks import LocalCheckRunner
from fab.engine.graph import Engine
from fab.engine.stages import GooseStages
from fab.engine.workspace import DestinationWorkspaces, LocalWorkspaces, RepoWorkspaces
from fab.goose.executor import LocalGooseExecutor
from fab.integrations.jira import (
    JiraClient,
    JiraError,
    JiraWriteBack,
    issue_from_json,
    text_to_adf,
    to_markdown,
)
from fab.integrations.sources import SourceError, SourceLoader
from fab.logging import Redactor
from fab.notify.notifier import Notifier
from fab.runtime import build_jira
from fab.stacks.registry import Registry
from tests.fixtures.goose import FakeGoose, make_fake_goose
from tests.integration.test_github import API, PR, mock_repo, provider
from tests.integration.test_local_delivery import files_in, make_repo
from tests.integration.test_verify_fix import ToyProfile, build_turn, plan_turn, toolchain_ok

pytestmark = pytest.mark.integration

Db = AsyncDatabase[dict[str, object]]
JIRA = "https://acme.atlassian.test"
REST = f"{JIRA}/rest/api/3"
TOKEN = "jira-token-0123456789"
KEY = "ABC-123"


def client() -> JiraClient:
    return JiraClient(JIRA, "dev@example.com", SecretStr(TOKEN))


def doc(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(content)}


def p(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(content)}


def t(text: str, *marks: str, href: str | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    m = [{"type": k} for k in marks]
    if href:
        m.append({"type": "link", "attrs": {"href": href}})
    if m:
        node["marks"] = m
    return node


def item(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "listItem", "content": list(content)}


ISSUE: dict[str, Any] = {
    "key": KEY,
    "names": {"summary": "Summary", "customfield_10042": "Acceptance Criteria"},
    "fields": {
        "summary": "Add user login",
        "status": {"name": "To Do"},
        "description": doc(
            {"type": "heading", "attrs": {"level": 2}, "content": [t("Context")]},
            p(t("Users "), t("must", "strong"), t(" log in via "), t("SSO", href="https://sso.x")),
            {
                "type": "bulletList",
                "content": [
                    item(p(t("email"))),
                    item(
                        p(t("password")),
                        {"type": "bulletList", "content": [item(p(t("hashed", "code")))]},
                    ),
                ],
            },
            {"type": "codeBlock", "attrs": {"language": "py"}, "content": [t("login()")]},
            {
                "type": "table",
                "content": [
                    {
                        "type": "tableRow",
                        "content": [
                            {"type": "tableHeader", "content": [p(t("Field"))]},
                            {"type": "tableHeader", "content": [p(t("Rule"))]},
                        ],
                    },
                    {
                        "type": "tableRow",
                        "content": [
                            {"type": "tableCell", "content": [p(t("email"))]},
                            {"type": "tableCell", "content": [p(t("a|b"))]},
                        ],
                    },
                ],
            },
            p(
                {"type": "mention", "attrs": {"text": "@Dana"}},
                t(" please review"),
                {"type": "hardBreak"},
                t("thanks"),
            ),
            {"type": "mediaSingle", "content": [{"type": "media", "attrs": {}}]},
        ),
        "customfield_10042": doc(
            {
                "type": "orderedList",
                "content": [item(p(t("Login works"))), item(p(t("Logout works")))],
            }
        ),
        "comment": {
            "comments": [
                {
                    "author": {"displayName": "Dana"},
                    "created": "2026-12-20T10:00:00.000+0000",
                    "body": doc(p(t("Use OAuth, not SAML"))),
                }
            ]
        },
    },
}


# --- ADF → markdown ---------------------------------------------------------------------------


def test_issue_becomes_markdown_with_description_acceptance_and_comments() -> None:
    issue = issue_from_json(KEY, ISSUE)
    assert issue.key == KEY and issue.title == "Add user login"
    md = issue.markdown
    assert md.startswith(
        "## Description\n\n#### Context\n\nUsers **must** log in via [SSO](https://sso.x)"
    )
    assert "- email\n- password\n  - `hashed`" in md
    assert "```py\nlogin()\n```" in md
    assert "| Field | Rule |\n|---|---|\n| email | a\\|b |" in md
    assert "@Dana please review\nthanks" in md and "[attachment]" in md
    assert "## Acceptance criteria\n\n1. Login works\n2. Logout works" in md
    assert "## Comments\n\n**Dana** (2026-12-20):\n\nUse OAuth, not SAML" in md


def test_other_field_shapes() -> None:
    assert to_markdown(None) == ""
    assert to_markdown("  h1. Server wiki text  ") == "h1. Server wiki text"
    assert to_markdown({"value": "Gold"}) == "Gold"
    assert to_markdown(["a", {"value": "b"}]) == "- a\n- b"
    assert to_markdown(
        doc(
            {"type": "blockquote", "content": [p(t("quoted"))]},
            {"type": "rule"},
            {
                "type": "taskList",
                "content": [
                    {"type": "taskItem", "attrs": {"state": "DONE"}, "content": [t("done")]},
                    {"type": "taskItem", "attrs": {"state": "TODO"}, "content": [t("todo")]},
                ],
            },
            p(
                {"type": "status", "attrs": {"text": "WIP"}},
                t(" "),
                {"type": "inlineCard", "attrs": {"url": "https://x.y/z"}},
                {"type": "emoji", "attrs": {"shortName": ":smile:"}},
                t("old", "strike"),
                t("it", "em"),
            ),
        )
    ) == ("> quoted\n\n---\n\n- [x] done\n- [ ] todo\n\n[WIP] https://x.y/z:smile:~~old~~*it*")
    bare = issue_from_json(KEY, {"key": KEY, "fields": {"summary": "Only a title"}})
    assert bare.markdown == "" and bare.title == "Only a title"


def test_comment_text_becomes_adf_with_links() -> None:
    adf = text_to_adf("fab: pull request opened: https://github.com/a/b/pull/1.\nline 2\n\nnext")
    first, second = adf["content"]
    texts = first["content"]
    assert texts[1] == {
        "type": "text",
        "text": "https://github.com/a/b/pull/1",
        "marks": [{"type": "link", "attrs": {"href": "https://github.com/a/b/pull/1"}}],
    }
    assert texts[2] == {"type": "text", "text": "."}
    assert {"type": "hardBreak"} in texts
    assert second == {"type": "paragraph", "content": [{"type": "text", "text": "next"}]}


# --- client -----------------------------------------------------------------------------------


@respx.mock
async def test_fetch_issue_with_basic_auth() -> None:
    route = respx.get(f"{REST}/issue/{KEY}").mock(return_value=httpx.Response(200, json=ISSUE))
    issue = await client().fetch_issue(KEY)
    assert issue.title == "Add user login"
    request = route.calls.last.request
    expected = base64.b64encode(f"dev@example.com:{TOKEN}".encode()).decode()
    assert request.headers["authorization"] == f"Basic {expected}"
    assert request.url.params["expand"] == "names"


@pytest.mark.parametrize(
    ("response", "words"),
    [
        (httpx.Response(401), "rejected JIRA_EMAIL/JIRA_API_TOKEN (401)"),
        (
            httpx.Response(404, json={"errorMessages": ["Issue does not exist"]}),
            "Issue does not exist (404); check the key",
        ),
        (httpx.Response(500, text="<html>"), "(500)"),
    ],
)
@respx.mock
async def test_fetch_errors_are_source_errors_without_the_token(
    response: httpx.Response, words: str
) -> None:
    respx.get(f"{REST}/issue/{KEY}").mock(return_value=response)
    with pytest.raises(SourceError) as err:
        await client().fetch_issue(KEY)
    assert str(err.value).startswith(f"cannot load Jira ticket {KEY}: ") and words in str(err.value)
    assert TOKEN not in str(err.value)


@respx.mock
async def test_unreachable_jira() -> None:
    respx.get(f"{REST}/issue/{KEY}").mock(side_effect=httpx.ConnectError(TOKEN))
    with pytest.raises(SourceError, match="not reachable") as err:
        await client().fetch_issue(KEY)
    assert TOKEN not in str(err.value)


@respx.mock
async def test_comment_posts_adf() -> None:
    route = respx.post(f"{REST}/issue/{KEY}/comment").mock(return_value=httpx.Response(201))
    await client().comment(KEY, "hello")
    assert json.loads(route.calls.last.request.content) == {"body": text_to_adf("hello")}


def mock_transitions(
    router: respx.MockRouter, current: str = "To Do"
) -> tuple[respx.Route, respx.Route]:
    router.get(f"{REST}/issue/{KEY}", params={"fields": "status"}).mock(
        return_value=httpx.Response(200, json={"fields": {"status": {"name": current}}})
    )
    router.get(f"{REST}/issue/{KEY}/transitions").mock(
        return_value=httpx.Response(
            200,
            json={
                "transitions": [
                    {"id": "11", "name": "Start work", "to": {"name": "In Progress"}},
                    {"id": "21", "name": "Review", "to": {"name": "In Review"}},
                ]
            },
        )
    )
    moved = router.post(f"{REST}/issue/{KEY}/transitions").mock(return_value=httpx.Response(204))
    comments = router.post(f"{REST}/issue/{KEY}/comment").mock(return_value=httpx.Response(201))
    return moved, comments


@respx.mock
async def test_move_to_finds_the_transition_by_target_or_name() -> None:
    moved, _ = mock_transitions(respx.mock)
    assert await client().move_to(KEY, "in progress") is True
    assert json.loads(moved.calls.last.request.content) == {"transition": {"id": "11"}}
    assert await client().move_to(KEY, "Review") is True
    assert json.loads(moved.calls.last.request.content) == {"transition": {"id": "21"}}
    with pytest.raises(JiraError, match="cannot move from To Do to 'Done'; possible: In Progress"):
        await client().move_to(KEY, "Done")


@respx.mock
async def test_move_to_the_current_status_does_nothing() -> None:
    moved, _ = mock_transitions(respx.mock, current="In Progress")
    assert await client().move_to(KEY, "In Progress") is False
    assert moved.call_count == 0


def test_runtime_builds_jira_only_when_configured(tmp_path: Path) -> None:
    assert build_jira(Settings(workspace_root=tmp_path)) is None
    full = Settings(
        workspace_root=tmp_path,
        JIRA_BASE_URL=JIRA + "/",
        JIRA_EMAIL="dev@example.com",
        JIRA_API_TOKEN=TOKEN,
    )
    jira = build_jira(full)
    assert isinstance(jira, JiraClient) and jira.base_url == JIRA


# --- end to end (SC-3) ------------------------------------------------------------------------


@pytest.fixture
def checkpointer(mongo_url: str, db: Db) -> Iterator[MongoDBSaver]:
    saver = create_checkpointer(mongo_url, db_name=db.name)
    try:
        yield saver
    finally:
        saver.client.close()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    from tests.integration.test_local_delivery import git

    src = make_repo(tmp_path / "src", {"README.md": "# app\n"})
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(bare))
    return bare


@dataclass
class Harness:
    repos: Repos
    engine: Engine
    goose: FakeGoose
    notifier: Notifier

    async def run(self, destination: Destination) -> Task:
        task = Task.new(source=Source.jira(KEY), destination=destination, owner="roma")
        await self.repos.tasks.insert(task)
        out = await self.engine.start(task.id)
        if out.status is Status.AWAITING_APPROVAL:
            await self.engine.decide(task.id, approved=True, by="dana")
        await self.notifier.aclose()
        return await self.repos.tasks.get(task.id)


@pytest.fixture
def harness(db: Db, checkpointer: MongoDBSaver, tmp_path: Path, remote: Path) -> Harness:
    root = tmp_path / "workspaces"
    goose = make_fake_goose(tmp_path / "goose")
    goose.set_turns(plan_turn(), build_turn())
    repos = Repos(db)
    gh = provider(remote)
    jira = client()
    stages = GooseStages(
        repos,
        registry=Registry([ToyProfile()]),
        executor=LocalGooseExecutor(goose_bin=str(goose.bin), timeout_s=60, kill_grace_s=1),
        workspaces=DestinationWorkspaces(LocalWorkspaces(root), RepoWorkspaces(root, gh)),
        loader=SourceLoader(jira),
        max_fix_attempts=3,
        checks=LocalCheckRunner(default_timeout_s=120, kill_grace_s=1),
        toolchain_check=toolchain_ok,
        provider=gh,
    )
    notifier = Notifier(
        [
            JiraWriteBack(
                jira,
                repos,
                in_progress="In Progress",
                in_review="In Review",
                redact=Redactor([TOKEN]),
            )
        ]
    )
    repos.tasks.observers.append(notifier.observe)
    return Harness(repos, Engine(repos, checkpointer, stages, max_fix_attempts=3), goose, notifier)


def comments_sent(route: respx.Route) -> list[str]:
    def text(node: dict[str, Any]) -> str:
        if node.get("type") == "text":
            return str(node["text"])
        if node.get("type") == "hardBreak":
            return "\n"
        return "".join(text(c) for c in node.get("content", []))

    bodies = [json.loads(c.request.content)["body"] for c in route.calls]
    return ["\n\n".join(text(par) for par in b["content"]) for b in bodies]


@respx.mock
async def test_sc3_jira_ticket_to_pull_request(harness: Harness, remote: Path) -> None:
    respx.get(f"{REST}/issue/{KEY}", params={"expand": "names"}).mock(
        return_value=httpx.Response(200, json=ISSUE)
    )
    moved, comments = mock_transitions(respx.mock)
    mock_repo(respx.mock)
    respx.post(f"{API}/repos/acme/app/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": PR})
    )

    task = await harness.run(Destination.repo("https://github.com/acme/app"))

    assert task.status is Status.COMPLETED
    assert task.branch == "feature/ABC-123-add_user_login"
    assert "app.py" in files_in(remote, task.branch)
    plan_note, delivery_note = comments_sent(comments)
    assert plan_note.startswith("fab: plan approved by dana; building now")
    assert "Plan summary:" in plan_note and "planned" in plan_note
    assert "the run's workspace" in plan_note and "/workspaces/" not in plan_note
    assert delivery_note.startswith(f"fab: pull request opened: {PR}")
    assert f"Branch: {task.branch}. Checks passed: compile" in delivery_note
    assert [json.loads(c.request.content)["transition"]["id"] for c in moved.calls] == [
        "11",
        "21",
    ]  # In Progress at BUILD start, In Review at the PR


@respx.mock
async def test_local_delivery_comments_but_does_not_move_to_review(
    harness: Harness, tmp_path: Path
) -> None:
    respx.get(f"{REST}/issue/{KEY}", params={"expand": "names"}).mock(
        return_value=httpx.Response(200, json=ISSUE)
    )
    moved, comments = mock_transitions(respx.mock)
    dest = make_repo(tmp_path / "dest", {"lib.py": "X = 1\n"})

    task = await harness.run(Destination.local(str(dest.resolve())))

    assert task.status is Status.COMPLETED
    assert comments_sent(comments)[1].startswith(
        "fab: delivered on branch feature/ABC-123-add_user_login (local destination)."
    )
    assert [json.loads(c.request.content)["transition"]["id"] for c in moved.calls] == ["11"]


@respx.mock
async def test_jira_write_failures_never_fail_the_run(
    harness: Harness, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    respx.get(f"{REST}/issue/{KEY}", params={"expand": "names"}).mock(
        return_value=httpx.Response(200, json=ISSUE)
    )
    respx.get(f"{REST}/issue/{KEY}", params={"fields": "status"}).mock(
        return_value=httpx.Response(503)
    )
    respx.post(f"{REST}/issue/{KEY}/comment").mock(return_value=httpx.Response(403))
    dest = make_repo(tmp_path / "dest", {"lib.py": "X = 1\n"})

    with caplog.at_level(logging.WARNING, logger="fab.jira"):
        task = await harness.run(Destination.local(str(dest.resolve())))

    assert task.status is Status.COMPLETED
    assert "plan comment on ABC-123 failed" in caplog.text
    assert "moving ABC-123 to In Progress failed" in caplog.text
    assert "delivery comment on ABC-123 failed" in caplog.text
    assert TOKEN not in caplog.text


@respx.mock
async def test_a_missing_ticket_fails_at_plan(harness: Harness, tmp_path: Path) -> None:
    respx.get(f"{REST}/issue/{KEY}", params={"expand": "names"}).mock(
        return_value=httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
    )
    dest = make_repo(tmp_path / "dest", {"lib.py": "X = 1\n"})
    task = await harness.run(Destination.local(str(dest.resolve())))
    assert task.status is Status.FAILED
    run = await harness.repos.runs.get(task.current_run_id or "")
    assert (run.error or "").startswith("plan failed: cannot load Jira ticket ABC-123")
