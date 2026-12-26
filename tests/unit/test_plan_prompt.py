from __future__ import annotations

from pathlib import Path

import pytest

from fab.domain.models import Stage
from fab.engine.nodes.intake import IntakeResult
from fab.engine.nodes.plan import PlanPrompt, session_name
from fab.engine.prompting import render
from fab.engine.workspace import WorkspaceError, init_fab_dir, run_dir

INTAKE = IntakeResult(
    workspace=Path("/w"),
    title="Todo CLI",
    requirements="# Todo CLI\n\nAdd and list items.\n",
    stack=None,
    stack_forced=False,
    detected=(),
)


def prompt(**fields: object) -> str:
    base: dict[str, object] = {
        "mode": "initial",
        "resume": False,
        "intake": INTAKE,
        "enabled": ["python", "rust"],
    }
    return PlanPrompt(**(base | fields)).render()  # type: ignore[arg-type]


def test_initial_prompt_has_brief_requirements_and_stack_choice() -> None:
    text = prompt()
    assert text.startswith("# Role")
    assert "# Requirements: Todo CLI" in text
    assert "Add and list items." in text
    assert "It must be one of: python, rust." in text
    assert "you are planning a new one" in text
    for doc in ("`SPEC.md`", "`tasks/plan.md`", "`tasks/todo.md`"):
        assert doc in text
    assert "Answers from the human" not in text
    assert "REJECTED" not in text
    assert text.endswith("\n") and not text.endswith("\n\n")


def test_resumed_prompts_are_short() -> None:
    answer = prompt(mode="answer", resume=True, answer="Use SQLite")
    assert answer.startswith("The human answered your questions:\n\nUse SQLite")
    assert "# Requirements" not in answer

    revise = prompt(mode="revise", resume=True, feedback="Too big")
    assert revise.startswith("The human REJECTED the plan with this feedback:\n\nToo big")

    correct = prompt(mode="correct", resume=True, problems=["`SPEC.md` is missing or empty", "x"])
    assert "- `SPEC.md` is missing or empty\n- x" in correct


def test_fresh_session_carries_answer_feedback_and_problems_in_the_full_brief() -> None:
    text = prompt(mode="answer", answer="Use SQLite", feedback="Too big", problems=["no stack"])
    assert text.startswith("# Role")
    assert "# Answers from the human\n\nUse SQLite" in text
    assert "# The previous plan was REJECTED" in text
    assert "- no stack" in text


def test_forced_and_detected_stacks() -> None:
    forced = IntakeResult(**{**INTAKE.__dict__, "stack": "rust", "stack_forced": True})
    text = prompt(intake=forced, stack_context="Rust stack rules: cargo")
    assert "fixed by the human: **rust**" in text
    assert "Rust stack rules: cargo" in text

    detected = IntakeResult(**{**INTAKE.__dict__, "stack": "python", "detected": ("python",)})
    text = prompt(intake=detected)
    assert "detected as: python" in text
    assert "The existing project is a **python** project" in text


def test_missing_template_variable_is_an_error() -> None:
    from jinja2 import UndefinedError

    with pytest.raises(UndefinedError):
        render("plan.md.j2", mode="initial", resume=False)


def test_session_name() -> None:
    assert session_name("r_abc12345", Stage.PLAN) == "fab-r_abc12345-plan"


def test_run_dir_stays_under_root(tmp_path: Path) -> None:
    assert run_dir(tmp_path, "t_1", "r_1") == (tmp_path / "t_1" / "r_1").resolve()
    for task, run in [("..", "x"), ("t_1", "../../etc"), ("", ""), ("/abs", "r")]:
        with pytest.raises(WorkspaceError):
            run_dir(tmp_path, task, run)


def test_init_fab_dir_keeps_an_existing_gitignore(tmp_path: Path) -> None:
    fab = init_fab_dir(tmp_path)
    (fab / ".gitignore").write_text("custom\n")
    init_fab_dir(tmp_path)
    assert (fab / ".gitignore").read_text() == "custom\n"
