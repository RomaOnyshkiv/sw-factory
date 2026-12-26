"""Short names and delivery branch names (SPEC §1 US-1, US-5)."""

import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

BRANCH_PREFIX = "feature/"
BRANCH_MAX_LEN = 100
BRANCH_MAX_WORDS = 10
SHORT_NAME_MAX_WORDS = 5
UNTITLED = "untitled task"

_JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-[1-9][0-9]*$")
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "to", "of", "for", "and", "or", "in", "on", "at", "by",
        "with", "from", "into", "onto", "is", "are", "be", "as", "it", "its", "this", "that",
    }
)  # fmt: skip


def _words(text: str) -> list[str]:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return [w for w in re.split(r"[^a-z0-9]+", ascii_text.lower()) if w]


def to_snake(text: str, max_words: int | None = None) -> str:
    """ASCII lowercase snake_case of ``text``, keeping at most ``max_words`` words."""
    return "_".join(_words(text)[:max_words])


def parse_jira_key(ref: str) -> str:
    """Extract an issue key from ``ABC-123`` or a Jira issue/board URL."""
    candidates: list[str] = []
    if "://" in ref:
        parts = urlsplit(ref)
        candidates += parse_qs(parts.query).get("selectedIssue", [])
        candidates += reversed([seg for seg in parts.path.split("/") if seg])
    else:
        candidates.append(ref.strip())
    for candidate in candidates:
        key = candidate.upper()
        if _JIRA_KEY.match(key):
            return key
    raise ValueError(f"not a Jira key or issue URL: {ref!r}")


def branch_name(summary: str, jira_key: str | None = None) -> str:
    """``feature/<KEY>-<snake>`` or ``feature/<snake>``: ≤10 words, ≤100 chars, word-aligned."""
    head = BRANCH_PREFIX
    if jira_key is not None:
        key = jira_key.strip().upper()
        if not _JIRA_KEY.match(key):
            raise ValueError(f"invalid Jira key: {jira_key!r}")
        head = f"{BRANCH_PREFIX}{key}"
    words = _words(summary)[:BRANCH_MAX_WORDS]
    if not words:
        if jira_key is None:
            raise ValueError("summary has no usable words for a branch name")
        return head
    sep = "-" if jira_key is not None else ""
    budget = BRANCH_MAX_LEN - len(head) - len(sep)
    kept: list[str] = []
    for word in words:
        if len("_".join([*kept, word])) > budget:
            break
        kept.append(word)
    if not kept:  # a single word longer than the budget: hard cut
        kept = [words[0][:budget]]
    return f"{head}{sep}{'_'.join(kept)}"


def short_name(summary: str, jira_key: str | None = None) -> str:
    """Task display name: the Jira key, or ≤5 meaningful words of the summary."""
    if jira_key is not None:
        return parse_jira_key(jira_key)
    words = _words(summary)
    meaningful = [w for w in words if w not in _STOPWORDS] or words
    return " ".join(meaningful[:SHORT_NAME_MAX_WORDS]) or UNTITLED
