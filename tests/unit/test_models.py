import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from fab.domain.models import (
    Check,
    CheckKind,
    Destination,
    DestinationType,
    Event,
    Interaction,
    InteractionKind,
    Run,
    Source,
    SourceType,
    Stage,
    Status,
    Task,
    new_id,
)
from fab.domain.transitions import InvalidTransition

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def prompt_task(**kw: object) -> Task:
    return Task.new(
        source=Source.prompt("Add CSV export to the reports page"),
        destination=Destination.local("/srv/app"),
        owner="roma",
        now=T0,
        **kw,  # type: ignore[arg-type]
    )


# --- ids --------------------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["t", "r", "i", "e"])
def test_new_id_format(prefix: str) -> None:
    assert re.fullmatch(rf"{prefix}_[a-z0-9]{{8}}", new_id(prefix))


def test_new_id_unique() -> None:
    assert len({new_id("t") for _ in range(2000)}) == 2000


def test_new_id_rejects_unknown_prefix() -> None:
    with pytest.raises(ValueError, match="prefix"):
        new_id("x")


# --- Source -----------------------------------------------------------------------------------


def test_prompt_source_strips_and_requires_text() -> None:
    assert Source.prompt("  do it  ").ref == "do it"
    with pytest.raises(ValidationError):
        Source.prompt("   ")


def test_file_source_requires_absolute_path() -> None:
    assert Source.file("/abs/req.md").ref == "/abs/req.md"
    with pytest.raises(ValidationError, match="absolute"):
        Source.file("rel/req.md")


def test_jira_source_normalises_key() -> None:
    src = Source.jira("https://acme.atlassian.net/browse/abc-12")

    assert (src.type, src.ref, src.jira_key) == (SourceType.JIRA, "ABC-12", "ABC-12")


def test_non_jira_source_has_no_key() -> None:
    assert Source.prompt("x").jira_key is None


# --- Destination ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/RomaOnyshkiv/sw-factory",
        "https://github.com/RomaOnyshkiv/sw-factory.git",
        "https://github.com/RomaOnyshkiv/sw-factory/",
        "git@github.com:RomaOnyshkiv/sw-factory.git",
    ],
)
def test_repo_destination_normalised(url: str) -> None:
    dest = Destination.repo(url)

    assert dest.type is DestinationType.REPO
    assert dest.value == "https://github.com/RomaOnyshkiv/sw-factory"
    assert dest.repo_slug == "RomaOnyshkiv/sw-factory"


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/a/b",
        "https://github.com/only-owner",
        "http://github.com/a/b",
        "https://github.com/a/b/tree/main",
        "file:///tmp/x",
    ],
)
def test_repo_destination_rejects_non_github(url: str) -> None:
    with pytest.raises(ValidationError, match="GitHub"):
        Destination.repo(url)


def test_local_destination_requires_absolute_path() -> None:
    assert Destination.local("/home/pi/app").value == "/home/pi/app"
    assert Destination.local("/home/pi/app").repo_slug is None
    with pytest.raises(ValidationError, match="absolute"):
        Destination.local("app")


# --- Task -------------------------------------------------------------------------------------


def test_new_task_defaults() -> None:
    task = prompt_task()

    assert task.status is Status.QUEUED
    assert re.fullmatch(r"t_[a-z0-9]{8}", task.id)
    assert task.short_name == "add csv export reports page"
    assert task.created_at == task.updated_at == T0
    assert (task.stack, task.stack_forced, task.current_run_id) == (None, False, None)
    assert (task.branch, task.pr_url) == (None, None)


def test_new_task_from_jira_uses_key_as_short_name() -> None:
    task = Task.new(
        source=Source.jira("ABC-7"),
        destination=Destination.repo("https://github.com/a/b"),
        owner="roma",
        summary="Login page",
        now=T0,
    )

    assert task.short_name == "ABC-7"


def test_forced_stack_is_recorded() -> None:
    task = prompt_task(stack="esp32-idf")

    assert (task.stack, task.stack_forced) == ("esp32-idf", True)


def test_invalid_stack_id_rejected() -> None:
    with pytest.raises(ValidationError):
        prompt_task(stack="Not Valid")


def test_with_status_returns_updated_copy() -> None:
    task = prompt_task()
    later = T0 + timedelta(minutes=1)

    moved = task.with_status(Status.PLANNING, now=later)

    assert (moved.status, moved.updated_at) == (Status.PLANNING, later)
    assert task.status is Status.QUEUED  # original untouched


def test_with_status_rejects_illegal_move() -> None:
    with pytest.raises(InvalidTransition):
        prompt_task().with_status(Status.COMPLETED)


