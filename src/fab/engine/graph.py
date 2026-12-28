"""The run state machine (SPEC §1 flow) as a LangGraph graph, and the Engine that drives it.

Graph::

    START -> plan -+-> request_human -> wait_human -+-> plan | build | fix  (clarification)
                   |                                +-> build | plan        (plan ok / rejected)
                   |                                +-> fix | fail          (scope ok / denied)
                   +-> request_human (plan approval)
    build -+-> request_human | verify
    verify -+-> deliver | fix | fail (fix attempts exhausted) | request_human (hil_flash)
    fix -+-> request_human (clarification / scope expansion) | verify
    deliver -> END        fail -> END

Rules that keep resume safe:
- ``wait_human`` holds only ``interrupt()``. LangGraph re-runs an interrupted node from its
  start, so side effects (status change, Interaction insert) live in ``request_human``,
  which can safely run twice.
- The human's answer is read from MongoDB (``interactions``), not passed through the resume
  value. A run can therefore always be resumed once its interaction is answered, even after a crash.
- Every task status change goes through ``TaskRepo.transition`` (status table + event log).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from fab.db.repos import Repos
from fab.domain.models import (
    Interaction,
    InteractionKind,
    Run,
    Stage,
    StageOutcome,
    Status,
)
from fab.domain.transitions import HUMAN_WAIT, TERMINAL, waiting_status_for
from fab.engine.cancel import CancelBoard
from fab.engine.results import (
    APPROVE,
    REJECT,
    Done,
    NeedFlashApproval,
    NeedInput,
    NeedScopeApproval,
    StageContext,
    StageFailed,
    Stages,
    decode_decision,
    encode_decision,
)
from fab.logging import run_context

log = logging.getLogger("fab.engine")

__all__ = [
    "APPROVE",
    "REJECT",
    "Engine",
    "EngineError",
    "Pending",
    "RunOutcome",
    "after_answer",
    "decode_decision",
    "encode_decision",
]
CANCELLED_ANSWER = "cancelled"


class EngineError(RuntimeError):
    """A request the engine cannot honour in the task's current state."""


class Request(TypedDict):
    kind: str
    stage: str
    questions: list[str]
    context: str | None


class Pending(TypedDict):
    interaction_id: str
    kind: str
    stage: str


class Resumed(TypedDict):
    kind: str
    stage: str
    answer: str


class RunState(TypedDict, total=False):
    task_id: str
    run_id: str
    route: str
    request: Request | None
    pending: Pending | None
    resumed: Resumed | None
    feedback: str | None
    fix_attempt: int
    verify_report: str | None
    scope_approved: bool
    error: str | None


@dataclass(frozen=True)
class RunOutcome:
    task_id: str
    run_id: str
    status: Status
    interaction: Interaction | None


