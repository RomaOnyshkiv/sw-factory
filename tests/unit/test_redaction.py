"""Secret redaction and per-run log files (T15)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from fab.config import Settings
from fab.logging import (
    MASK,
    RedactingFilter,
    Redactor,
    RunLogHandler,
    current_run,
    install,
    read_from,
    read_tail,
    run_context,
    run_log_path,
)

GH = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        (f"pushing with {GH}", GH),
        ("token github_pat_11ABCDEFG0123456789_abcdefghijklmnop", "github_pat_11ABCDEFG"),
        ("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "sk-ant-api03"),
        ("slack xoxb-1234567890-abcdefghij", "xoxb-1234567890"),
        ("aws AKIAIOSFODNN7EXAMPLE here", "AKIAIOSFODNN7EXAMPLE"),
        ("Authorization: Bearer abc.def.ghi-123", "abc.def.ghi"),
        ("authorization=Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("curl -H 'Authorization: token0123456789'", "token0123456789"),
        ("mongodb://fab:hunter22@db:27017/fab", "hunter22"),
        ("https://user:p%40ss@example.com/x", "p%40ss"),
        ("JIRA_API_TOKEN=abc123xyz", "abc123xyz"),
        ('{"password": "s3cr3t!"}', "s3cr3t!"),
        ("api-key: k_live_123456", "k_live_123456"),
        ("MY_SECRET_VALUE='swordfish'", "swordfish"),
    ],
)
def test_patterns_mask_common_secret_shapes(text: str, leak: str) -> None:
    out = Redactor()(text)
    assert leak not in out and MASK in out


def test_plain_text_is_untouched() -> None:
    text = "pytest: 46 passed in 0.02s; tokens are counted; see https://example.com/a"
    assert Redactor(["abc"])(text) == text


def test_configured_values_are_masked_longest_first() -> None:
    redact = Redactor(["supersecret", "supersecret-and-more", "short", ""])
    assert redact("x supersecret-and-more y supersecret") == f"x {MASK} y {MASK}"
    assert redact("short stays") == "short stays"  # under MIN_SECRET_LEN


def test_from_settings_collects_every_secret(tmp_path: Path) -> None:
    settings = Settings(
        api_keys={"a": SecretStr("api-key-value-1")},
        mongo_uri=SecretStr("mongodb://fab:mongo-pass-9@db/fab"),
        github_token=SecretStr("plain-gh-token-x"),
        jira_api_token=SecretStr("jira-token-value"),
        jira_base_url="https://acme.atlassian.net",
        jira_email="bot@example.com",
        webhook_url=SecretStr("https://hooks.example.com/T0/abcdef"),
        workspace_root=tmp_path,
    )
    redact = Redactor.from_settings(settings)
    text = "api-key-value-1 mongo-pass-9 plain-gh-token-x jira-token-value https://hooks.example.com/T0/abcdef"
    assert redact(text) == " ".join([MASK] * 5)


def test_filter_masks_args_and_tracebacks() -> None:
    record = logging.LogRecord("fab.x", logging.ERROR, __file__, 1, "token=%s", (GH,), None)
    try:
        raise RuntimeError(f"failed with {GH}")
    except RuntimeError:
        import sys

        record.exc_info = sys.exc_info()
    RedactingFilter(Redactor()).filter(record)
    assert GH not in record.getMessage() and GH not in (record.exc_text or "")
    assert "RuntimeError" in (record.exc_text or "")


@pytest.fixture
def handler(tmp_path: Path) -> Iterator[RunLogHandler]:
    h = RunLogHandler(tmp_path, Redactor(["value-of-secret"]))
    logger = logging.getLogger("fab")
    old = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(h)
    try:
        yield h
    finally:
        logger.removeHandler(h)
        logger.setLevel(old)


def _read(tmp_path: Path, task: str = "t_aaaaaaaa", run: str = "r_aaaaaaaa") -> list[str]:
    return run_log_path(tmp_path, task, run).read_text().splitlines()


async def test_handler_writes_only_inside_a_run_context(
    handler: RunLogHandler, tmp_path: Path
) -> None:
    logging.getLogger("fab.goose").debug("outside")
    assert not any(tmp_path.iterdir())

    async def child() -> None:
        logging.getLogger("fab.checks").info("from a child task")

    with run_context("t_aaaaaaaa", "r_aaaaaaaa"):
        logging.getLogger("fab.goose").debug("goose says value-of-secret\nsecond line")
        logging.getLogger("fab.engine").info("stage %s started", "plan")
        await asyncio.create_task(child())
    assert current_run.get() is None
    logging.getLogger("fab.goose").debug("after")

    lines = _read(tmp_path)
    assert [line.split(" ", 1)[1] for line in lines] == [
        f"[goose] goose says {MASK}",
        "[goose] second line",
        "[fab] stage plan started",
        "[check] from a child task",
    ]
    assert lines[0].split(" ", 1)[0].endswith("Z")


def test_handler_errors_never_raise(
    handler: RunLogHandler, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "t_aaaaaaaa").write_text("a file where the task dir should be")
    monkeypatch.setattr(logging, "raiseExceptions", False)
    with run_context("t_aaaaaaaa", "r_aaaaaaaa"):
        logging.getLogger("fab.goose").debug("lost, but no crash")


def test_install_is_idempotent(tmp_path: Path) -> None:
    logger = logging.getLogger("fab")
    before = list(logger.handlers)
    try:
        settings = Settings(workspace_root=tmp_path)
        install(settings)
        install(settings, console_level=None)
        mine = [h for h in logger.handlers if getattr(h, "_fab_installed", False)]
        assert len(mine) == 1 and isinstance(mine[0], RunLogHandler)
        assert logger.propagate is False
        assert logging.getLogger("httpx").level == logging.WARNING  # it logs webhook URLs
    finally:
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        logging.getLogger("httpcore").setLevel(logging.NOTSET)
        for h in list(logger.handlers):
            if h not in before:
                logger.removeHandler(h)
        logger.propagate = True
        logger.setLevel(logging.NOTSET)


def test_read_tail_and_from(tmp_path: Path) -> None:
    path = tmp_path / "x.log"
    assert read_tail(path, 5) == ([], 0)
    assert read_from(path, 0) == ([], 0)
    path.write_text("a\nb\nc\npart")
    assert read_tail(path, 2) == (["c", "part"], 10)
    lines, offset = read_tail(path, 2, complete=True)
    assert lines == ["b", "c"] and offset == 6
    assert read_from(path, offset) == ([], 6)
    with path.open("a") as f:
        f.write("ial\nd\n")
    assert read_from(path, offset) == (["partial", "d"], 16)
    assert read_tail(path, 0) == ([], 16)
    lines, _ = read_tail(path, 10, max_bytes=5)
    assert lines == ["d"]  # the cut first line is dropped
