import pytest

from fab.engine.graph import Pending, after_answer, decode_decision, encode_decision


@pytest.mark.parametrize(
    ("approved", "comment", "encoded", "decoded"),
    [
        (True, None, "approve", (True, None)),
        (True, "ignored", "approve", (True, None)),
        (False, None, "reject", (False, None)),
        (False, "  ", "reject", (False, None)),
        (False, "split: the API", "reject: split: the API", (False, "split: the API")),
    ],
)
def test_decision_codec(
    approved: bool, comment: str | None, encoded: str, decoded: tuple[bool, str | None]
) -> None:
    assert encode_decision(approved, comment) == encoded
    assert decode_decision(encoded) == decoded


def pending(kind: str, stage: str) -> Pending:
    return {"interaction_id": "i_abcdefgh", "kind": kind, "stage": stage}


@pytest.mark.parametrize(
    ("kind", "stage", "answer", "expected"),
    [
        ("clarification", "build", "8080", {"route": "build"}),
        ("plan_approval", "plan", "approve", {"route": "build"}),
        ("plan_approval", "plan", "reject: smaller", {"route": "plan", "feedback": "smaller"}),
        ("scope_expansion", "fix", "approve", {"route": "fix", "scope_approved": True}),
        ("scope_expansion", "fix", "reject", {"route": "fail",
                                              "error": "scope expansion denied: no reason"}),
        ("hil_flash", "verify", "approve", {"route": "verify"}),
    ],
)  # fmt: skip
def test_after_answer_routes(
    kind: str, stage: str, answer: str, expected: dict[str, object]
) -> None:
    update = after_answer(pending(kind, stage), answer)

    assert update["pending"] is None
    assert update["resumed"] == {"kind": kind, "stage": stage, "answer": answer}
    assert {k: v for k, v in update.items() if k not in {"pending", "resumed"}} == expected
