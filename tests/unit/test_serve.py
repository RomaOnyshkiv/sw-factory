"""`fab --serve` guards and the CLI's background start (T16)."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fab import serve as serve_mod
from fab.config import Settings
from fab.serve import ServeError, check_exposure, serve, spawn_background


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "127.0.0.2"])
def test_placeholder_key_is_fine_on_loopback(host: str) -> None:
    check_exposure(Settings(api_host=host))


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "fab.lan"])  # noqa: S104
def test_placeholder_key_is_refused_beyond_loopback(host: str) -> None:
    with pytest.raises(ServeError, match="placeholder"):
        check_exposure(Settings(api_host=host))
    check_exposure(Settings(api_host=host, api_keys={"me": "a-real-key-123"}))  # type: ignore[dict-item]


class FakeProc:
    def __init__(self, exits_after: int | None, code: int = 3) -> None:
        self.pid = 4242
        self.polls = 0
        self.exits_after = exits_after
        self.returncode: int | None = None
        self.code = code

    def poll(self) -> int | None:
        self.polls += 1
        if self.exits_after is not None and self.polls >= self.exits_after:
            self.returncode = self.code
        return self.returncode


@pytest.fixture
def popen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, Any]]:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(serve_mod, "SERVE_LOG", tmp_path / "fab" / "serve.log")
    monkeypatch.setattr(serve_mod.time, "sleep", lambda s: None)

    def fake(argv: list[str], **kw: Any) -> FakeProc:
        seen["argv"], seen["kw"] = argv, kw
        kw["stdout"].write(b"boot line\nTraceback: mongo down\n")
        return seen["proc"]  # type: ignore[no-any-return]

    monkeypatch.setattr(subprocess, "Popen", fake)
    yield seen


def test_spawn_waits_until_healthy(popen: dict[str, Any]) -> None:
    popen["proc"] = FakeProc(exits_after=None)
    answers = iter([False, False, True])
    assert spawn_background(lambda: next(answers)) == 4242
    assert popen["argv"][1:] == ["-m", "fab", "--serve"]
    assert popen["kw"]["start_new_session"] is True
    assert popen["kw"]["stdin"] is subprocess.DEVNULL


def test_spawn_reports_an_early_exit_with_the_log_tail(popen: dict[str, Any]) -> None:
    popen["proc"] = FakeProc(exits_after=2)
    with pytest.raises(ServeError, match="exited with code 3") as err:
        spawn_background(lambda: False)
    assert "Traceback: mongo down" in str(err.value)


def test_spawn_gives_up_after_the_timeout(
    popen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    popen["proc"] = FakeProc(exits_after=None)
    monkeypatch.setattr(serve_mod, "START_TIMEOUT_S", 0.0)
    with pytest.raises(ServeError, match="did not answer"):
        spawn_background(lambda: False)


def test_tail_of_a_missing_log_is_empty(tmp_path: Path) -> None:
    assert serve_mod._tail(tmp_path / "nope.log") == ""


@pytest.fixture
def restore_fab_logger() -> Iterator[None]:
    yield
    logger = logging.getLogger("fab")
    for h in [h for h in logger.handlers if getattr(h, "_fab_installed", False)]:
        logger.removeHandler(h)
    logger.propagate = True
    logger.setLevel(logging.NOTSET)


@pytest.mark.usefixtures("restore_fab_logger")
async def test_serve_fails_clearly_without_mongo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = serve_mod.create_client
    monkeypatch.setattr(serve_mod, "create_client", lambda uri: real(uri, timeout_ms=200))
    settings = Settings(
        mongo_uri="mongodb://127.0.0.1:1/fab",  # type: ignore[arg-type]
        workspace_root=tmp_path,
    )
    with pytest.raises(ServeError, match="MongoDB is not reachable"):
        await serve(settings, console_log=False)


async def test_serve_refuses_an_exposed_placeholder_before_anything_else(tmp_path: Path) -> None:
    with pytest.raises(ServeError, match="placeholder"):
        await serve(Settings(api_host="0.0.0.0", workspace_root=tmp_path))  # noqa: S104
