"""Stack profiles (SPEC §3a): what the factory knows about building and checking one target stack.

A profile is pure: it inspects a workspace and returns *planned* checks (:class:`CheckSpec`).
Running them is the job of :mod:`fab.engine.checks`, which turns each spec into a recorded
:class:`fab.domain.models.Check`.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from fab.domain.enums import CheckKind

CHECK_ORDER: tuple[CheckKind, ...] = (
    CheckKind.BUILD,
    CheckKind.UNIT,
    CheckKind.INTEGRATION,
    CheckKind.E2E,
    CheckKind.STATIC,
    CheckKind.HIL,
)


class CheckSpec(BaseModel):
    """One command the verify/build gate will run, as an argument vector (never a shell string)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    kind: CheckKind
    command: tuple[str, ...] = Field(min_length=1)
    ok_exit_codes: tuple[int, ...] = Field(default=(0,), min_length=1)
    timeout_s: float | None = Field(default=None, gt=0)
    """``None`` = the runner's default (``FAB_STAGE_TIMEOUT_MIN``)."""


@dataclass(frozen=True)
class HilSteps:
    """What a profile's optional ``hil(workspace, port)`` hook returns (SPEC §2a, T31).

    ``checks`` (kind ``hil``) write to the board and test on it; ``files`` are everything they
    put on it. The engine shows both, with sha256s, in the ``hil_flash`` approval and runs the
    checks only for exactly what was approved.
    """

    checks: list[CheckSpec]
    files: list[Path]


@runtime_checkable
class StackProfile(Protocol):
    id: str
    toolchain: tuple[str, ...]
    """Binaries that must be on PATH for this stack's checks to run."""

    def detect(self, workspace: Path) -> bool: ...

    def checks(self, workspace: Path) -> list[CheckSpec]:
        """Planned checks, in :data:`CHECK_ORDER` (build first, static analysis last)."""
        ...

    def prompt_context(self) -> str:
        """Stack-specific guidance injected into goose prompts."""
        ...


@dataclass(frozen=True)
class DoctorReport:
    stack: str
    present: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing


Which = Callable[[str], str | None]


def doctor(profile: StackProfile, which: Which = shutil.which) -> DoctorReport:
    """Which of the profile's toolchain binaries are available (``fab --doctor``)."""
    present = tuple(tool for tool in profile.toolchain if which(tool))
    missing = tuple(tool for tool in profile.toolchain if tool not in present)
    return DoctorReport(stack=profile.id, present=present, missing=missing)


def ordered(specs: list[CheckSpec]) -> list[CheckSpec]:
    """Stable sort by :data:`CHECK_ORDER`, so profiles can't run static analysis before build."""
    return sorted(specs, key=lambda spec: CHECK_ORDER.index(spec.kind))
