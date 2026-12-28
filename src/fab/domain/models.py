"""Domain models (SPEC §3 "Data model"). Immutable; persistence mapping lives in fab.db."""

from __future__ import annotations

import re
import secrets
import string
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from fab.domain.enums import (
    CheckKind,
    DestinationType,
    InteractionKind,
    SourceType,
    Stage,
    StageOutcome,
    Status,
)
from fab.domain.naming import parse_jira_key, short_name
from fab.domain.transitions import assert_transition

__all__ = [
    "Artifact",
    "Check",
    "CheckKind",
    "Destination",
    "DestinationType",
    "Event",
    "Interaction",
    "InteractionKind",
    "Run",
    "Source",
    "SourceType",
    "Stage",
    "StageOutcome",
    "StageRecord",
    "Status",
    "Task",
    "new_id",
    "utc_now",
]

ID_PREFIXES = frozenset({"t", "r", "i", "e"})  # task, run, interaction, event
_ID_ALPHABET = string.ascii_lowercase + string.digits
_GITHUB = re.compile(
    r"^(?:https://github\.com/|git@github\.com:)"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)

StackId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$")]
Id = Annotated[str, StringConstraints(pattern=r"^[trie]_[a-z0-9]{8}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def new_id(prefix: str) -> str:
    """Random, URL-safe id such as ``t_7k2m9q4a`` (36^8 ≈ 2.8e12 space)."""
    if prefix not in ID_PREFIXES:
        raise ValueError(f"unknown id prefix {prefix!r}")
    return f"{prefix}_{''.join(secrets.choice(_ID_ALPHABET) for _ in range(8))}"


def utc_now() -> datetime:
    """Current UTC time truncated to milliseconds, the precision MongoDB stores."""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _require_absolute(path: str) -> str:
    if not PurePosixPath(path).is_absolute():
        raise ValueError(f"must be an absolute path: {path!r}")
    return path


# --- requirements source / destination -------------------------------------------------------


class Source(_Model):
    type: SourceType
    ref: str = Field(min_length=1)
    """Prompt text, absolute file path, or normalised Jira key."""
    content_hash: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        kind, ref = data.get("type"), data.get("ref")
        if isinstance(ref, str):
            if kind == SourceType.PROMPT:
                ref = ref.strip()
            elif kind == SourceType.FILE:
                ref = _require_absolute(ref)
            elif kind == SourceType.JIRA:
                ref = parse_jira_key(ref)
        return {**data, "ref": ref}

    @classmethod
    def prompt(cls, text: str) -> Self:
        return cls(type=SourceType.PROMPT, ref=text)

    @classmethod
    def file(cls, path: str) -> Self:
        return cls(type=SourceType.FILE, ref=path)

    @classmethod
    def jira(cls, ref: str) -> Self:
        return cls(type=SourceType.JIRA, ref=ref)

    @property
    def jira_key(self) -> str | None:
        return self.ref if self.type is SourceType.JIRA else None


class Destination(_Model):
    type: DestinationType
    value: str
    """Normalised ``https://github.com/<owner>/<repo>`` or an absolute local path."""

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        kind, value = data.get("type"), data.get("value")
        if isinstance(value, str):
            if kind == DestinationType.REPO:
                match = _GITHUB.match(value.strip())
                if not match:
                    raise ValueError(
                        "only GitHub repositories are supported in v1: "
                        "https://github.com/<owner>/<repo> or git@github.com:<owner>/<repo>.git"
                    )
                value = f"https://github.com/{match['owner']}/{match['repo']}"
            elif kind == DestinationType.LOCAL:
                value = _require_absolute(value)
        return {**data, "value": value}

    @classmethod
    def repo(cls, url: str) -> Self:
        return cls(type=DestinationType.REPO, value=url)

    @classmethod
    def local(cls, path: str) -> Self:
        return cls(type=DestinationType.LOCAL, value=path)

    @property
    def repo_slug(self) -> str | None:
        """``owner/repo`` for repo destinations."""
        if self.type is not DestinationType.REPO:
            return None
        return self.value.removeprefix("https://github.com/")


# --- task -------------------------------------------------------------------------------------


class Task(_Model):
    id: Id
    short_name: str = Field(min_length=1)
    summary: str | None = None
    """The submitter's ``--summary``, if any: the branch name is made from it (SPEC §2)."""
    source: Source
    destination: Destination
    owner: str = Field(min_length=1)
    status: Status = Status.QUEUED
    stack: StackId | None = None
    stack_forced: bool = False
    current_run_id: Id | None = None
    branch: str | None = None
    pr_url: str | None = None
    # --- worker coordination (SPEC §5 engine/worker.py) ---
    claimed_by: str | None = None
    """Worker currently driving the task's run; valid until ``claimed_until``."""
    claimed_until: AwareDatetime | None = None
    pending_resume: bool = False
    """The open question/approval was answered: a worker should resume the run."""
    cancel_requested_by: str | None = None
    """Someone asked to cancel; the worker stops goose and the run ends ``cancelled``."""
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @classmethod
    def new(
        cls,
        *,
        source: Source,
        destination: Destination,
        owner: str,
        summary: str | None = None,
        stack: str | None = None,
        now: datetime | None = None,
    ) -> Self:
        ts = now or utc_now()
        given = summary.strip() if summary and summary.strip() else None
        if summary is None:
            summary = (
                PurePosixPath(source.ref).stem.replace("-", " ")
                if source.type is SourceType.FILE
                else source.ref.splitlines()[0]
            )
        return cls(
            id=new_id("t"),
            short_name=short_name(summary, jira_key=source.jira_key),
            summary=given,
            source=source,
            destination=destination,
            owner=owner,
            stack=stack,
            stack_forced=stack is not None,
            created_at=ts,
            updated_at=ts,
        )

    def with_status(self, status: Status, *, now: datetime | None = None) -> Self:
        """Copy in ``status``; raises :class:`InvalidTransition` for an illegal move."""
        assert_transition(self.status, status)
        return self.model_copy(update={"status": status, "updated_at": now or utc_now()})


# --- run --------------------------------------------------------------------------------------


class StageRecord(_Model):
    stage: Stage
    outcome: StageOutcome = StageOutcome.RUNNING
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None


class Check(_Model):
    name: str = Field(min_length=1)
    kind: CheckKind
    command: list[str] = Field(min_length=1)
    """Argument vector; never a shell string (SPEC §8)."""
    exit_code: int
    ok_exit_codes: list[int] = Field(default_factory=lambda: [0], min_length=1)
    """Exit codes that count as a pass, e.g. pytest's 5 ("no tests collected") for optional
    suites."""
    duration_s: float = Field(ge=0)
    log_tail: str = ""

    @property
    def passed(self) -> bool:
        return self.exit_code in self.ok_exit_codes


class Artifact(_Model):
    name: str = Field(min_length=1)
    path: str
    sha256: Sha256
    size: int = Field(ge=0)


class FixProposalRecord(_Model):
    """What goose proposed before editing in FIX (SPEC §3 "Scope check")."""

    attempt: int = Field(ge=1)
    in_scope: bool
    files: list[str] = Field(default_factory=list)
    reason: str
    approved: bool = False
    """The human approved this out-of-scope proposal (in-scope ones need no approval)."""
    created_at: AwareDatetime

    @property
    def accepted(self) -> bool:
        return self.in_scope or self.approved


class Run(_Model):
    id: Id
    task_id: Id
    attempt_no: int = Field(ge=1)
    fix_attempts: int = Field(default=0, ge=0)
    stage_history: list[StageRecord] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
    workspace_path: PurePosixPath | None = None
    goose_sessions: list[str] = Field(default_factory=list)
    fix_proposals: list[FixProposalRecord] = Field(default_factory=list)
    fix_trees: dict[str, str] = Field(default_factory=dict)
    """Fix attempt number -> git tree id of the workspace when the attempt began (file check)."""
    base_commit: str | None = None
    verified_tree: str | None = None
    """The workspace tree (build outputs excluded) whose checks passed when VERIFY asked for a
    flash approval: re-entered on that same tree, VERIFY does not run them again (T31/T33)."""
    """Commit the run's feature branch was created from."""
    error: str | None = None
    created_at: AwareDatetime

    def fix_proposal(self, attempt: int) -> FixProposalRecord | None:
        """The latest proposal made in fix attempt ``attempt``."""
        found = [p for p in self.fix_proposals if p.attempt == attempt]
        return found[-1] if found else None

    @classmethod
    def new(cls, *, task_id: str, attempt_no: int, now: datetime | None = None) -> Self:
        return cls(
            id=new_id("r"), task_id=task_id, attempt_no=attempt_no, created_at=now or utc_now()
        )


# --- human interactions -----------------------------------------------------------------------


class Interaction(_Model):
    id: Id
    task_id: Id
    run_id: Id
    kind: InteractionKind
    stage: Stage
    """Stage that asked; the answer resumes it."""
    questions: list[str] = Field(default_factory=list)
    context: str | None = None
    """What the human is approving: plan summary, fix proposal, flash target, ..."""
    answer: str | None = None
    answered_by: str | None = None
    created_at: AwareDatetime
    answered_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _questions_for_clarification(self) -> Self:
        if self.kind is InteractionKind.CLARIFICATION and not self.questions:
            raise ValueError("a clarification needs at least one question")
        return self

    @classmethod
    def new(
        cls,
        *,
        task_id: str,
        run_id: str,
        kind: InteractionKind,
        stage: Stage,
        questions: list[str] | None = None,
        context: str | None = None,
        now: datetime | None = None,
    ) -> Self:
        return cls(
            id=new_id("i"),
            task_id=task_id,
            run_id=run_id,
            kind=kind,
            stage=stage,
            questions=questions or [],
            context=context,
            created_at=now or utc_now(),
        )

    @property
    def is_open(self) -> bool:
        return self.answered_at is None

    def answered(self, answer: str, *, by: str, now: datetime | None = None) -> Self:
        if not self.is_open:
            raise ValueError(f"interaction {self.id} already answered")
        if not answer.strip():
            raise ValueError("empty answer")
        return self.model_copy(
            update={"answer": answer.strip(), "answered_by": by, "answered_at": now or utc_now()}
        )


# --- audit events -----------------------------------------------------------------------------


class Event(_Model):
    id: Id
    task_id: Id
    run_id: Id | None = None
    type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: AwareDatetime

    @classmethod
    def new(
        cls,
        *,
        task_id: str,
        type: str,  # noqa: A002 - mirrors the stored field name
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> Self:
        return cls(
            id=new_id("e"),
            task_id=task_id,
            run_id=run_id,
            type=type,
            payload=payload or {},
            ts=now or utc_now(),
        )
