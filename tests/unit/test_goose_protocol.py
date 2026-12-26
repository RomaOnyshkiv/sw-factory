import json
from pathlib import Path

import pytest

from fab.domain.models import Stage
from fab.goose.protocol import (
    FAB_DIR,
    FixProposal,
    ProtocolError,
    Questions,
    StageDone,
    archive_signals,
    protocol_footer,
    read_signal,
)


def put(ws: Path, name: str, data: object) -> None:
    (ws / FAB_DIR).mkdir(exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    (ws / FAB_DIR / name).write_text(text)


def test_stage_done(tmp_path: Path) -> None:
    put(tmp_path, "stage_done.json", {"stage": "plan", "summary": "Plan ready", "stack": "python"})

    assert read_signal(tmp_path, Stage.PLAN) == StageDone(summary="Plan ready", stack="python")


def test_questions(tmp_path: Path) -> None:
    put(tmp_path, "questions.json", {"questions": ["Which DB?", "  Auth?  "]})

    assert read_signal(tmp_path, Stage.BUILD) == Questions(questions=["Which DB?", "Auth?"])


def test_fix_proposal_only_in_fix_stage(tmp_path: Path) -> None:
    proposal = {"in_scope": False, "files": ["src/db.py"], "reason": "schema bug"}
    put(tmp_path, "fix_proposal.json", proposal)

    assert read_signal(tmp_path, Stage.FIX) == FixProposal(
        in_scope=False, files=["src/db.py"], reason="schema bug"
    )
    with pytest.raises(ProtocolError, match="not allowed in stage build"):
        read_signal(tmp_path, Stage.BUILD)


def test_no_signal_is_protocol_error(tmp_path: Path) -> None:
    with pytest.raises(ProtocolError, match="no signal file"):
        read_signal(tmp_path, Stage.PLAN)


def test_more_than_one_signal_is_error(tmp_path: Path) -> None:
    put(tmp_path, "questions.json", {"questions": ["x?"]})
    put(tmp_path, "stage_done.json", {"stage": "plan", "summary": "done"})

    with pytest.raises(ProtocolError, match="exactly one"):
        read_signal(tmp_path, Stage.PLAN)


@pytest.mark.parametrize(
    ("name", "payload", "match"),
    [
        ("stage_done.json", "{not json", "invalid JSON"),
        ("stage_done.json", {"stage": "plan"}, "summary"),
        ("stage_done.json", {"stage": "build", "summary": "x"}, "stage build, expected plan"),
        ("stage_done.json", {"stage": "plan", "summary": "x", "stack": "Bad!"}, "stack"),
        ("stage_done.json", {"stage": "plan", "summary": "x", "extra": 1}, "extra"),
        ("questions.json", {"questions": []}, "questions"),
        ("questions.json", {"questions": ["   "]}, "questions"),
        ("questions.json", {"questions": [f"q{n}?" for n in range(11)]}, "questions"),
        ("questions.json", ["not", "an", "object"], "object"),
    ],
)
def test_invalid_payloads(tmp_path: Path, name: str, payload: object, match: str) -> None:
    put(tmp_path, name, payload)

    with pytest.raises(ProtocolError, match=match):
        read_signal(tmp_path, Stage.PLAN)


@pytest.mark.parametrize("bad", ["/etc/passwd", "../outside.py", "a/../../b", ""])
def test_fix_proposal_files_must_stay_in_workspace(tmp_path: Path, bad: str) -> None:
    put(tmp_path, "fix_proposal.json", {"in_scope": True, "files": [bad], "reason": "x"})

    with pytest.raises(ProtocolError, match="files"):
        read_signal(tmp_path, Stage.FIX)


def test_oversized_signal_rejected(tmp_path: Path) -> None:
    put(tmp_path, "stage_done.json", {"stage": "plan", "summary": "x" * 70_000})

    with pytest.raises(ProtocolError, match="too large"):
        read_signal(tmp_path, Stage.PLAN)


def test_archive_moves_signals_to_history(tmp_path: Path) -> None:
    put(tmp_path, "questions.json", {"questions": ["x?"]})
    put(tmp_path, "stage_done.json", {"stage": "plan", "summary": "s"})

    archive_signals(tmp_path, turn=3)
    archive_signals(tmp_path, turn=4)  # nothing left: no-op

    fab = tmp_path / FAB_DIR
    assert not (fab / "questions.json").exists() and not (fab / "stage_done.json").exists()
    assert sorted(p.name for p in (fab / "history").iterdir()) == [
        "003-questions.json", "003-stage_done.json",
    ]  # fmt: skip


@pytest.mark.parametrize("stage", list(Stage))
def test_footer_names_the_files_allowed_in_stage(stage: Stage) -> None:
    footer = protocol_footer(stage)

    assert ".fab/stage_done.json" in footer and ".fab/questions.json" in footer
    assert (".fab/fix_proposal.json" in footer) is (stage is Stage.FIX)
    assert f'"stage": "{stage.value}"' in footer
