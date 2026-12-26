"""PLAN (SPEC US-2): goose writes ``SPEC.md``, ``tasks/plan.md`` and ``tasks/todo.md``.

One goose session per run is used for planning (``fab-<run>-plan``). Answers to questions,
rejections with feedback and corrections are all sent by resuming that session, so goose keeps
its context. If goose reports the plan done but a document or the stack is missing or unusable,
it gets one corrective turn; after that the run fails.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.models import Stage
from fab.engine.nodes.common import done_or_questions, goose_turn, session_name
from fab.engine.nodes.intake import Intake, IntakeResult
from fab.engine.prompting import render
from fab.engine.results import Done, NeedInput, StageContext, StageFailed
from fab.goose.executor import GooseExecutor
from fab.goose.protocol import Questions, StageDone
from fab.stacks.registry import Registry, StackError

__all__ = ["PLAN_FILES", "PlanPrompt", "PlanStage", "session_name"]

PLAN_FILES = ("SPEC.md", "tasks/plan.md", "tasks/todo.md")
TODO_PREVIEW_CHARS = 4000


@dataclass(frozen=True)
class PlanPrompt:
    mode: str  # initial | answer | revise | correct
    resume: bool
    intake: IntakeResult
    enabled: list[str]
    stack_context: str | None = None
    answer: str | None = None
    feedback: str | None = None
    problems: list[str] = field(default_factory=list)

    def render(self) -> str:
        return render(
            "plan.md.j2",
            mode=self.mode,
            resume=self.resume,
            title=self.intake.title,
            requirements=self.intake.requirements,
            stack=self.intake.stack,
            stack_forced=self.intake.stack_forced,
            detected=list(self.intake.detected),
            enabled=self.enabled,
            stack_context=self.stack_context,
            answer=self.answer,
            feedback=self.feedback,
            problems=self.problems,
        )


class PlanStage:
    def __init__(
        self, repos: Repos, intake: Intake, executor: GooseExecutor, registry: Registry
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.executor = executor
        self.registry = registry

    async def __call__(self, ctx: StageContext) -> Done | NeedInput:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        intake = await self.intake.prepare(task, run)
        resume = session_name(run.id, Stage.PLAN) in run.goose_sessions

        mode = "answer" if ctx.answer else "revise" if ctx.feedback else "initial"
        prompt = PlanPrompt(
            mode=mode,
            resume=resume,
            intake=intake,
            enabled=self.registry.ids,
            stack_context=self._stack_context(intake.stack),
            answer=ctx.answer,
            feedback=ctx.feedback,
        )
        signal = await self._turn(ctx, intake.workspace, prompt)
        if isinstance(signal, Questions):
            return NeedInput(signal.questions)

        problems = await self._problems(intake, signal)
        if problems:
            correction = PlanPrompt(
                mode="correct",
                resume=True,
                intake=intake,
                enabled=self.registry.ids,
                problems=problems,
            )
            signal = await self._turn(ctx, intake.workspace, correction)
            if isinstance(signal, Questions):
                return NeedInput(signal.questions)
            problems = await self._problems(intake, signal)
            if problems:
                raise StageFailed("the plan is incomplete: " + "; ".join(problems))

        stack = self._final_stack(intake, signal)
        await self.intake.require_stack(stack)  # chosen by goose: still needs its toolchain
        if task.stack != stack:
            await self.repos.tasks.update(task.id, stack=stack)
        return Done(await self._approval_context(intake, signal, stack))

    # --- helpers ------------------------------------------------------------------------------

    async def _turn(
        self, ctx: StageContext, workspace: Path, prompt: PlanPrompt
    ) -> Questions | StageDone:
        signal = await goose_turn(
            self.repos,
            self.executor,
            run_id=ctx.run_id,
            stage=Stage.PLAN,
            workspace=workspace,
            prompt=prompt.render(),
            resume=prompt.resume,
            cancel=ctx.cancel,
        )
        return done_or_questions(signal, Stage.PLAN)

    def _stack_context(self, stack: str | None) -> str | None:
        if stack is None:
            return None
        try:
            return self.registry.get(stack).prompt_context()
        except StackError:  # pragma: no cover - intake already validated the stack
            return None

    async def _problems(self, intake: IntakeResult, signal: StageDone) -> list[str]:
        problems = [
            f"`{rel}` is missing or empty"
            for rel in PLAN_FILES
            if not await asyncio.to_thread(_non_empty, intake.workspace / rel)
        ]
        if not intake.stack_forced:
            chosen = signal.stack or intake.stack
            if chosen is None:
                problems.append(
                    "no stack was reported: set `stack` in stage_done.json to one of "
                    + ", ".join(self.registry.ids)
                )
            elif chosen not in self.registry.ids:
                problems.append(
                    f"stack {chosen!r} is not supported: use one of {', '.join(self.registry.ids)}"
                )
        return problems

    @staticmethod
    def _final_stack(intake: IntakeResult, signal: StageDone) -> str:
        if intake.stack_forced and intake.stack:
            return intake.stack
        stack = signal.stack or intake.stack
        if stack is None:  # pragma: no cover - _problems already rejected this
            raise StageFailed("no stack chosen")
        return stack

    async def _approval_context(self, intake: IntakeResult, done: StageDone, stack: str) -> str:
        """What the human sees when approving: stack, goose's summary and the task list."""
        lines = [f"Stack: {stack}"]
        if done.stack and done.stack != stack:
            lines.append(f"(goose suggested {done.stack}; the forced stack {stack} is kept)")
        lines += [f"Warning: {warning}" for warning in intake.warnings]
        lines += [
            "",
            done.summary,
            "",
            f"Plan files in {intake.workspace}: {', '.join(PLAN_FILES)}",
        ]
        todo = await asyncio.to_thread(
            (intake.workspace / "tasks" / "todo.md").read_text, encoding="utf-8"
        )
        if len(todo) > TODO_PREVIEW_CHARS:
            todo = todo[:TODO_PREVIEW_CHARS].rstrip() + "\n…"
        lines += ["", "tasks/todo.md:", "", todo.strip()]
        return "\n".join(lines)


def _non_empty(path: Path) -> bool:
    return path.is_file() and bool(path.read_text(encoding="utf-8", errors="replace").strip())
