"""Scripted stage functions for engine tests (real goose-backed stages come in T9-T12)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from fab.engine.results import Done, NeedInput, NeedScopeApproval, StageContext, VerifyReport

Result = Done | NeedInput | NeedScopeApproval | VerifyReport


@dataclass
class ScriptedStages:
    """Each stage pops its next scripted result; every call's context is recorded."""

    plan_results: list[Done | NeedInput] = field(default_factory=lambda: [Done("plan ok")])
    build_results: list[Done | NeedInput] = field(default_factory=lambda: [Done("built")])
    verify_results: list[VerifyReport] = field(default_factory=lambda: [VerifyReport(True)])
    fix_results: list[Done | NeedInput | NeedScopeApproval] = field(default_factory=list)
    deliver_results: list[Done] = field(default_factory=lambda: [Done("delivered")])
    calls: dict[str, list[StageContext]] = field(default_factory=lambda: defaultdict(list))
    cleanup_error: Exception | None = None

    def _next(self, stage: str, results: list[Result], ctx: StageContext) -> Result:
        self.calls[stage].append(ctx)
        if not results:
            raise AssertionError(f"no scripted result left for stage {stage}")
        return results.pop(0)

    async def plan(self, ctx: StageContext) -> Done | NeedInput:
        return self._next("plan", self.plan_results, ctx)  # type: ignore[arg-type, return-value]

    async def build(self, ctx: StageContext) -> Done | NeedInput:
        return self._next("build", self.build_results, ctx)  # type: ignore[arg-type, return-value]

    async def verify(self, ctx: StageContext) -> VerifyReport:
        return self._next("verify", self.verify_results, ctx)  # type: ignore[arg-type, return-value]

    async def fix(self, ctx: StageContext) -> Done | NeedInput | NeedScopeApproval:
        return self._next("fix", self.fix_results, ctx)  # type: ignore[arg-type, return-value]

    async def deliver(self, ctx: StageContext) -> Done:
        return self._next("deliver", self.deliver_results, ctx)  # type: ignore[arg-type, return-value]

    async def cleanup(self, ctx: StageContext) -> None:
        self.calls["cleanup"].append(ctx)
        if self.cleanup_error is not None:
            raise self.cleanup_error
