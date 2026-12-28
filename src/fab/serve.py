"""``fab --serve``: the REST API and the worker in one process (local mode).

Shutdown (Ctrl-C / SIGTERM): uvicorn stops taking requests, the worker stops claiming work and
gives running runs :data:`SHUTDOWN_GRACE_S` to finish; runs still going are then aborted: goose
and checks are killed and the task ends ``failed`` with "retry the task". Tasks waiting for a
human are not touched and continue after the next start.

When the CLI finds no server in local mode it starts one in the background with
:func:`spawn_background`, logging to ``~/.fab/serve.log``.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import signal
import subprocess  # nosec B404
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import uvicorn

from fab.api.app import create_app
from fab.config import PLACEHOLDER_API_KEY, Settings
from fab.db.mongo import create_client, ensure_indexes, get_database
from fab.db.repos import Repos
from fab.engine.checkpointer import create_checkpointer
from fab.logging import Redactor, install
from fab.runtime import build_runtime

log = logging.getLogger("fab.serve")

SHUTDOWN_GRACE_S = 10.0
SERVE_LOG = Path("~/.fab/serve.log")
START_TIMEOUT_S = 30.0


class ServeError(Exception):
    pass


def check_exposure(settings: Settings) -> None:
    """Refuse to listen beyond loopback with the documented placeholder key."""
    placeholder = any(
        k.get_secret_value() == PLACEHOLDER_API_KEY for k in settings.api_keys.values()
    )
    if placeholder and not _is_loopback(settings.api_host):
        raise ServeError(
            f"FAB_API_HOST={settings.api_host} would expose the API with the placeholder key "
            f"{PLACEHOLDER_API_KEY!r}; set real keys in FAB_API_KEYS first"
        )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(
    settings: Settings,
    *,
    runtime_options: dict[str, Any] | None = None,
    on_server: Callable[[uvicorn.Server], None] | None = None,
    console_log: bool = True,
) -> None:
    """Run until the server is told to exit (signal, or ``server.should_exit`` via
    ``on_server``). ``runtime_options`` go to :func:`build_runtime` (tests inject fakes)."""
    check_exposure(settings)
    install(settings, console_level=logging.INFO if console_log else None)
    client = create_client(settings.mongo_uri.get_secret_value())
    db = get_database(client)
    try:
        await ensure_indexes(db)
    except Exception as exc:
        await client.close()
        raise ServeError(f"MongoDB is not reachable: {type(exc).__name__}: {exc}") from None
    saver = await asyncio.to_thread(
        create_checkpointer, settings.mongo_uri.get_secret_value(), db_name=db.name
    )
    try:
        repos = Repos(db, Redactor.from_settings(settings))
        runtime = build_runtime(settings, repos, saver, **(runtime_options or {}))
    except NotImplementedError as exc:
        saver.client.close()
        await client.close()
        raise ServeError(str(exc)) from None
    app = create_app(runtime, settings)
    server = _Server(
        uvicorn.Config(
            app,
            host=settings.api_host,
            port=settings.api_port,
            log_level="warning",
            access_log=False,
        )
    )
    if on_server is not None:
        on_server(server)
    stop, force = asyncio.Event(), asyncio.Event()
    signals = _install_signals(server, force)
    worker = asyncio.create_task(runtime.worker.run(stop), name="fab-worker")
    log.info(
        "fab API on %s (docs at /docs), worker %s", settings.client_url, runtime.worker.worker_id
    )
    try:
        try:
            await server.serve()
        except SystemExit:  # uvicorn exits when it cannot bind; report it as ours
            if server.started:  # pragma: no cover - uvicorn only exits during start-up
                raise
    finally:
        if runtime.worker.running:
            log.info(
                "shutting down: waiting up to %.0fs for %s (Ctrl-C again to stop now)",
                SHUTDOWN_GRACE_S,
                ", ".join(runtime.worker.running),
            )
        await runtime.worker.stop(stop, worker, grace_s=SHUTDOWN_GRACE_S, force=force)
        await runtime.notifier.aclose()
        _remove_signals(signals)
        saver.client.close()
        await client.close()
        log.info("fab stopped")
    if not server.started:
        raise ServeError(f"could not listen on {settings.api_host}:{settings.api_port}")


class _Server(uvicorn.Server):
    """uvicorn without its own signal handling: it re-raises the signal after its shutdown,
    which would kill the process before the worker is stopped and goose is killed."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _install_signals(server: uvicorn.Server, force: asyncio.Event) -> list[signal.Signals]:
    """First SIGINT/SIGTERM: stop serving, then let runs finish; a second one: abort them now."""
    if threading.current_thread() is not threading.main_thread():
        return []  # tests run the server in a thread and stop it via ``should_exit``
    loop = asyncio.get_running_loop()

    def handle(sig: signal.Signals) -> None:
        if server.should_exit:
            log.warning("%s again: aborting running runs now", sig.name)
            force.set()
            return
        log.info("%s received: stopping", sig.name)
        server.should_exit = True

    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle, sig)
        installed.append(sig)
    return installed


def _remove_signals(signals: list[signal.Signals]) -> None:
    loop = asyncio.get_running_loop()
    for sig in signals:
        loop.remove_signal_handler(sig)


# --- background start (CLI, local mode) ----------------------------------------------------------


def spawn_background(healthy: Callable[[], bool]) -> int:
    """Start ``fab --serve`` detached; wait until ``healthy()`` is true. Returns its pid."""
    log_path = SERVE_LOG.expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as out:
        # fixed argv: this interpreter running fab, no shell
        proc = subprocess.Popen(  # noqa: S603  # nosec B603
            [sys.executable, "-m", "fab", "--serve"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # survives the CLI and its terminal
            env=os.environ.copy(),
        )
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if healthy():
            return proc.pid
        if proc.poll() is not None:
            raise ServeError(
                f"the fab server exited with code {proc.returncode}; see {log_path}:\n"
                + _tail(log_path)
            )
        time.sleep(0.25)
    raise ServeError(f"the fab server did not answer within {START_TIMEOUT_S:.0f}s; see {log_path}")


def _tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""
