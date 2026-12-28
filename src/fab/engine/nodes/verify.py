"""VERIFY (SPEC US-4): run every check of the stack profile, plus the test guard.

All checks (build, unit, integration, e2e, static) run in order and each result is recorded on the
run; a failed build stops the rest. The test guard then compares the tests with the baseline taken
in BUILD: a deleted, removed or newly skipped test fails verification even if every check passed.
The engine turns a failed report into a FIX attempt, or fails the run when the budget is spent.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fab.db.repos import Repos
from fab.domain.enums import CheckKind, InteractionKind
from fab.domain.models import Check, Run
from fab.engine import artifacts, hil, test_guard
from fab.engine.checks import CheckRunner, LocalCheckRunner, run_all
from fab.engine.nodes.common import (
    failure_report,
    raise_if_cancelled,
    stack_of,
    workspace_of,
)
from fab.engine.nodes.intake import Intake
from fab.engine.results import (
    NeedFlashApproval,
    StageContext,
    StageFailed,
    VerifyReport,
    decode_decision,
)
from fab.integrations.git import Git, GitError
from fab.stacks.base import CheckSpec, StackProfile, ordered

log = logging.getLogger("fab.checks")


class VerifyStage:
    def __init__(
        self,
        repos: Repos,
        intake: Intake,
        *,
        checks: CheckRunner | None = None,
        workspace_root: Path | None = None,
        hil_port: str | None = None,
        git: Git | None = None,
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.checks = checks or LocalCheckRunner()
        self.git = git or Git()
        self.workspace_root = workspace_root
        """Where build artifacts are kept (``FAB_WORKSPACE_ROOT``); ``None`` = not collected."""
        self.hil_port = hil_port
        """``FAB_HIL_PORT`` when ``FAB_HIL_ENABLED``; ``None`` = no hardware-in-the-loop."""

    async def __call__(self, ctx: StageContext) -> VerifyReport | NeedFlashApproval:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        workspace = workspace_of(run)
        profile = await self.intake.require_stack(stack_of(task))

        specs = ordered(await asyncio.to_thread(profile.checks, workspace))
        # Hardware-in-the-loop needs a flash approval first (T31); off by default (SPEC §2a).
        specs = [spec for spec in specs if spec.kind is not CheckKind.HIL]
        reused = await self._reuse(run, workspace, profile, specs)
        if reused is not None:  # back from a flash answer: these passed on this very tree
            checks = reused
        else:
            checks = await run_all(
                self.checks,
                specs,
                workspace,
                on_output=lambda line: log.debug("%s", line),
                cancel=ctx.cancel,
            )
            for check in checks:
                await self.repos.runs.add_check(run.id, check)
            raise_if_cancelled(ctx.cancel)
            problems = await asyncio.to_thread(test_guard.check, workspace)
            if not all(check.passed for check in checks) or problems:
                return VerifyReport(False, failure_report(checks, problems))

        notes: list[str] = []
        if self.hil_port is not None:
            try:
                plan = await asyncio.to_thread(hil.plan_for, profile, workspace, self.hil_port)
            except hil.HilRefused as exc:
                raise StageFailed(str(exc)) from exc
            if plan is not None:
                decision = await self._decision(run.id, plan.id)
                if decision is None:  # nothing touches the board before a human approves
                    tree = await self._tree(workspace, profile)
                    await self.repos.runs.update(run.id, verified_tree=tree)
                    return NeedFlashApproval(plan.id, plan.describe())
                approved, comment = decision
                if not approved:
                    notes.append(f"HIL skipped: flash declined ({comment or 'no reason'})")
                else:
                    hil_checks = await run_all(
                        self.checks,
                        list(plan.checks),
                        workspace,
                        on_output=lambda line: log.debug("%s", line),
                        cancel=ctx.cancel,
                    )
                    for check in hil_checks:
                        await self.repos.runs.add_check(run.id, check)
                    raise_if_cancelled(ctx.cancel)
                    checks = [*checks, *hil_checks]
                    if not all(check.passed for check in hil_checks):
                        return VerifyReport(False, failure_report(checks, []))

        names = ", ".join(check.name for check in checks)
        kept = await self._keep_artifacts(profile, workspace, task.id, run.id)
        if kept:
            notes.append(f"artifacts: {', '.join(kept)}")
        suffix = "".join(f"; {note}" for note in notes)
        return VerifyReport(True, f"All {len(checks)} checks passed: {names}{suffix}")

    async def _tree(self, workspace: Path, profile: StackProfile) -> str | None:
        """The workspace's tree id, build outputs excluded; ``None`` when git cannot tell."""
        try:
            return await self.git.snapshot(workspace, noise=tuple(getattr(profile, "noise", ())))
        except GitError:
            return None

    async def _reuse(
        self, run: Run, workspace: Path, profile: StackProfile, specs: list[CheckSpec]
    ) -> list[Check] | None:
        """The checks' latest results, if they all passed on exactly the tree in the workspace
        now (recorded when VERIFY asked for a flash). Anything else runs the checks again."""
        if run.verified_tree is None or await self._tree(workspace, profile) != run.verified_tree:
            return None
        latest = {check.name: check for check in run.checks}  # later results win
        reused = [latest.get(spec.name) for spec in specs]
        if not all(check is not None and check.passed for check in reused):
            return None
        return [check for check in reused if check is not None]

    async def _decision(self, run_id: str, plan_id: str) -> tuple[bool, str | None] | None:
        """The human's answer to *this* flash plan, if the latest one was about it."""
        last = await self.repos.interactions.last_answered(run_id, InteractionKind.HIL_FLASH)
        if last is None or last.answer is None or hil.approved_plan_id(last.context) != plan_id:
            return None
        return decode_decision(last.answer)

    async def _keep_artifacts(
        self, profile: StackProfile, workspace: Path, task_id: str, run_id: str
    ) -> list[str]:
        """Copy the profile's build artifacts out of the workspace and record them on the run."""
        if self.workspace_root is None:
            return []
        files = await asyncio.to_thread(artifacts.wanted, profile, workspace)
        if not files:
            return []
        run = await self.repos.runs.get(run_id)
        dest = artifacts.artifacts_dir(self.workspace_root, task_id, run_id)
        recorded = await asyncio.to_thread(
            artifacts.collect, files, dest, taken=[a.name for a in run.artifacts]
        )
        for artifact in recorded:
            await self.repos.runs.add_artifact(run_id, artifact)
            log.info(
                "artifact %s (%d bytes, sha256 %s)", artifact.name, artifact.size, artifact.sha256
            )
        return [a.name for a in recorded]
