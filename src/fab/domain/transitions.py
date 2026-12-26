"""Task status machine (SPEC §1 flow, §3 statuses). The single table of legal moves."""

from fab.domain.enums import InteractionKind, Status

S = Status

TERMINAL: frozenset[Status] = frozenset({S.COMPLETED, S.FAILED, S.CANCELLED})
HUMAN_WAIT: frozenset[Status] = frozenset({S.AWAITING_INPUT, S.AWAITING_APPROVAL})
"""Statuses where the run waits for a person; such tasks don't hold a worker slot."""

_FORWARD: dict[Status, frozenset[Status]] = {
    S.QUEUED: frozenset({S.PLANNING}),
    S.PLANNING: frozenset({S.AWAITING_INPUT, S.AWAITING_APPROVAL}),
    # Answer resumes the stage that asked.
    S.AWAITING_INPUT: frozenset({S.PLANNING, S.BUILDING, S.FIXING}),
    # plan rejected -> PLANNING, plan approved -> BUILDING,
    # scope expansion approved -> FIXING, hil_flash answered -> VERIFYING.
    S.AWAITING_APPROVAL: frozenset({S.PLANNING, S.BUILDING, S.FIXING, S.VERIFYING}),
    S.BUILDING: frozenset({S.AWAITING_INPUT, S.VERIFYING}),
    S.VERIFYING: frozenset({S.FIXING, S.DELIVERING, S.AWAITING_APPROVAL}),
    S.FIXING: frozenset({S.AWAITING_INPUT, S.AWAITING_APPROVAL, S.VERIFYING}),
    S.DELIVERING: frozenset({S.COMPLETED}),
    # Retry starts a new run on the same task.
    S.FAILED: frozenset({S.QUEUED}),
    S.CANCELLED: frozenset({S.QUEUED}),
    S.COMPLETED: frozenset(),
}

TRANSITIONS: dict[Status, frozenset[Status]] = {
    src: dsts | (frozenset() if src in TERMINAL else frozenset({S.FAILED, S.CANCELLED}))
    for src, dsts in _FORWARD.items()
}


class InvalidTransition(ValueError):
    def __init__(self, src: Status, dst: Status) -> None:
        super().__init__(f"illegal status transition: {src.value} -> {dst.value}")
        self.src, self.dst = src, dst


def can_transition(src: Status, dst: Status) -> bool:
    return dst in TRANSITIONS[src]


def assert_transition(src: Status, dst: Status) -> None:
    if not can_transition(src, dst):
        raise InvalidTransition(src, dst)


def waiting_status_for(kind: InteractionKind) -> Status:
    """Status a task sits in while an interaction of ``kind`` is open."""
    return S.AWAITING_INPUT if kind is InteractionKind.CLARIFICATION else S.AWAITING_APPROVAL