def test_models_are_immutable() -> None:
    task = prompt_task()

    with pytest.raises(ValidationError):
        task.status = Status.PLANNING  # type: ignore[misc]


def test_task_json_round_trip() -> None:
    task = prompt_task(stack="python")

    assert Task.model_validate(task.model_dump(mode="json")) == task


# --- Run / Check ------------------------------------------------------------------------------


def test_new_run() -> None:
    run = Run.new(task_id="t_abcdefgh", attempt_no=1, now=T0)

    assert re.fullmatch(r"r_[a-z0-9]{8}", run.id)
    assert (run.fix_attempts, run.checks, run.artifacts, run.stage_history) == (0, [], [], [])


def test_attempt_no_starts_at_one() -> None:
    with pytest.raises(ValidationError):
        Run.new(task_id="t_abcdefgh", attempt_no=0)


def test_check_passed() -> None:
    ok = Check(name="pytest", kind=CheckKind.UNIT, command=["pytest"], exit_code=0, duration_s=1.2)
    bad = ok.model_copy(update={"exit_code": 1})

    assert ok.passed and not bad.passed


def test_check_kinds_match_spec() -> None:
    assert {k.value for k in CheckKind} == {
        "build", "unit", "integration", "e2e", "static", "hil",
    }  # fmt: skip


def test_check_command_is_argument_list() -> None:
    with pytest.raises(ValidationError):
        Check(name="x", kind=CheckKind.UNIT, command="pytest -q", exit_code=0, duration_s=0)  # type: ignore[arg-type]


# --- Interaction ------------------------------------------------------------------------------


def test_clarification_needs_questions() -> None:
    with pytest.raises(ValidationError, match="question"):
        Interaction.new(
            task_id="t_abcdefgh", run_id="r_abcdefgh", kind=InteractionKind.CLARIFICATION,
            stage=Stage.PLAN, questions=[],
        )  # fmt: skip


def test_answer_interaction_once() -> None:
    it = Interaction.new(
        task_id="t_abcdefgh", run_id="r_abcdefgh", kind=InteractionKind.CLARIFICATION,
        stage=Stage.BUILD, questions=["Which DB?"], now=T0,
    )  # fmt: skip
    later = T0 + timedelta(minutes=5)

    done = it.answered("Postgres", by="roma", now=later)

    assert (done.answer, done.answered_by, done.answered_at) == ("Postgres", "roma", later)
    assert done.is_open is False and it.is_open is True
    with pytest.raises(ValueError, match="already answered"):
        done.answered("MySQL", by="roma")


def test_empty_answer_rejected() -> None:
    it = Interaction.new(
        task_id="t_abcdefgh", run_id="r_abcdefgh", kind=InteractionKind.PLAN_APPROVAL,
        stage=Stage.PLAN,
    )  # fmt: skip

    with pytest.raises(ValueError, match="empty"):
        it.answered("  ", by="roma")


def test_stage_values() -> None:
    assert [s.value for s in Stage] == ["intake", "plan", "build", "verify", "fix", "deliver"]


# --- Event ------------------------------------------------------------------------------------


def test_event_new() -> None:
    ev = Event.new(task_id="t_abcdefgh", type="status_changed", payload={"to": "planning"}, now=T0)

    assert re.fullmatch(r"e_[a-z0-9]{8}", ev.id)
    assert (ev.run_id, ev.ts, ev.payload) == (None, T0, {"to": "planning"})


def test_naive_datetimes_rejected() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        Event.new(task_id="t_abcdefgh", type="x", now=datetime(2026, 1, 1))  # noqa: DTZ001


def test_workspace_path_is_path() -> None:
    run = Run.new(task_id="t_abcdefgh", attempt_no=1).model_copy(
        update={"workspace_path": Path("/w/t/r")}
    )

    assert run.workspace_path == Path("/w/t/r")


def test_revalidating_existing_models_is_identity() -> None:
    src, dest = Source.prompt("x"), Destination.local("/srv/app")

    assert Source.model_validate(src) == src
    assert Destination.model_validate(dest) == dest


@pytest.mark.parametrize("model", [Source, Destination])
def test_non_string_ref_rejected(model: type[Source] | type[Destination]) -> None:
    field = "ref" if model is Source else "value"
    kind = "prompt" if model is Source else "local"

    with pytest.raises(ValidationError):
        model.model_validate({"type": kind, field: 123})


def test_utc_now_is_aware_and_millisecond_precise() -> None:
    from fab.domain.models import utc_now

    now = utc_now()

    assert now.tzinfo is UTC
    assert now.microsecond % 1000 == 0
