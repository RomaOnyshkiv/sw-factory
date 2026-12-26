"""Per-run log files and the secret-redaction filter (SPEC §8 "mask secrets in logs").

Every line of goose output, check output and engine progress is logged under the ``fab`` logger.
While the engine drives a run it sets :data:`current_run`, and :class:`RunLogHandler` appends
those records to ``FAB_WORKSPACE_ROOT/<task>/<run>.log``. That file sits beside the run's
worktree, never inside it, so goose cannot edit it and it is never committed.

Everything written there (and to the console) passes :class:`Redactor` first: the values of every
configured secret, plus patterns for common token formats, become ``[REDACTED]``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fab.config import Settings

MASK = "[REDACTED]"
MIN_SECRET_LEN = 6
"""Shorter configured values are not masked by value: they would hit ordinary words."""

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), MASK),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), MASK),  # OpenAI / Anthropic style keys
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), MASK),  # Slack
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), MASK),  # Google API key
    (
        re.compile(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?)\S+"),
        rf"\1{MASK}",
    ),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), rf"\1{MASK}"),
    (re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+@"), rf"\1{MASK}@"),  # url passwords
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:password|passwd|secret|token|api[_-]?key)[A-Z0-9_]*"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+"
        ),
        rf"\1{MASK}",
    ),
)


class Redactor:
    """Masks known secret values and well-known token shapes in text."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        values = {s for s in secrets if s and len(s) >= MIN_SECRET_LEN}
        self._values = sorted(values, key=len, reverse=True)  # longest first: no partial leaks
        self._literal = (
            re.compile("|".join(re.escape(v) for v in self._values)) if self._values else None
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> Redactor:
        secrets = [k.get_secret_value() for k in settings.api_keys.values()]
        for field in (
            settings.github_token,
            settings.jira_api_token,
            settings.webhook_url,
            settings.runner_token,
        ):
            if field is not None:
                secrets.append(field.get_secret_value())
        uri = settings.mongo_uri.get_secret_value()
        if m := re.match(r"[^:]+://[^:/@]+:([^@]+)@", uri):
            secrets.append(m.group(1))
        return cls(secrets)

    def __call__(self, text: str) -> str:
        if self._literal is not None:
            text = self._literal.sub(MASK, text)
        for pattern, repl in _PATTERNS:
            text = pattern.sub(repl, text)
        return text


class RedactingFilter(logging.Filter):
    """Rewrites each record's message through a :class:`Redactor` (attach to handlers)."""

    def __init__(self, redact: Redactor) -> None:
        super().__init__()
        self.redact = redact

    def filter(self, record: logging.LogRecord) -> bool:
        message = self.redact(record.getMessage())
        record.msg, record.args = message, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


# --- per-run log files ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRef:
    task_id: str
    run_id: str


current_run: ContextVar[RunRef | None] = ContextVar("fab_current_run", default=None)


@contextmanager
def run_context(task_id: str, run_id: str) -> Iterator[None]:
    """Route ``fab`` log records made in this context (and tasks it starts) to the run's log."""
    token = current_run.set(RunRef(task_id, run_id))
    try:
        yield
    finally:
        current_run.reset(token)


def run_log_path(root: Path, task_id: str, run_id: str) -> Path:
    return root.expanduser().resolve() / task_id / f"{run_id}.log"


_SOURCES = {"fab.goose": "goose", "fab.checks": "check"}


class RunLogHandler(logging.Handler):
    """Appends records made inside :func:`run_context` to that run's log file."""

    def __init__(self, root: Path, redact: Redactor) -> None:
        super().__init__(logging.DEBUG)
        self.root = root
        self.addFilter(RedactingFilter(redact))

    def emit(self, record: logging.LogRecord) -> None:
        ref = current_run.get()
        if ref is None:
            return
        try:
            ts = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            source = _SOURCES.get(record.name, "fab")
            text = record.getMessage()
            if record.exc_text:
                text = f"{text}\n{record.exc_text}"
            lines = "".join(f"{ts}Z [{source}] {line}\n" for line in text.splitlines() or [""])
            path = run_log_path(self.root, ref.task_id, ref.run_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as out:
                out.write(lines)
        except Exception:  # noqa: BLE001 - logging must never break a run
            self.handleError(record)


QUIET_LOGGERS = ("httpx", "httpcore")


def install(settings: Settings, *, console_level: int | None = logging.INFO) -> RunLogHandler:
    """Configure the ``fab`` logger for a serving process: run logs plus a redacted console."""
    redact = Redactor.from_settings(settings)
    logger = logging.getLogger("fab")
    for old in [h for h in logger.handlers if getattr(h, "_fab_installed", False)]:
        logger.removeHandler(old)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for chatty in QUIET_LOGGERS:  # httpx logs every request URL at INFO; a webhook URL is secret
        logging.getLogger(chatty).setLevel(logging.WARNING)
    handler = RunLogHandler(settings.workspace_root, redact)
    handler._fab_installed = True  # type: ignore[attr-defined]
    logger.addHandler(handler)
    if console_level is not None:
        console = logging.StreamHandler()
        console.setLevel(console_level)
        console.addFilter(RedactingFilter(redact))
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        console._fab_installed = True  # type: ignore[attr-defined]
        logger.addHandler(console)
    return handler


# --- reading ------------------------------------------------------------------------------------


def read_tail(
    path: Path, lines: int, *, complete: bool = False, max_bytes: int = 4 * 1024 * 1024
) -> tuple[list[str], int]:
    """The last ``lines`` lines (from at most ``max_bytes``) and the offset they end at.

    With ``complete`` a last line still being written is left out, and the offset points just
    after the last newline, so :func:`read_from` continues without repeating or splitting it.
    """
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read(size - start)
    except FileNotFoundError:
        return [], 0
    end = len(data)
    if complete:
        end = data.rfind(b"\n") + 1
    text = data[:end].decode("utf-8", errors="replace")
    if start > 0:
        text = text.partition("\n")[2]  # drop a partial first line
    tail = text.splitlines()
    return (tail[-lines:] if lines else []), start + end


def read_from(path: Path, offset: int) -> tuple[list[str], int]:
    """Complete lines appended since ``offset``, and the offset after them."""
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except FileNotFoundError:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    chunk = data[: end + 1]
    return chunk.decode("utf-8", errors="replace").splitlines(), offset + len(chunk)
