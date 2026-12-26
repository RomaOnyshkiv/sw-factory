"""Jira as a requirement source and a place to report progress (SPEC US-1, US-5).

- :class:`JiraClient` talks to Jira Cloud's REST API v3 with ``JIRA_EMAIL`` + ``JIRA_API_TOKEN``
  (basic auth). It fetches an issue as markdown (summary, description, acceptance criteria and
  the latest comments, converted from Atlassian Document Format), adds comments and moves an
  issue to a status by name.
- :class:`JiraWriteBack` is a notification sink: when a Jira task's plan is approved and BUILD
  starts it comments the plan summary and moves the ticket to ``JIRA_STATUS_IN_PROGRESS``; when
  the task completes it comments where the work is and, for a pull request, moves the ticket to
  ``JIRA_STATUS_IN_REVIEW``. A failed Jira call is logged and never fails the run.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from fab import __version__
from fab.db.repos import Repos
from fab.domain.enums import DestinationType, InteractionKind, Status
from fab.domain.models import Task
from fab.integrations.sources import JiraIssue, SourceError

log = logging.getLogger("fab.jira")

TIMEOUT_S = 30.0
MAX_COMMENTS = 20
COMMENT_MAX_CHARS = 30_000
SUMMARY_MAX_CHARS = 3_000
_ACCEPTANCE = re.compile(r"acceptance\s*criteria", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>()]+[^\s<>().,;:!?'\"]")


class JiraError(Exception):
    """A Jira call failed. The message is safe to show and never carries the token."""


# --- client ---------------------------------------------------------------------------------------


class JiraClient:
    def __init__(
        self,
        base_url: str,
        email: str,
        token: SecretStr,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._auth = httpx.BasicAuth(email, token.get_secret_value())
        self._transport = transport

    async def fetch_issue(self, key: str) -> JiraIssue:
        """SPEC US-1: the ticket as markdown. Raises :class:`SourceError` for the user."""
        try:
            data = await self._request(
                "GET", f"/issue/{_key(key)}", params={"expand": "names"}, what=f"read {key}"
            )
        except JiraError as exc:
            raise SourceError(f"cannot load Jira ticket {key}: {exc}") from None
        return issue_from_json(key, data)

    async def comment(self, key: str, text: str) -> None:
        body = {"body": text_to_adf(text[:COMMENT_MAX_CHARS])}
        await self._request(
            "POST", f"/issue/{_key(key)}/comment", json=body, what=f"comment on {key}"
        )

    async def move_to(self, key: str, status: str) -> bool:
        """Move ``key`` to the status named ``status`` (case ignored); False if it already is."""
        issue = await self._request(
            "GET", f"/issue/{_key(key)}", params={"fields": "status"}, what=f"read {key}"
        )
        current = str(((issue.get("fields") or {}).get("status") or {}).get("name") or "")
        if current.casefold() == status.casefold():
            return False
        data = await self._request(
            "GET", f"/issue/{_key(key)}/transitions", what=f"list transitions of {key}"
        )
        transitions = data.get("transitions") or []
        for t in transitions:
            to = str((t.get("to") or {}).get("name") or "")
            if status.casefold() in {to.casefold(), str(t.get("name") or "").casefold()}:
                await self._request(
                    "POST",
                    f"/issue/{_key(key)}/transitions",
                    json={"transition": {"id": str(t["id"])}},
                    what=f"move {key} to {status}",
                )
                return True
        names = sorted({str((t.get("to") or {}).get("name") or "") for t in transitions} - {""})
        raise JiraError(
            f"{key} cannot move from {current or '?'} to {status!r}; "
            f"possible: {', '.join(names) or 'none'}"
        )

    async def _request(self, method: str, path: str, *, what: str, **kw: Any) -> Any:
        headers = {"Accept": "application/json", "User-Agent": f"fab/{__version__}"}
        try:
            async with httpx.AsyncClient(
                base_url=f"{self.base_url}/rest/api/3",
                auth=self._auth,
                headers=headers,
                timeout=TIMEOUT_S,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = await client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise JiraError(f"Jira is not reachable ({type(exc).__name__})") from None
        if response.is_success:
            return response.json() if response.content else {}
        code = response.status_code
        if code == 401:
            raise JiraError(f"cannot {what}: Jira rejected JIRA_EMAIL/JIRA_API_TOKEN (401)")
        if code in (403, 404):
            raise JiraError(
                f"cannot {what}: {_jira_message(response)} ({code}); check the key and that "
                "the Jira user can see the issue"
            )
        raise JiraError(f"cannot {what}: {_jira_message(response)} ({code})")


def _key(key: str) -> str:
    return quote(key, safe="")


def _jira_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.reason_phrase or "error"
    if not isinstance(data, dict):
        return "error"
    messages = [str(m) for m in data.get("errorMessages") or []]
    messages += [f"{k}: {v}" for k, v in (data.get("errors") or {}).items()]
    return "; ".join(messages)[:300] or "error"


# --- issue → markdown -----------------------------------------------------------------------------


def issue_from_json(key: str, data: dict[str, Any]) -> JiraIssue:
    fields: dict[str, Any] = data.get("fields") or {}
    names: dict[str, str] = data.get("names") or {}
    title = str(fields.get("summary") or key).strip()
    parts: list[str] = []
    if description := to_markdown(fields.get("description")):
        parts += ["## Description", description]
    for field_id, name in names.items():
        if _ACCEPTANCE.search(name) and (text := to_markdown(fields.get(field_id))):
            parts += ["## Acceptance criteria", text]
            break
    comments = ((fields.get("comment") or {}).get("comments")) or []
    rendered = []
    for c in comments[-MAX_COMMENTS:]:
        if body := to_markdown(c.get("body")):
            who = (c.get("author") or {}).get("displayName") or "someone"
            when = str(c.get("created") or "")[:10]
            rendered.append(f"**{who}** ({when}):\n\n{body}")
    if rendered:
        parts += ["## Comments", "\n\n---\n\n".join(rendered)]
    return JiraIssue(key=str(data.get("key") or key), title=title, markdown="\n\n".join(parts))


def to_markdown(value: Any) -> str:
    """A Jira field (ADF document, plain string, or list of options) as markdown."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict) and value.get("type") == "doc":
        return _blocks(value.get("content") or []).strip()
    if isinstance(value, dict) and "value" in value:  # select option
        return str(value["value"]).strip()
    if isinstance(value, list):
        return "\n".join(f"- {to_markdown(v)}" for v in value if to_markdown(v))
    return str(value).strip()


