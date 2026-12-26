import pytest

from fab.domain.naming import (
    BRANCH_MAX_LEN,
    branch_name,
    parse_jira_key,
    short_name,
    to_snake,
)

# --- to_snake ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Add CSV export to reports", "add_csv_export_to_reports"),
        ("  Fix: login -- crash!! on iOS 17 ", "fix_login_crash_on_ios_17"),
        ("Café déjà vu", "cafe_deja_vu"),
        ("ESP32 BLE thermometer", "esp32_ble_thermometer"),
        ("snake_case_already", "snake_case_already"),
        ("日本語 only", "only"),
    ],
)
def test_to_snake(text: str, expected: str) -> None:
    assert to_snake(text) == expected


def test_to_snake_limits_words() -> None:
    words = " ".join(f"w{i}" for i in range(15))

    assert to_snake(words, max_words=10) == "_".join(f"w{i}" for i in range(10))


def test_to_snake_empty_when_nothing_usable() -> None:
    assert to_snake("!!! ??? 日本") == ""


# --- branch_name ------------------------------------------------------------------------------


def test_branch_without_jira() -> None:
    assert branch_name("Add CSV export to reports") == "feature/add_csv_export_to_reports"


def test_branch_with_jira_key() -> None:
    assert branch_name("Add user login", jira_key="abc-123") == "feature/ABC-123-add_user_login"


def test_branch_caps_summary_at_ten_words() -> None:
    summary = "one two three four five six seven eight nine ten eleven twelve"

    assert branch_name(summary) == "feature/one_two_three_four_five_six_seven_eight_nine_ten"


def test_branch_never_exceeds_max_len_and_cuts_on_word_boundary() -> None:
    summary = " ".join(["internationalization"] * 10)

    name = branch_name(summary, jira_key="PROJ-99999")

    assert len(name) <= BRANCH_MAX_LEN
    assert not name.endswith("_")
    assert name.removeprefix("feature/PROJ-99999-").split("_") == ["internationalization"] * 3


def test_branch_hard_cuts_a_single_overlong_word() -> None:
    name = branch_name("x" * 150)

    assert name == "feature/" + "x" * (BRANCH_MAX_LEN - len("feature/"))


def test_branch_with_jira_and_empty_summary_uses_key_only() -> None:
    assert branch_name("???", jira_key="ABC-1") == "feature/ABC-1"


def test_branch_without_jira_and_empty_summary_is_error() -> None:
    with pytest.raises(ValueError, match="summary"):
        branch_name("!!!")


def test_branch_rejects_invalid_jira_key() -> None:
    with pytest.raises(ValueError, match="Jira key"):
        branch_name("x", jira_key="not a key")


# --- short_name -------------------------------------------------------------------------------


def test_short_name_from_jira_is_key() -> None:
    assert short_name("Whatever the title", jira_key="abc-123") == "ABC-123"


def test_short_name_drops_stopwords_and_caps_at_five_words() -> None:
    assert short_name("Add CSV export to the reports page for admins") == (
        "add csv export reports page"
    )


def test_short_name_keeps_stopwords_if_nothing_else() -> None:
    assert short_name("To the of") == "to the of"


def test_short_name_fallback_when_empty() -> None:
    assert short_name("???") == "untitled task"


# --- parse_jira_key ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "key"),
    [
        ("ABC-123", "ABC-123"),
        ("abc-123", "ABC-123"),
        ("PROJ_X2-7", "PROJ_X2-7"),
        ("https://acme.atlassian.net/browse/ABC-123", "ABC-123"),
        ("https://acme.atlassian.net/browse/ABC-123?focusedCommentId=1", "ABC-123"),
        (
            "https://acme.atlassian.net/jira/software/projects/ABC/boards/1?selectedIssue=ABC-42",
            "ABC-42",
        ),
        ("https://jira.example.com/projects/ABC/issues/ABC-9", "ABC-9"),
    ],
)
def test_parse_jira_key(ref: str, key: str) -> None:
    assert parse_jira_key(ref) == key


@pytest.mark.parametrize("ref", ["", "123", "ABC", "ABC-", "-12", "1BC-12", "https://example.com/"])
def test_parse_jira_key_rejects(ref: str) -> None:
    with pytest.raises(ValueError, match="Jira"):
        parse_jira_key(ref)
