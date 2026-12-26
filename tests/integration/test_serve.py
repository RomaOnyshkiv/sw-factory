"""`fab --serve` start-up failures with a real MongoDB (T16)."""

from __future__ import annotations

import logging
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
from pymongo.asynchronous.database import AsyncDatabase

from fab.config import Settings
from fab.serve import ServeError, serve

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def restore_fab_logger() -> Iterator[None]:
    yield
    logger = logging.getLogger("fab")
    for h in [h for h in logger.handlers if getattr(h, "_fab_installed", False)]:
        logger.removeHandler(h)
    logger.propagate = True
    logger.setLevel(logging.NOTSET)


def _uri(mongo_url: str, db: AsyncDatabase[dict[str, object]]) -> str:
    return f"{mongo_url.rstrip('/')}/{db.name}?authSource=admin"


async def test_port_in_use_is_a_clear_error(
    mongo_url: str, db: AsyncDatabase[dict[str, object]], tmp_path: Path
) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        settings = Settings(
            api_port=port,
            mongo_uri=_uri(mongo_url, db),
            workspace_root=tmp_path,  # type: ignore[arg-type]
        )
        with pytest.raises(ServeError, match=f"could not listen on 127.0.0.1:{port}"):
            await serve(settings, console_log=False)


async def test_container_modes_need_the_goose_runner(
    mongo_url: str, db: AsyncDatabase[dict[str, object]], tmp_path: Path
) -> None:
    settings = Settings(
        mode="docker",  # type: ignore[arg-type]
        api_keys={"me": "a-real-key-123"},  # type: ignore[dict-item]
        mongo_uri=_uri(mongo_url, db),  # type: ignore[arg-type]
        workspace_root=tmp_path,
    )
    with pytest.raises(ServeError, match="goose-runner"):
        await serve(settings, console_log=False)
