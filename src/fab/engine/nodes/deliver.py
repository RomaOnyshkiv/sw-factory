"""DELIVER (SPEC US-5): commit the run's work on its feature branch, and for a repository
destination push it and open a pull request.

- **Local destination:** the work is committed in the run's worktree, so the commit lands on the
  feature branch in the user's repository while their own checkout stays as it was. Nothing is
  pushed.
- **Repository destination:** the work is committed in the run's clone, the ``feature/...`` branch
  is pushed (never forced, never the default branch) and a pull request is opened. Its body has
  the spec, the plan and the check results, with secrets masked. The PR URL is stored on the task.

Either way the workspace is then released; the branch stays.

Defence in depth (SPEC §8 "never deliver code whose verify did not pass"): the graph only routes
here after a passing VERIFY, and the stage checks that again before it commits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.enums import DestinationType
from fab.domain.models import Check, Run, Stage, StageOutcome, Task
from fab.engine.nodes.common import workspace_of
from fab.engine.nodes.intake import REQUIREMENTS_FILE
from fab.engine.results import Done, StageContext, StageFailed
from fab.engine.workspace import NO_PROVIDER, WorkspaceError, WorkspaceProvider
from fab.goose.protocol import FAB_DIR
from fab.integrations.git import Git, GitError
from fab.integrations.git_provider import GitProvider, ProviderError, RepoRef
from fab.integrations.sources import title_of
from fab.logging import Redactor
from fab.stacks.registry import Registry, stack_noise

SUBJECT_MAX = 72
PR_TITLE_MAX = 120
PR_BODY_MAX = 60_000
"""GitHub allows 65 536 characters; leave room for the frame around the files."""
PR_FILES = (("Spec", "SPEC.md"), ("Plan", "tasks/plan.md"))
FRAME_ROOM = 100
"""Room for the ``<details>`` frame (or the note that replaces it) around one file."""


class DeliverStage:
    def __init__(
        self,
        repos: Repos,
        workspaces: WorkspaceProvider,
        git: Git | None = None,
        *,
        provider: GitProvider | None = None,
        redact: Callable[[str], str] | None = None,
        registry: Registry | None = None,
    ) -> None:
        self.repos = repos
        self.workspaces = workspaces
        self.git = git or Git()
        self.provider = provider
        self.redact = redact or Redactor([])
        self.registry = registry
        """For the stack's build-output globs, never committed (``StackProfile.noise``)."""

    async def __call__(self, ctx: StageContext) -> Done:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        if task.destination.type is DestinationType.REPO and self.provider is None:
            raise StageFailed(NO_PROVIDER)
        if not _verified(run):
            raise StageFailed("refusing to deliver: the last verification did not pass")
        if not task.branch or not run.base_commit:
            raise StageFailed("the run has no feature branch to deliver on")
        workspace = workspace_of(run)
        title = await _title(task, workspace)
        try:
            noise = stack_noise(self.registry, task.stack) if self.registry else ()
            message = self.redact(_message(title, task, run))
            sha = await self.git.commit_all(workspace, message, noise=noise)
            if self.provider and task.destination.type is DestinationType.REPO and sha:
                return await self._publish(self.provider, task, run, task.branch, title, sha)
            await self.workspaces.release(task, run, delivered=True)
        except (GitError, WorkspaceError, ProviderError) as exc:
            raise StageFailed(f"delivery failed: {exc}") from exc

        dest = task.destination.value
        head = (sha or run.base_commit)[:12]
        if task.destination.type is DestinationType.REPO:
            return Done(f"No changes to deliver: nothing was pushed to {dest}.")
        note = "" if sha else " (no changes to commit)"
        return Done(
            f"Delivered on branch {task.branch} in {dest} at {head}{note}.\n"
            f"Your checkout is unchanged; to look at it: git -C {dest} switch {task.branch}"
        )

    async def _publish(
        self, provider: GitProvider, task: Task, run: Run, branch: str, title: str, sha: str
    ) -> Done:
        workspace = workspace_of(run)
        repo = RepoRef.from_url(task.destination.value)
        base = await provider.default_branch(repo)
        body = self.redact(await pr_body(task, run, workspace, title))
        await provider.push_branch(repo, workspace, branch)
        url = await provider.open_pr(
            repo, branch=branch, base=base, title=self.redact(_cut(title, PR_TITLE_MAX)), body=body
        )
        await self.repos.tasks.update(task.id, pr_url=url)
        await self.workspaces.release(task, run, delivered=True)
        return Done(
            f"Pushed {branch} ({sha[:12]}) to {repo.slug} and opened a pull request "
            f"against {base}: {url}"
        )