class Engine:
    def __init__(
        self,
        repos: Repos,
        checkpointer: BaseCheckpointSaver[Any],
        stages: Stages,
        *,
        max_fix_attempts: int,
        cancels: CancelBoard | None = None,
    ) -> None:
        self.repos = repos
        self.stages = stages
        self.max_fix_attempts = max_fix_attempts
        self.cancels = cancels or CancelBoard()
        self.graph = self._wire().compile(checkpointer=checkpointer)

    # --- public API ---------------------------------------------------------------------------

    async def start(self, task_id: str) -> RunOutcome:
        """Create a new run for a queued task and drive it until it waits or ends."""
        task = await self.repos.tasks.get(task_id)
        if task.status is not Status.QUEUED:
            raise EngineError(f"task {task_id} is {task.status.value}; only queued tasks start")
        attempt = len(await self.repos.runs.list_for_task(task_id)) + 1
        run = Run.new(task_id=task_id, attempt_no=attempt)
        await self.repos.runs.insert(run)
        await self.repos.tasks.update(task_id, current_run_id=run.id)
        initial: RunState = {"task_id": task_id, "run_id": run.id, "fix_attempt": 0}
        with run_context(task_id, run.id):
            log.info("run %s (attempt %d) of task %s started", run.id, attempt, task_id)
            await self.graph.ainvoke(initial, _config(run.id))
        return await self._outcome(task_id, run.id)

    async def answer(self, task_id: str, text: str, *, by: str) -> RunOutcome:
        """Answer the task's open clarification and resume the run."""
        it = await self._open(task_id)
        if it.kind is not InteractionKind.CLARIFICATION:
            raise EngineError(f"open interaction is {it.kind.value}; use decide()")
        await self.repos.interactions.answer(it.id, text, by=by)
        return await self._resume(task_id, it.run_id)

    async def decide(
        self, task_id: str, *, approved: bool, by: str, comment: str | None = None
    ) -> RunOutcome:
        """Approve or reject the task's open approval (plan, scope expansion, flash)."""
        it = await self._open(task_id)
        if it.kind is InteractionKind.CLARIFICATION:
            raise EngineError("open interaction is a clarification; use answer()")
        await self.repos.interactions.answer(it.id, encode_decision(approved, comment), by=by)
        return await self._resume(task_id, it.run_id)

    async def resume(self, task_id: str) -> RunOutcome:
        """Resume a run whose open interaction was answered (the worker's path)."""
        task = await self.repos.tasks.get(task_id)
        if task.status not in HUMAN_WAIT or task.current_run_id is None:
            raise EngineError(f"task {task_id} is {task.status.value}; nothing to resume")
        if await self.repos.interactions.open_for_task(task_id) is not None:
            raise EngineError(f"task {task_id} still waits for an answer")
        return await self._resume(task_id, task.current_run_id)

    async def abandon(self, task_id: str, reason: str) -> None:
        """End a run that nobody drives any more (its worker died mid-stage)."""
        task = await self.repos.tasks.get(task_id)
        if task.status in TERMINAL:
            return
        if task.current_run_id is None or task.status is Status.QUEUED:  # no run got going
            await self.repos.tasks.transition(task_id, task.status, Status.FAILED)
            return
        state: RunState = {"task_id": task_id, "run_id": task.current_run_id, "error": reason}
        await self._fail(state)

    async def cancel(self, task_id: str, *, by: str) -> None:
        """Stop a task: close its open interaction and mark it cancelled."""
        task = await self.repos.tasks.get(task_id)
        if task.status in TERMINAL:
            raise EngineError(f"task {task_id} is already {task.status.value}")
        if (it := await self.repos.interactions.open_for_task(task_id)) is not None:
            await self.repos.interactions.answer(it.id, CANCELLED_ANSWER, by=by)
        await self.repos.tasks.transition(
            task_id, task.status, Status.CANCELLED, run_id=task.current_run_id
        )
        if task.current_run_id is not None:
            with run_context(task_id, task.current_run_id):
                log.info("run %s cancelled by %s", task.current_run_id, by)
                await self._cleanup(task_id, task.current_run_id)

    # --- helpers ------------------------------------------------------------------------------

    async def _open(self, task_id: str) -> Interaction:
        it = await self.repos.interactions.open_for_task(task_id)
        if it is None:
            raise EngineError(f"task {task_id} has no open question or approval")
        return it

    async def _resume(self, task_id: str, run_id: str) -> RunOutcome:
        resume: Command[Any] = Command(resume=True)
        with run_context(task_id, run_id):
            log.info("run %s resumed", run_id)
            await self.graph.ainvoke(resume, _config(run_id))
        return await self._outcome(task_id, run_id)

    async def _outcome(self, task_id: str, run_id: str) -> RunOutcome:
        task = await self.repos.tasks.get(task_id)
        return RunOutcome(
            task_id=task_id,
            run_id=run_id,
            status=task.status,
            interaction=await self.repos.interactions.open_for_task(task_id),
        )

    async def _enter(self, state: RunState, status: Status) -> None:
        task = await self.repos.tasks.get(state["task_id"])
        if task.status is not status:
            await self.repos.tasks.transition(task.id, task.status, status, run_id=state["run_id"])

    async def _open_stage(self, run_id: str, stage: Stage) -> None:
        """Start ``stage`` unless it is already open (resumed after a human answer)."""
        run = await self.repos.runs.get(run_id)
        last = run.stage_history[-1] if run.stage_history else None
        if last is not None and last.outcome is StageOutcome.RUNNING:
            if last.stage is stage:
                return
            await self.repos.runs.end_stage(run_id, last.stage, StageOutcome.SUCCEEDED)
        await self.repos.runs.start_stage(run_id, stage)
        log.info("stage %s started", stage.value)

    async def _stop(self, state: RunState) -> RunState | None:
        """Route to the end if someone asked to cancel (checked before every stage)."""
        task = await self.repos.tasks.get(state["task_id"])
        if task.cancel_requested_by is None:
            return None
        return {"route": "fail", "error": f"cancelled by {task.cancel_requested_by}"}

    async def _cleanup(self, task_id: str, run_id: str) -> str | None:
        """Release the run's workspace; a failure here is reported, never raised."""
        try:
            await self.stages.cleanup(StageContext(task_id=task_id, run_id=run_id))
        except Exception as exc:  # noqa: BLE001 - cleanup must not hide the real outcome
            log.warning("cleanup of run %s failed: %s", run_id, exc)
            return str(exc)
        return None

    async def _close_open_stage(self, run_id: str, outcome: StageOutcome) -> None:
        run = await self.repos.runs.get(run_id)
        if run.stage_history and run.stage_history[-1].outcome is StageOutcome.RUNNING:
            await self.repos.runs.end_stage(run_id, run.stage_history[-1].stage, outcome)

    def _context(self, state: RunState, stage: Stage) -> StageContext:
        resumed = state.get("resumed")
        answer = None
        if (
            resumed is not None
            and resumed["stage"] == stage.value
            and resumed["kind"] == InteractionKind.CLARIFICATION.value
        ):
            answer = resumed["answer"]
        return StageContext(
            task_id=state["task_id"],
            run_id=state["run_id"],
            answer=answer,
            feedback=state.get("feedback") if stage is Stage.PLAN else None,
            fix_attempt=state.get("fix_attempt", 0) if stage is Stage.FIX else 0,
            verify_report=state.get("verify_report") if stage is Stage.FIX else None,
            scope_approved=state.get("scope_approved", False) if stage is Stage.FIX else False,
            cancel=self.cancels.event(state["run_id"]),
        )

    @staticmethod
    def _ask(stage: Stage, result: NeedInput) -> RunState:
        return {
            "route": "request",
            "resumed": None,
            "request": {
                "kind": InteractionKind.CLARIFICATION.value,
                "stage": stage.value,
                "questions": list(result.questions),
                "context": None,
            },
        }

    @staticmethod
    def _crash(stage: Stage, exc: Exception) -> RunState:
        if isinstance(exc, StageFailed):
            return {"route": "fail", "error": f"{stage.value} failed: {exc}"}
        return {"route": "fail", "error": f"{stage.value} stage crashed: {exc}"}

    # --- nodes --------------------------------------------------------------------------------

    async def _plan(self, state: RunState) -> RunState:
        if (stop := await self._stop(state)) is not None:
            return stop
        await self._enter(state, Status.PLANNING)
        await self._open_stage(state["run_id"], Stage.PLAN)
        try:
            result = await self.stages.plan(self._context(state, Stage.PLAN))
        except Exception as exc:  # noqa: BLE001 - any stage failure fails the run
            return self._crash(Stage.PLAN, exc)
        if isinstance(result, NeedInput):
            return self._ask(Stage.PLAN, result)
        return {
            "route": "request",
            "resumed": None,
            "feedback": None,
            "request": {
                "kind": InteractionKind.PLAN_APPROVAL.value,
                "stage": Stage.PLAN.value,
                "questions": [],
                "context": result.summary or None,
            },
        }

    async def _build(self, state: RunState) -> RunState:
        if (stop := await self._stop(state)) is not None:
            return stop
        await self._enter(state, Status.BUILDING)
        await self._open_stage(state["run_id"], Stage.BUILD)
        try:
            result = await self.stages.build(self._context(state, Stage.BUILD))
        except Exception as exc:  # noqa: BLE001
            return self._crash(Stage.BUILD, exc)
        if isinstance(result, NeedInput):
            return self._ask(Stage.BUILD, result)
        await self.repos.runs.end_stage(state["run_id"], Stage.BUILD, StageOutcome.SUCCEEDED)
        return {"route": "verify", "resumed": None}

    async def _verify(self, state: RunState) -> RunState:
        if (stop := await self._stop(state)) is not None:
            return stop
        await self._enter(state, Status.VERIFYING)
        await self._open_stage(state["run_id"], Stage.VERIFY)
        try:
            report = await self.stages.verify(self._context(state, Stage.VERIFY))
        except Exception as exc:  # noqa: BLE001
            return self._crash(Stage.VERIFY, exc)
        if isinstance(report, NeedFlashApproval):  # the stage stays open while the human decides
            return {
                "route": "request",
                "resumed": None,
                "request": {
                    "kind": InteractionKind.HIL_FLASH.value,
                    "stage": Stage.VERIFY.value,
                    "questions": [],
                    "context": report.plan,
                },
            }
        outcome = StageOutcome.SUCCEEDED if report.passed else StageOutcome.FAILED
        await self.repos.runs.end_stage(state["run_id"], Stage.VERIFY, outcome)
        if report.passed:
            return {"route": "deliver"}
        attempt = await self.repos.runs.increment_fix_attempts(state["run_id"])
        if attempt > self.max_fix_attempts:
            return {
                "route": "fail",
                "error": (
                    f"verification still failing after {self.max_fix_attempts} fix attempts: "
                    f"{report.report}"
                ),
            }
        return {
            "route": "fix",
            "fix_attempt": attempt,
            "verify_report": report.report,
            "scope_approved": False,
        }

    async def _fix(self, state: RunState) -> RunState:
        if (stop := await self._stop(state)) is not None:
            return stop
        await self._enter(state, Status.FIXING)
        await self._open_stage(state["run_id"], Stage.FIX)
        try:
            result = await self.stages.fix(self._context(state, Stage.FIX))
        except Exception as exc:  # noqa: BLE001
            return self._crash(Stage.FIX, exc)
        if isinstance(result, NeedInput):
            return self._ask(Stage.FIX, result)
        if isinstance(result, NeedScopeApproval):
            return {
                "route": "request",
                "resumed": None,
                "request": {
                    "kind": InteractionKind.SCOPE_EXPANSION.value,
                    "stage": Stage.FIX.value,
                    "questions": [],
                    "context": result.proposal,
                },
            }
        await self.repos.runs.end_stage(state["run_id"], Stage.FIX, StageOutcome.SUCCEEDED)
        return {"route": "verify", "resumed": None, "scope_approved": False}

    async def _deliver(self, state: RunState) -> RunState:
        if (stop := await self._stop(state)) is not None:
            return stop
        await self._enter(state, Status.DELIVERING)
        await self._open_stage(state["run_id"], Stage.DELIVER)
        try:
            result: Done = await self.stages.deliver(self._context(state, Stage.DELIVER))
        except Exception as exc:  # noqa: BLE001
            return self._crash(Stage.DELIVER, exc)
        await self.repos.runs.end_stage(state["run_id"], Stage.DELIVER, StageOutcome.SUCCEEDED)
        await self._enter(state, Status.COMPLETED)
        log.info("run %s completed: %s", state["run_id"], result.summary)
        return {"route": "end"}

    async def _fail(self, state: RunState) -> RunState:
        task = await self.repos.tasks.get(state["task_id"])
        cancelled = task.cancel_requested_by is not None
        error = state.get("error") or "run failed"
        if cancelled:  # goose or a check was killed on purpose: not a failure
            error = f"cancelled by {task.cancel_requested_by}"
        outcome = StageOutcome.CANCELLED if cancelled else StageOutcome.FAILED
        await self._close_open_stage(state["run_id"], outcome)
        if problem := await self._cleanup(state["task_id"], state["run_id"]):
            error = f"{error} (cleanup failed: {problem})"
        await self.repos.runs.update(state["run_id"], error=error)
        await self._enter(state, Status.CANCELLED if cancelled else Status.FAILED)
        log.info("run %s ended %s: %s", state["run_id"], outcome.value, error)
        self.cancels.drop(state["run_id"])
        return {"route": "end"}

    async def _request_human(self, state: RunState) -> RunState:
        request = state["request"]
        if request is None:  # pragma: no cover - routing guarantees a request
            raise EngineError("request_human reached without a request")
        kind = InteractionKind(request["kind"])
        existing = await self.repos.interactions.open_for_task(state["task_id"])
        if existing is not None and existing.run_id == state["run_id"] and existing.kind is kind:
            interaction = existing  # node re-run after a crash: reuse, don't duplicate
        else:
            interaction = Interaction.new(
                task_id=state["task_id"],
                run_id=state["run_id"],
                kind=kind,
                stage=Stage(request["stage"]),
                questions=request["questions"],
                context=request["context"],
            )
            await self.repos.interactions.insert(interaction)
        await self._enter(state, waiting_status_for(kind))
        return {
            "request": None,
            "pending": {
                "interaction_id": interaction.id,
                "kind": kind.value,
                "stage": request["stage"],
            },
        }

    async def _wait_human(self, state: RunState) -> RunState:
        pending = state["pending"]
        if pending is None:  # pragma: no cover - routing guarantees pending
            raise EngineError("wait_human reached without a pending interaction")
        interrupt({"interaction_id": pending["interaction_id"], "kind": pending["kind"]})
        it = await self.repos.interactions.get(pending["interaction_id"])
        if it.is_open or it.answer is None:
            raise EngineError(f"run resumed but interaction {it.id} is still open")
        return after_answer(pending, it.answer)

    # --- wiring -------------------------------------------------------------------------------

    def _wire(self) -> StateGraph[RunState]:
        g: StateGraph[RunState] = StateGraph(RunState)
        g.add_node("plan", self._plan)
        g.add_node("build", self._build)
        g.add_node("verify", self._verify)
        g.add_node("fix", self._fix)
        g.add_node("deliver", self._deliver)
        g.add_node("fail", self._fail)
        g.add_node("request_human", self._request_human)
        g.add_node("wait_human", self._wait_human)

        g.add_edge(START, "plan")
        g.add_conditional_edges("plan", _route, ["request_human", "fail"])
        g.add_conditional_edges("build", _route, ["request_human", "verify", "fail"])
        g.add_conditional_edges("verify", _route, ["request_human", "deliver", "fix", "fail"])
        g.add_conditional_edges("fix", _route, ["request_human", "verify", "fail"])
        g.add_conditional_edges("deliver", _route, [END, "fail"])
        g.add_edge("fail", END)
        g.add_edge("request_human", "wait_human")
        g.add_conditional_edges("wait_human", _route, ["plan", "build", "fix", "verify", "fail"])
        return g


