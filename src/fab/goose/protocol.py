"""File protocol between goose and the fabric (plan: "Architecture Decisions").

goose is non-interactive. At the end of every turn it writes **exactly one** signal file in
``<workspace>/.fab/``:

- ``stage_done.json``   ``{"stage": "<stage>", "summary": "...", "stack": "<id>"?}``
- ``questions.json``    ``{"questions": ["...", ...]}``  (1-10 questions; the run pauses)
- ``fix_proposal.json`` ``{"in_scope": bool, "files": ["rel/path", ...], "reason": "..."}``
  (FIX stage only, written *before* editing; the fabric may ask the human for permission)

The fabric validates the file against a JSON schema. A missing or invalid file is a
:class:`ProtocolError`, which the executor answers with one repair turn.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict

from fab.domain.models import Stage

FAB_DIR = ".fab"
HISTORY_DIR = "history"
MAX_SIGNAL_BYTES = 64 * 1024

QUESTIONS = "questions.json"
FIX_PROPOSAL = "fix_proposal.json"
STAGE_DONE = "stage_done.json"
SIGNAL_FILES = (QUESTIONS, FIX_PROPOSAL, STAGE_DONE)

_NON_BLANK = {"type": "string", "pattern": r"\S", "maxLength": 4000}
_SCHEMAS: dict[str, dict[str, Any]] = {
    STAGE_DONE: {
        "type": "object",
        "required": ["stage", "summary"],
        "additionalProperties": False,
        "properties": {
            "stage": {"enum": [s.value for s in Stage]},
            "summary": {"type": "string", "pattern": r"\S", "maxLength": 20_000},
            "stack": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9-]*$"},
        },
    },
    QUESTIONS: {
        "type": "object",
        "required": ["questions"],
        "additionalProperties": False,
        "properties": {
            "questions": {"type": "array", "minItems": 1, "maxItems": 10, "items": _NON_BLANK}
        },
    },
    FIX_PROPOSAL: {
        "type": "object",
        "required": ["in_scope", "files", "reason"],
        "additionalProperties": False,
        "properties": {
            "in_scope": {"type": "boolean"},
            "files": {
                "type": "array",
                "maxItems": 200,
                "items": {"type": "string", "minLength": 1, "maxLength": 500},
            },
            "reason": _NON_BLANK,
        },
    },
}
_VALIDATORS = {name: Draft202012Validator(schema) for name, schema in _SCHEMAS.items()}


class ProtocolError(ValueError):
    """goose did not follow the file protocol; the message is shown to goose in the repair turn."""


class _Signal(BaseModel):
    model_config = ConfigDict(frozen=True)


class StageDone(_Signal):
    summary: str
    stack: str | None = None


class Questions(_Signal):
    questions: list[str]


class FixProposal(_Signal):
    in_scope: bool
    files: list[str]
    reason: str


Signal = StageDone | Questions | FixProposal


def _allowed(stage: Stage) -> tuple[str, ...]:
    return SIGNAL_FILES if stage is Stage.FIX else (QUESTIONS, STAGE_DONE)


def read_signal(workspace: Path, stage: Stage) -> Signal:
    """Read and validate the single signal file goose wrote for ``stage``."""
    fab = workspace / FAB_DIR
    present = [name for name in SIGNAL_FILES if (fab / name).is_file()]
    if not present:
        raise ProtocolError(
            f"no signal file found: write exactly one of {', '.join(_allowed(stage))} in {FAB_DIR}/"
        )
    if len(present) > 1:
        raise ProtocolError(f"found {', '.join(present)}: write exactly one signal file per turn")
    [name] = present
    if name not in _allowed(stage):
        raise ProtocolError(f"{name} is not allowed in stage {stage.value}")

    path = fab / name
    if path.stat().st_size > MAX_SIGNAL_BYTES:
        raise ProtocolError(f"{name} is too large (max {MAX_SIGNAL_BYTES} bytes)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ProtocolError(f"{name}: invalid JSON ({exc})") from None

    errors = sorted(_VALIDATORS[name].iter_errors(data), key=lambda e: list(e.path))
    if errors:
        details = "; ".join(
            f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors[:5]
        )
        raise ProtocolError(f"{name}: {details}")

    if name == STAGE_DONE:
        if data["stage"] != stage.value:
            raise ProtocolError(f"{name}: reports stage {data['stage']}, expected {stage.value}")
        return StageDone(summary=data["summary"].strip(), stack=data.get("stack"))
    if name == QUESTIONS:
        return Questions(questions=[q.strip() for q in data["questions"]])
    for rel in data["files"]:
        p = PurePosixPath(rel)
        if p.is_absolute() or ".." in p.parts:
            raise ProtocolError(
                f"{name}: files must be relative paths inside the workspace: {rel!r}"
            )
    return FixProposal(
        in_scope=data["in_scope"], files=data["files"], reason=data["reason"].strip()
    )


def archive_signals(workspace: Path, *, turn: int) -> None:
    """Move leftover signal files to ``.fab/history/NNN-<name>`` before the next turn."""
    fab = workspace / FAB_DIR
    for name in SIGNAL_FILES:
        src = fab / name
        if src.is_file():
            history = fab / HISTORY_DIR
            history.mkdir(parents=True, exist_ok=True)
            src.replace(history / f"{turn:03d}-{name}")


def protocol_footer(stage: Stage) -> str:
    """Instructions appended to every prompt. Kept short and at the end (plan: risk table)."""
    lines = [
        "",
        "---",
        "## fab protocol (mandatory)",
        "You run non-interactively: nobody can answer you in this session.",
        f"End this turn by writing exactly ONE JSON file in `{FAB_DIR}/`, then stop:",
        f'- `{FAB_DIR}/stage_done.json`: `{{"stage": "{stage.value}", "summary": "<what you did>"'
        + (', "stack": "<stack id>"}`' if stage is Stage.PLAN else "}`"),
        f'- `{FAB_DIR}/questions.json`: `{{"questions": ["..."]}}` if you need answers from the '
        "human to continue (max 10). You will be resumed with the answers.",
    ]
    if stage is Stage.FIX:
        lines.append(
            f'- `{FAB_DIR}/fix_proposal.json`: `{{"in_scope": <bool>, "files": ["<rel path>"], '
            '"reason": "..."}` BEFORE editing anything. Set in_scope=false if the fix changes '
            "anything outside the approved plan. You will be resumed with the decision."
        )
    lines += [
        f"Never write other files in `{FAB_DIR}/`. Never delete or skip tests to make them pass.",
        "",
    ]
    return "\n".join(lines)


def repair_prompt(error: ProtocolError) -> str:
    return (
        "Your previous turn did not follow the fab protocol:\n"
        f"    {error}\n"
        "Do not redo the work. Only write the correct signal file now, as described below."
    )
