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
from fab.domain.enums import CheckKind
from fab.engine import artifacts, test_guard
from fab.engine.checks import CheckRunner, LocalCheckRunner, run_all
from fab.engine.nodes.common import (
    failure_report,
    raise_if_cancelled,
    stack_of,
    workspace_of,
)
from fab.engine.nodes.intake import Intake
from fab.engine.results import StageContext, VerifyReport
from fab.stacks.base import StackProfile, ordered

log = logging.getLogger("fab.checks")


class VerifyStage:
    def __init__(
        self,
        repos: Repos,
        intake: Intake,
        *,
        checks: CheckRunner | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self.repos = repos
        self.intake = intake
        self.checks = checks or LocalCheckRunner()
        self.workspace_root = workspace_root
        """Where build artifacts are kept (``FAB_WORKSPACE_ROOT``); ``None`` = not collected."""

    async def __call__(self, ctx: StageContext) -> VerifyReport:
        task = await self.repos.tasks.get(ctx.task_id)
        run = await self.repos.runs.get(ctx.run_id)
        workspace = workspace_of(run)
        profile = await self.intake.require_stack(stack_of(task))

        specs = ordered(await asyncio.to_thread(profile.checks, workspace))
        # Hardware-in-the-loop needs a flash approval first (T31); off by default (SPEC §2a).
        specs = [spec for spec in specs if spec.kind is not CheckKind.HIL]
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

        if all(check.passed for check in checks) and not problems:
            names = ", ".join(check.name for check in checks)
            kept = await self._keep_artifacts(profile, workspace, task.id, run.id)
            suffix = f"; artifacts: {', '.join(kept)}" if kept else ""
            return VerifyReport(True, f"All {len(checks)} checks passed: {names}{suffix}")
        return VerifyReport(False, failure_report(checks, problems))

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
