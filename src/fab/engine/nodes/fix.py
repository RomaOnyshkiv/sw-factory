"""FIX (SPEC US-4, §3 "Scope check"): goose proposes a fix, then applies it once accepted.

One goose session per run is used for fixing (``fab-<run>-fix``), across all fix attempts. Each
attempt has two steps:

1. **Propose.** goose reads the failure and writes ``fix_proposal.json`` without editing anything.
   The proposal is stored on the run in MongoDB, so goose cannot mark its own proposal approved.
   An in-scope proposal is accepted at once. An out-of-scope proposal stops the stage with a
   ``scope_expansion`` request; approval resumes FIX, and denial fails the run (wired in the graph).
2. **Apply.** goose applies the accepted proposal and reports ``stage_done``. The engine then runs
   VERIFY again.

goose may ask questions at either step. A ``stage_done`` without an accepted proposal gets one
corrective turn, then the run fails. A new proposal while applying is handled like the first one.

**File check.** When an attempt begins, the fabric records the workspace's git tree on the run.
When goose reports the fix done, every file changed since then must be covered by an accepted
proposal of the attempt (a listed path, or a listed directory). Otherwise goose is told which
files are undeclared and must revert them or propose them, so out-of-scope changes still need the
human's approval. Build noise (caches, virtualenvs) never counts as a change.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from fab.db.repos import Repos
from fab.domain.models import FixProposalRecord, Run, Stage, utc_now
from fab.engine.nodes.common import goose_turn, session_name, stack_of, workspace_of
from fab.engine.nodes.intake import Intake
from fab.engine.prompting import render
from fab.engine.results import Done, NeedInput, NeedScopeApproval, StageContext, StageFailed
from fab.goose.executor import GooseExecutor
from fab.goose.protocol import FixProposal, Questions
from fab.integrations.git import Git, GitError

MAX_TURNS_PER_ATTEMPT = 6
REPORT_PREVIEW_CHARS = 3000


@dataclass(frozen=True)
class FixPrompt:
    mode: str  # propose | answer | apply | correct | undeclared
    resume: bool
    stack: str
    attempt: int
    max_attempts: int
    report: str = ""
    stack_context: str = ""
    answer: str | None = None
    approved: bool = False
    files: tuple[str, ...] = ()

    def render(self) -> str:
        return render(
            "fix.md.j2",
            mode=self.mode,
            resume=self.resume,
            stack=self.stack,
            attempt=self.attempt,
            max_attempts=self.max_attempts,
            report=self.report,
            stack_context=self.stack_context,
            answer=self.answer,
            approved=self.approved,
            files=list(self.files),
        )


class FixStage:
    def __init__(
        self,
        repos: Repos,
        intake: Intake,
        executor: GooseExecutor,
        *,
        max_fix_attempts: int,
        git: Git | None = None,
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.executor = executor
        self.max_fix_attempts = max_fix_attempts
        self.git = git or Git()

    async def __call__(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        if ctx.fix_attempt < 1:
            raise StageFailed("FIX started without a failed verification")
        attempt = ctx.fix_attempt
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        workspace = workspace_of(run)
        stack = stack_of(task)
        profile = await self.intake.require_stack(stack)
        noise = tuple(getattr(profile, "noise", ()))  # build outputs are not the fix's changes
        report = ctx.verify_report or "(no report)"

        start_tree = await self._start_tree(run, attempt, workspace, noise)
        proposal = run.fix_proposal(attempt)
        if proposal is not None and not proposal.accepted and ctx.scope_approved:
            await self.repos.runs.approve_fix_proposal(run.id, attempt)
            proposal = proposal.model_copy(update={"approved": True})
        declared = {
            f for p in run.fix_proposals if p.attempt == attempt and p.accepted for f in p.files
        }
        if proposal is not None and proposal.accepted:
            declared |= set(proposal.files)

        resumed = session_name(run.id, Stage.FIX) in run.goose_sessions
        base = FixPrompt(
            mode="propose",
            resume=resumed,
            stack=stack,
            attempt=attempt,
            max_attempts=self.max_fix_attempts,
            report=report,
        )
        if ctx.answer and resumed:
            next_prompt = replace(base, mode="answer", answer=ctx.answer)
        elif proposal is None:
            next_prompt = replace(base, stack_context=profile.prompt_context())
        elif proposal.accepted:  # just approved, or a re-run after a crash
            next_prompt = replace(base, mode="apply", approved=proposal.approved)
        else:  # still waiting for the human: ask again rather than apply
            return NeedScopeApproval(self._scope_context(proposal, report))
        base = replace(base, resume=True)  # every later turn continues the session

        corrected = False
        for _ in range(MAX_TURNS_PER_ATTEMPT):
            signal = await goose_turn(
                self.repos,
                self.executor,
                run_id=run.id,
                stage=Stage.FIX,
                workspace=workspace,
                prompt=next_prompt.render(),
                resume=next_prompt.resume,
                cancel=ctx.cancel,
            )
            if isinstance(signal, Questions):
                return NeedInput(signal.questions)
            if isinstance(signal, FixProposal):
                proposal = FixProposalRecord(
                    attempt=attempt,
                    in_scope=signal.in_scope,
                    files=signal.files,
                    reason=signal.reason,
                    created_at=utc_now(),
                )
                await self.repos.runs.add_fix_proposal(run.id, proposal)
                if not proposal.in_scope:
                    return NeedScopeApproval(self._scope_context(proposal, report))
                declared |= set(proposal.files)
                next_prompt = replace(base, mode="apply")
                continue
            if proposal is not None and proposal.accepted:
                undeclared = await self._undeclared(workspace, start_tree, declared, noise)
                if not undeclared:
                    return Done(signal.summary)
                next_prompt = replace(base, mode="undeclared", files=tuple(undeclared))
                continue
            if corrected:
                raise StageFailed(
                    f"goose finished fix attempt {attempt} twice without a fix_proposal.json"
                )
            corrected = True
            next_prompt = replace(base, mode="correct")
        raise StageFailed(
            f"fix attempt {attempt} did not finish within {MAX_TURNS_PER_ATTEMPT} goose turns"
        )

    async def _start_tree(
        self, run: Run, attempt: int, workspace: Path, noise: tuple[str, ...]
    ) -> str:
        if (tree := run.fix_trees.get(str(attempt))) is not None:
            return tree
        try:
            tree = await self.git.snapshot(workspace, noise=noise)
        except GitError as exc:
            raise StageFailed(f"cannot track the fix's changes: {exc}") from exc
        return await self.repos.runs.set_fix_tree(run.id, attempt, tree)

    async def _undeclared(
        self, workspace: Path, start_tree: str, declared: set[str], noise: tuple[str, ...]
    ) -> list[str]:
        try:
            changed = await self.git.changed_files(workspace, start_tree, noise=noise)
        except GitError as exc:
            raise StageFailed(f"cannot track the fix's changes: {exc}") from exc
        allowed = {_norm(f) for f in declared}
        return [path for path in changed if not _covered(path, allowed)]

    def _scope_context(self, proposal: FixProposalRecord, report: str) -> str:
        """What the human sees when asked to approve an out-of-scope fix."""
        if len(report) > REPORT_PREVIEW_CHARS:
            report = report[:REPORT_PREVIEW_CHARS].rstrip() + "\n…"
        files = "\n".join(f"- {f}" for f in proposal.files) or "- (none listed)"
        return (
            f"Fix attempt {proposal.attempt} of {self.max_fix_attempts}: goose wants to change "
            "things outside the approved plan.\n\n"
            f"Reason: {proposal.reason}\n\nFiles:\n{files}\n\nWhat failed:\n\n{report}"
        )


def _norm(path: str) -> str:
    return PurePosixPath(path.strip()).as_posix().rstrip("/")


def _covered(path: str, allowed: set[str]) -> bool:
    return any(path == a or path.startswith(a + "/") or a == "." for a in allowed)