def _blocks(nodes: list[dict[str, Any]], indent: str = "") -> str:
    out = [b for b in (_block(n, indent) for n in nodes) if b]
    return "\n\n".join(out)


def _block(node: dict[str, Any], indent: str = "") -> str:
    kind = node.get("type")
    content = node.get("content") or []
    attrs = node.get("attrs") or {}
    match kind:
        case "paragraph":
            return _inline(content)
        case "heading":
            level = min(max(int(attrs.get("level", 1)), 1) + 2, 6)  # below the "## Description"
            return f"{'#' * level} {_inline(content)}"
        case "bulletList" | "orderedList":
            ordered = kind == "orderedList"
            lines = []
            for n, item in enumerate(content, start=int(attrs.get("order", 1) or 1)):
                marker = f"{n}." if ordered else "-"
                lines.append(_list_item(item, f"{marker} ", indent))
            return "\n".join(lines)
        case "taskList":
            return "\n".join(
                f"{indent}- [{'x' if (i.get('attrs') or {}).get('state') == 'DONE' else ' '}] "
                f"{_inline(i.get('content') or [])}"
                for i in content
            )
        case "codeBlock":
            lang = attrs.get("language") or ""
            return f"```{lang}\n{_inline(content, plain=True)}\n```"
        case "blockquote":
            return "\n".join(f"> {line}" for line in _blocks(content).splitlines())
        case "panel":
            return "\n".join(f"> {line}" for line in _blocks(content).splitlines())
        case "rule":
            return "---"
        case "table":
            return _table(content)
        case "mediaSingle" | "mediaGroup" | "media":
            return "[attachment]"
        case _:
            return _blocks(content, indent) if content else _inline([node])


def _list_item(item: dict[str, Any], marker: str, indent: str) -> str:
    lines: list[str] = []
    for child in item.get("content") or []:
        if child.get("type") in {"bulletList", "orderedList", "taskList"}:
            lines.append(_block(child, indent + "  "))
        else:
            text = _block(child, indent + "  ")
            lines.append(f"{indent}{marker}{text}" if not lines else f"{indent}  {text}")
    return "\n".join(lines) or f"{indent}{marker}"


def _table(rows: list[dict[str, Any]]) -> str:
    cells = [
        [
            " ".join(_blocks(c.get("content") or []).split()).replace("|", "\\|")
            for c in r.get("content") or []
        ]
        for r in rows
    ]
    cells = [r for r in cells if r]
    if not cells:
        return ""
    width = max(len(r) for r in cells)
    cells = [r + [""] * (width - len(r)) for r in cells]
    head, *body = cells
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * width]
    return "\n".join(lines + ["| " + " | ".join(r) + " |" for r in body])


def _inline(nodes: list[dict[str, Any]], *, plain: bool = False) -> str:
    out: list[str] = []
    for node in nodes:
        kind = node.get("type")
        attrs = node.get("attrs") or {}
        if kind == "text":
            out.append(node.get("text", "") if plain else _marked(node))
        elif kind == "hardBreak":
            out.append("\n")
        elif kind == "mention":
            out.append(str(attrs.get("text") or "@someone"))
        elif kind == "emoji":
            out.append(str(attrs.get("text") or attrs.get("shortName") or ""))
        elif kind in {"inlineCard", "blockCard"}:
            out.append(str(attrs.get("url") or ""))
        elif kind == "status":
            out.append(f"[{attrs.get('text', '')}]")
        elif kind == "date":
            out.append(str(attrs.get("timestamp") or ""))
        elif node.get("content"):
            out.append(_inline(node["content"], plain=plain))
    return "".join(out).strip()


