import itertools

import pytest

from fab.domain.models import InteractionKind, Status
from fab.domain.transitions import (
    HUMAN_WAIT,
    TERMINAL,
    InvalidTransition,
    assert_transition,
    can_transition,
    waiting_status_for,
)

S = Status

# Contract from SPEC §1 (flow) and §3 (statuses). Duplicated on purpose: this is the spec,
# the table in fab.domain.transitions is the implementation.
ACTIVE = [
    S.QUEUED, S.PLANNING, S.AWAITING_INPUT, S.AWAITING_APPROVAL,
    S.BUILDING, S.VERIFYING, S.FIXING, S.DELIVERING,
]  # fmt: skip
EXPECTED: set[tuple[Status, Status]] = {
    (S.QUEUED, S.PLANNING),
    (S.PLANNING, S.AWAITING_INPUT),
    (S.PLANNING, S.AWAITING_APPROVAL),       # plan ready
    (S.AWAITING_INPUT, S.PLANNING),          # clarification answered during PLAN
    (S.AWAITING_INPUT, S.BUILDING),          # ... during BUILD
    (S.AWAITING_INPUT, S.FIXING),            # ... during FIX
    (S.AWAITING_APPROVAL, S.PLANNING),       # plan rejected with feedback
    (S.AWAITING_APPROVAL, S.BUILDING),       # plan approved
    (S.AWAITING_APPROVAL, S.FIXING),         # scope expansion approved
    (S.AWAITING_APPROVAL, S.VERIFYING),      # hil_flash answered
    (S.BUILDING, S.AWAITING_INPUT),
    (S.BUILDING, S.VERIFYING),               # unit tests green
    (S.VERIFYING, S.FIXING),
    (S.VERIFYING, S.DELIVERING),
    (S.VERIFYING, S.AWAITING_APPROVAL),      # hil_flash permission
    (S.FIXING, S.AWAITING_INPUT),
    (S.FIXING, S.AWAITING_APPROVAL),         # scope expansion permission
    (S.FIXING, S.VERIFYING),
    (S.DELIVERING, S.COMPLETED),
    (S.FAILED, S.QUEUED),                    # retry -> new run
    (S.CANCELLED, S.QUEUED),                 # retry -> new run
} | {(a, S.FAILED) for a in ACTIVE} | {(a, S.CANCELLED) for a in ACTIVE}  # fmt: skip


@pytest.mark.parametrize(("src", "dst"), list(itertools.product(Status, Status)))
def test_transition_matrix_matches_spec(src: Status, dst: Status) -> None:
    assert can_transition(src, dst) is ((src, dst) in EXPECTED)


def test_assert_transition_raises_with_both_states() -> None:
    with pytest.raises(InvalidTransition, match="completed -> building"):
        assert_transition(S.COMPLETED, S.BUILDING)


def test_assert_transition_passes_for_legal_move() -> None:
    assert_transition(S.QUEUED, S.PLANNING)


def test_terminal_and_waiting_sets() -> None:
    assert {S.COMPLETED, S.FAILED, S.CANCELLED} == TERMINAL
    assert {S.AWAITING_INPUT, S.AWAITING_APPROVAL} == HUMAN_WAIT


def test_completed_is_final() -> None:
    assert not any(can_transition(S.COMPLETED, dst) for dst in Status)


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        (InteractionKind.CLARIFICATION, S.AWAITING_INPUT),
        (InteractionKind.PLAN_APPROVAL, S.AWAITING_APPROVAL),
        (InteractionKind.SCOPE_EXPANSION, S.AWAITING_APPROVAL),
        (InteractionKind.HIL_FLASH, S.AWAITING_APPROVAL),
    ],
)
def test_waiting_status_for_interaction(kind: InteractionKind, status: Status) -> None:
    assert waiting_status_for(kind) is status
