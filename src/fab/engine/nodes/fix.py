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
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from fab.db.repos import Repos
from fab.domain.models import FixProposalRecord, Stage, utc_now
from fab.engine.nodes.common import goose_turn, session_name, stack_of, workspace_of
from fab.engine.nodes.intake import Intake
from fab.engine.prompting import render
from fab.engine.results import Done, NeedInput, NeedScopeApproval, StageContext, StageFailed
from fab.goose.executor import GooseExecutor
from fab.goose.protocol import FixProposal, Questions

MAX_TURNS_PER_ATTEMPT = 6
REPORT_PREVIEW_CHARS = 3000


@dataclass(frozen=True)
class FixPrompt:
    mode: str  # propose | answer | apply | correct
    resume: bool
    stack: str
    attempt: int
    max_attempts: int
    report: str = ""
    stack_context: str = ""
    answer: str | None = None
    approved: bool = False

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
        )


class FixStage:
    def __init__(
        self, repos: Repos, intake: Intake, executor: GooseExecutor, *, max_fix_attempts: int
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.executor = executor
        self.max_fix_attempts = max_fix_attempts

    async def __call__(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        if ctx.fix_attempt < 1:
            raise StageFailed("FIX started without a failed verification")
        attempt = ctx.fix_attempt
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        workspace = workspace_of(run)
        stack = stack_of(task)
        profile = self.intake.require_stack(stack)
        report = ctx.verify_report or "(no report)"

        proposal = run.fix_proposal(attempt)
        if proposal is not None and not proposal.accepted and ctx.scope_approved:
            await self.repos.runs.approve_fix_proposal(run.id, attempt)
            proposal = proposal.model_copy(update={"approved": True})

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
                next_prompt = replace(base, mode="apply")
                continue
            if proposal is not None and proposal.accepted:
                return Done(signal.summary)
            if corrected:
                raise StageFailed(
                    f"goose finished fix attempt {attempt} twice without a fix_proposal.json"
                )
            corrected = True
            next_prompt = replace(base, mode="correct")
        raise StageFailed(
            f"fix attempt {attempt} did not finish within {MAX_TURNS_PER_ATTEMPT} goose turns"
        )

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