def _marked(node: dict[str, Any]) -> str:
    text = str(node.get("text", ""))
    if not text.strip():
        return text
    link = None
    for mark in node.get("marks") or []:
        match mark.get("type"):
            case "strong":
                text = f"**{text}**"
            case "em":
                text = f"*{text}*"
            case "strike":
                text = f"~~{text}~~"
            case "code":
                text = f"`{text}`"
            case "link":
                link = (mark.get("attrs") or {}).get("href")
    return f"[{text}]({link})" if link else text


# --- text → ADF (for comments) --------------------------------------------------------------------


def text_to_adf(text: str) -> dict[str, Any]:
    """Plain text as an ADF document: blank lines split paragraphs, URLs become links."""
    paragraphs = []
    for block in re.split(r"\n\s*\n", text.strip()):
        content: list[dict[str, Any]] = []
        for n, line in enumerate(block.split("\n")):
            if n:
                content.append({"type": "hardBreak"})
            content += _linked(line)
        if content:
            paragraphs.append({"type": "paragraph", "content": content})
    return {"type": "doc", "version": 1, "content": paragraphs}


def _linked(line: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    pos = 0
    for m in _URL.finditer(line):
        if m.start() > pos:
            nodes.append({"type": "text", "text": line[pos : m.start()]})
        url = m.group(0)
        nodes.append(
            {"type": "text", "text": url, "marks": [{"type": "link", "attrs": {"href": url}}]}
        )
        pos = m.end()
    if pos < len(line):
        nodes.append({"type": "text", "text": line[pos:]})
    return nodes


# --- write-back -----------------------------------------------------------------------------------


class JiraWriteBack:
    """A notification sink for Jira tasks (see the module docstring)."""

    name = "jira"
    statuses = frozenset({Status.BUILDING, Status.COMPLETED})

    def __init__(
        self,
        client: JiraClient,
        repos: Repos,
        *,
        in_progress: str,
        in_review: str,
        redact: Callable[[str], str] = lambda s: s,
    ) -> None:
        self.client = client
        self.repos = repos
        self.in_progress = in_progress
        self.in_review = in_review
        self.redact = redact

    async def send(self, task: Task, payload: dict[str, Any]) -> None:
        key = task.source.jira_key
        if key is None:
            return
        previous = payload.get("previous_status")
        if task.status is Status.BUILDING and previous == Status.AWAITING_APPROVAL.value:
            await self._step(key, "plan comment", self._plan_comment(task))
            await self._move(key, self.in_progress)
        elif task.status is Status.COMPLETED:
            await self._step(key, "delivery comment", self._delivery_comment(task))
            if task.pr_url:
                await self._move(key, self.in_review)

    async def _plan_comment(self, task: Task) -> str:
        it = None
        if task.current_run_id is not None:
            it = await self.repos.interactions.last_answered(
                task.current_run_id, InteractionKind.PLAN_APPROVAL
            )
        summary = (it.context or "").strip() if it else ""
        if task.current_run_id is not None:  # fab's own paths are no business of the ticket
            run = await self.repos.runs.get(task.current_run_id)
            if run.workspace_path is not None:
                summary = summary.replace(str(run.workspace_path), "the run's workspace")
        if len(summary) > SUMMARY_MAX_CHARS:
            summary = summary[: SUMMARY_MAX_CHARS - 1].rstrip() + "…"
        who = f" by {it.answered_by}" if it and it.answered_by else ""
        lines = [
            f"fab: plan approved{who}; building now (task {task.id}, run {task.current_run_id})."
        ]
        if summary:
            lines += ["", "Plan summary:", "", summary]
        return "\n".join(lines)

    async def _delivery_comment(self, task: Task) -> str:
        checks: list[str] = []
        if task.current_run_id is not None:
            run = await self.repos.runs.get(task.current_run_id)
            checks = sorted({c.name for c in run.checks if c.passed})
        passed = f"Checks passed: {', '.join(checks)}." if checks else "No checks ran."
        if task.pr_url:
            head = f"fab: pull request opened: {task.pr_url}"
        elif task.destination.type is DestinationType.REPO:
            head = "fab: completed with no changes to deliver."
        else:
            head = f"fab: delivered on branch {task.branch} (local destination)."
        return f"{head}\n\nBranch: {task.branch}. {passed} Task {task.id}."

    async def _step(self, key: str, what: str, text_job: Awaitable[str]) -> None:
        try:
            await self.client.comment(key, self.redact(await text_job))
            log.info("jira: %s on %s", what, key)
        except JiraError as exc:
            log.warning("jira: %s on %s failed: %s", what, key, exc)

    async def _move(self, key: str, status: str) -> None:
        try:
            moved = await self.client.move_to(key, status)
            log.info("jira: %s %s %s", key, "moved to" if moved else "already in", status)
        except JiraError as exc:
            log.warning("jira: moving %s to %s failed: %s", key, status, exc)