def after_answer(pending: Pending, answer: str) -> RunState:
    """State update and route once the human answered ``pending`` with ``answer``."""
    kind = InteractionKind(pending["kind"])
    update: RunState = {
        "pending": None,
        "resumed": {"kind": pending["kind"], "stage": pending["stage"], "answer": answer},
    }
    if kind is InteractionKind.CLARIFICATION:
        update["route"] = pending["stage"]
        return update
    approved, comment = decode_decision(answer)
    if kind is InteractionKind.PLAN_APPROVAL:
        update |= {"route": "build"} if approved else {"route": "plan", "feedback": comment}
    elif kind is InteractionKind.SCOPE_EXPANSION:
        update |= (
            {"route": "fix", "scope_approved": True}
            if approved
            else {"route": "fail", "error": f"scope expansion denied: {comment or 'no reason'}"}
        )
    else:  # HIL_FLASH: VERIFY runs again and reads the decision for its flash plan (T31)
        update["route"] = "verify"
    return update


_Node = Literal[
    "request_human", "plan", "build", "verify", "fix", "deliver", "fail", "wait_human", "__end__"
]


def _route(state: RunState) -> _Node:
    route = state.get("route", "fail")
    if route == "request":
        return "request_human"
    if route == "end":
        return cast(_Node, END)
    if route in {"plan", "build", "verify", "fix", "deliver", "fail"}:
        return cast(_Node, route)
    return "fail"


def _config(run_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": run_id}}