def _verified(run: Run) -> bool:
    verifies = [r for r in run.stage_history if r.stage is Stage.VERIFY]
    return bool(verifies) and verifies[-1].outcome is StageOutcome.SUCCEEDED


async def _title(task: Task, workspace: Path) -> str:
    title = task.short_name
    text = await _read(workspace / FAB_DIR / REQUIREMENTS_FILE)
    if text is not None:
        title = title_of(text) or title
    if task.source.jira_key and not title.startswith(task.source.jira_key):
        title = f"{task.source.jira_key}: {title}"
    return title


def _message(title: str, task: Task, run: Run) -> str:
    checks = sorted({c.name for c in run.checks if c.passed})
    return (
        f"{_cut(title, SUBJECT_MAX)}\n\n"
        "Built and verified by fab (plan in SPEC.md and tasks/).\n"
        f"Checks passed: {', '.join(checks) or 'none'}\n\n"
        f"fab-task: {task.id}\nfab-run: {run.id}\n"
    )


async def pr_body(task: Task, run: Run, workspace: Path, title: str) -> str:
    """Markdown for the pull request: summary, check results, then the spec and the plan."""
    head = [
        f"## {title}",
        "",
        f"Built and verified by fab. Task `{task.id}`, run `{run.id}`, requested by {task.owner}.",
    ]
    if task.source.jira_key:
        head.append(f"Jira: {task.source.jira_key}")
    head += ["", "### Verification", "", *_checks_table(run)]
    fixes = len(run.fix_proposals)
    if fixes:
        head += ["", f"Fix proposals during the run: {fixes}."]
    text = "\n".join(head) + "\n"

    files = [(label, rel, await _read(workspace / rel)) for label, rel in PR_FILES]
    present = [(label, rel, content.strip()) for label, rel, content in files if content]
    shares = _share(PR_BODY_MAX - len(text), [len(c) + FRAME_ROOM for _, _, c in present])
    for (label, rel, content), share in zip(present, shares, strict=True):
        budget = share - FRAME_ROOM
        if len(content) > budget and budget < 200:  # it would be cut to almost nothing
            text += f"\n{label}: see `{rel}` on the branch (too long for this description).\n"
            continue
        if len(content) > budget:
            content = content[: budget - 60].rstrip() + f"\n\n… cut here; the full file is {rel}."
        text += f"\n<details>\n<summary>{label} ({rel})</summary>\n\n{content}\n\n</details>\n"
    return text


def _share(room: int, wants: list[int]) -> list[int]:
    """Split ``room`` between parts: small ones get all they want, the rest share what is left."""
    shares = [0] * len(wants)
    left = len(wants)
    for i in sorted(range(len(wants)), key=wants.__getitem__):
        shares[i] = min(wants[i], room // left)
        room -= shares[i]
        left -= 1
    return shares


def _checks_table(run: Run) -> list[str]:
    latest: dict[str, Check] = {}
    for check in run.checks:  # later attempts replace earlier ones
        latest[check.name] = check
    if not latest:
        return ["No checks ran."]
    rows = ["| Check | Result | Time |", "|---|---|---|"]
    for name, check in latest.items():
        result = "passed" if check.passed else f"FAILED (exit {check.exit_code})"
        rows.append(f"| {name} | {result} | {check.duration_s:.1f}s |")
    return rows


async def _read(path: Path) -> str | None:
    if not await asyncio.to_thread(path.is_file):
        return None
    return await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
