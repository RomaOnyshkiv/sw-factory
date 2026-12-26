"""BUILD (SPEC US-3): goose implements the approved plan, then the unit-test gate runs.

One goose session per run is used for building (``fab-<run>-build``). After goose reports the
build done, the fabric runs the stack profile's ``build`` and ``unit`` checks and records them on
the run, and the test guard checks that no test was deleted or skipped. If either fails, goose
gets the report in the same session, and each such retry counts toward the run's
``fix_attempts`` (the same budget VERIFY/FIX uses). BUILD hands over to VERIFY only when the gate
passes; when the budget runs out the run fails.

Goose may ask questions at any turn, including a fix turn: the stage then pauses and, once the
human answers, resumes the session and runs the gate again.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.enums import CheckKind
from fab.domain.models import Check, Stage
from fab.engine import test_guard
from fab.engine.checks import CheckRunner, LocalCheckRunner, run_all
from fab.engine.nodes.common import (
    done_or_questions,
    failure_report,
    goose_turn,
    raise_if_cancelled,
    session_name,
    stack_of,
    workspace_of,
)
from fab.engine.nodes.intake import Intake
from fab.engine.prompting import render
from fab.engine.results import Done, NeedInput, StageContext, StageFailed
from fab.goose.executor import GooseExecutor
from fab.goose.protocol import Questions, StageDone
from fab.stacks.base import StackProfile

log = logging.getLogger("fab.checks")

GATE_KINDS = frozenset({CheckKind.BUILD, CheckKind.UNIT})


@dataclass(frozen=True)
class BuildPrompt:
    mode: str  # initial | answer | fix | continue
    resume: bool
    stack: str
    stack_context: str = ""
    answer: str | None = None
    report: str | None = None
    attempt: int = 0
    max_attempts: int = 0

    def render(self) -> str:
        return render(
            "build.md.j2",
            mode=self.mode,
            resume=self.resume,
            stack=self.stack,
            stack_context=self.stack_context,
            answer=self.answer,
            report=self.report,
            attempt=self.attempt,
            max_attempts=self.max_attempts,
        )


class BuildStage:
    def __init__(
        self,
        repos: Repos,
        intake: Intake,
        executor: GooseExecutor,
        *,
        max_fix_attempts: int,
        checks: CheckRunner | None = None,
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.executor = executor
        self.max_fix_attempts = max_fix_attempts
        self.checks = checks or LocalCheckRunner()

    async def __call__(self, ctx: StageContext) -> Done | NeedInput:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        workspace = workspace_of(run)
        stack = stack_of(task)
        profile = await self.intake.require_stack(stack)

        resumed = session_name(run.id, Stage.BUILD) in run.goose_sessions
        if resumed and ctx.answer:
            prompt = BuildPrompt(mode="answer", resume=True, stack=stack, answer=ctx.answer)
        elif resumed:  # node re-run after a crash: goose keeps its context
            prompt = BuildPrompt(mode="continue", resume=True, stack=stack)
        else:
            # the tests as they are before goose edits anything: none may be lost from here on
            await asyncio.to_thread(test_guard.ensure_baseline, workspace)
            prompt = BuildPrompt(
                mode="initial", resume=False, stack=stack, stack_context=profile.prompt_context()
            )

        signal = await self._turn(ctx, workspace, prompt)
        while True:
            if isinstance(signal, Questions):
                return NeedInput(signal.questions)
            checks = await self._gate(ctx, profile, workspace)
            problems = await asyncio.to_thread(test_guard.check, workspace)
            if all(check.passed for check in checks) and not problems:
                return Done(_summary(signal, checks))
            report = failure_report(checks, problems)
            attempt = await self.repos.runs.increment_fix_attempts(run.id)
            if attempt > self.max_fix_attempts:
                raise StageFailed(
                    f"unit tests still failing after {self.max_fix_attempts} fix attempts:\n\n"
                    + report
                )
            fix = BuildPrompt(
                mode="fix",
                resume=True,
                stack=stack,
                report=report,
                attempt=attempt,
                max_attempts=self.max_fix_attempts,
            )
            signal = await self._turn(ctx, workspace, fix)

    # --- helpers ------------------------------------------------------------------------------

    async def _turn(
        self, ctx: StageContext, workspace: Path, prompt: BuildPrompt
    ) -> Questions | StageDone:
        signal = await goose_turn(
            self.repos,
            self.executor,
            run_id=ctx.run_id,
            stage=Stage.BUILD,
            workspace=workspace,
            prompt=prompt.render(),
            resume=prompt.resume,
            cancel=ctx.cancel,
        )
        return done_or_questions(signal, Stage.BUILD)

    async def _gate(self, ctx: StageContext, profile: StackProfile, workspace: Path) -> list[Check]:
        """Run the build + unit checks in order and record every result on the run."""
        specs = await asyncio.to_thread(profile.checks, workspace)
        gate = [spec for spec in specs if spec.kind in GATE_KINDS]
        if not any(spec.kind is CheckKind.UNIT for spec in gate):
            raise StageFailed(f"stack {profile.id!r} defines no unit check for this workspace")
        checks = await run_all(
            self.checks,
            gate,
            workspace,
            on_output=lambda line: log.debug("%s", line),
            cancel=ctx.cancel,
        )
        for check in checks:
            await self.repos.runs.add_check(ctx.run_id, check)
        raise_if_cancelled(ctx.cancel)
        return checks


def _summary(done: StageDone, checks: list[Check]) -> str:
    names = ", ".join(check.name for check in checks)
    return f"{done.summary}\n\nGate passed: {names}"
