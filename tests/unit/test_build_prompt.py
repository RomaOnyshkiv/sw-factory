"""BUILD prompt variants (fab/engine/prompts/build.md.j2)."""

from __future__ import annotations

from fab.engine.nodes.build import BuildPrompt


def test_initial_prompt_is_the_full_brief() -> None:
    text = BuildPrompt(mode="initial", resume=False, stack="python", stack_context="RULES").render()
    assert text.startswith("# Role")
    assert "# Stack: python\n\nRULES" in text
    assert "mark each one done (`- [x]`)" in text
    assert "Do not commit, push or create branches" in text


def test_answer_prompt_carries_only_the_answer() -> None:
    text = BuildPrompt(mode="answer", resume=True, stack="python", answer="Use SQLite").render()
    assert text.startswith("The human answered your questions:\n\nUse SQLite")
    assert "# Role" not in text


def test_fix_prompt_carries_the_report_and_the_budget() -> None:
    text = BuildPrompt(
        mode="fix",
        resume=True,
        stack="python",
        report="### unit: pytest",
        attempt=2,
        max_attempts=3,
    ).render()
    assert "(fix attempt 2 of 3)" in text
    assert "### unit: pytest" in text
    assert "Never delete, skip or weaken a test" in text


def test_resumed_without_answer_continues() -> None:
    text = BuildPrompt(mode="continue", resume=True, stack="python").render()
    assert (
        text.strip()
        == "The build was interrupted. Continue implementing `tasks/todo.md` where you stopped."
    )
