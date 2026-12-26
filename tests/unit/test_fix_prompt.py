"""FIX prompt variants (fab/engine/prompts/fix.md.j2) and the failure report."""

from __future__ import annotations

from fab.domain.enums import CheckKind
from fab.domain.models import Check
from fab.engine.nodes.common import failure_report
from fab.engine.nodes.fix import FixPrompt

BASE = {"stack": "python", "attempt": 2, "max_attempts": 3, "report": "### unit: pytest"}


def test_first_proposal_is_the_full_brief() -> None:
    text = FixPrompt(mode="propose", resume=False, stack_context="RULES", **BASE).render()
    assert text.startswith("# Role")
    assert "# What failed (fix attempt 2 of 3)\n\n### unit: pytest" in text
    assert "do not edit anything in this turn" in text
    assert "`in_scope`: `true` only if every change stays within the approved plan" in text
    assert "# Stack: python\n\nRULES" in text


def test_later_proposal_is_short() -> None:
    text = FixPrompt(mode="propose", resume=True, **BASE).render()
    assert text.startswith("Verification FAILED again (fix attempt 2 of 3):\n\n### unit: pytest")
    assert "# Role" not in text


def test_apply_variants() -> None:
    in_scope = FixPrompt(mode="apply", resume=True, **BASE).render()
    approved = FixPrompt(mode="apply", resume=True, approved=True, **BASE).render()
    assert in_scope.startswith("Your proposal stays within the approved plan. Apply it now.")
    assert approved.startswith("The human APPROVED your proposal")
    assert "write a new\n`fix_proposal.json` instead" in approved


def test_answer_and_correct_variants() -> None:
    answer = FixPrompt(mode="answer", resume=True, answer="Use 5", **BASE).render()
    correct = FixPrompt(mode="correct", resume=True, **BASE).render()
    assert answer.startswith("The human answered your questions:\n\nUse 5")
    assert correct.startswith("You finished without a fix proposal.")


def check(passed: bool) -> Check:
    return Check(
        name="pytest", kind=CheckKind.UNIT, command=["pytest"], exit_code=0 if passed else 1,
        duration_s=0.1, log_tail="boom",
    )  # fmt: skip


def test_failure_report_combines_checks_and_guard() -> None:
    assert failure_report([check(True)], []) == "All checks passed."
    assert failure_report([check(False)], []).startswith("### unit: pytest (exit 1)")
    guard_only = failure_report([check(True)], ["`a.py` was deleted (it had 1 test)"])
    assert guard_only.startswith("### test guard")
    both = failure_report([check(False)], ["x"])
    assert both.index("### unit") < both.index("### test guard")
