"""Domain enumerations (SPEC §3). Kept separate so transitions and models can share them."""

from enum import StrEnum


class Status(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_INPUT = "awaiting_input"
    AWAITING_APPROVAL = "awaiting_approval"
    BUILDING = "building"
    VERIFYING = "verifying"
    FIXING = "fixing"
    DELIVERING = "delivering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Stage(StrEnum):
    INTAKE = "intake"
    PLAN = "plan"
    BUILD = "build"
    VERIFY = "verify"
    FIX = "fix"
    DELIVER = "deliver"


class StageOutcome(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class InteractionKind(StrEnum):
    CLARIFICATION = "clarification"
    PLAN_APPROVAL = "plan_approval"
    SCOPE_EXPANSION = "scope_expansion"
    HIL_FLASH = "hil_flash"


class SourceType(StrEnum):
    PROMPT = "prompt"
    FILE = "file"
    JIRA = "jira"


class DestinationType(StrEnum):
    REPO = "repo"
    LOCAL = "local"


class CheckKind(StrEnum):
    BUILD = "build"
    UNIT = "unit"
    INTEGRATION = "integration"
    E2E = "e2e"
    STATIC = "static"
    HIL = "hil"
