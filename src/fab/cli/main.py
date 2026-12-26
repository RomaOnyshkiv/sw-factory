"""`fab` command-line entry point (flag style, SPEC §4): exactly one action per call.

Exit codes
  0   success (``--logs --follow``: the run completed)
  1   the fabric refused the request (unknown task, wrong state, invalid input), a followed
      run ended failed / cancelled, or ``--doctor`` found missing tools
  2   usage error (no action, several actions, a flag that doesn't fit the action)
  3   no fab server answers (and none could be started)
  4   the server failed (HTTP 5xx)
  78  invalid configuration (sysexits EX_CONFIG)
  130 interrupted (Ctrl-C)
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import click

from fab import __version__
from fab.cli import render
from fab.client import ClientError, FabClient, Unreachable
from fab.config import ConfigError, Mode, Settings, load_settings

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3
EXIT_SERVER = 4
EXIT_CONFIG = 78  # sysexits EX_CONFIG
EXIT_INTERRUPTED = 130

ACTIONS = (
    "serve", "prompt", "file", "jira", "stacks", "doctor", "list_", "show", "logs",
    "answer", "approve", "reject", "cancel", "retry", "tui", "show_config", "deploy",
)  # fmt: skip
SUBMIT = ("prompt", "file", "jira")
MODIFIERS: dict[str, tuple[str, ...]] = {
    "repo": SUBMIT,
    "dest": SUBMIT,
    "stack": SUBMIT,
    "summary": SUBMIT,
    "status": ("list_",),
    "limit": ("list_",),
    "follow": ("logs",),
    "tail": ("logs",),
    "answer_file": ("answer",),
    "text": ("answer",),
    "comment": ("reject",),
    "down": ("deploy",),
}
DEFAULTS: dict[str, Any] = {
    "limit": 100, "tail": 200, "follow": False, "text": (), "down": False,
}  # fmt: skip
FLAGS = {"list_": "--list", "show_config": "--config", "text": "TEXT"}


def _flag(name: str) -> str:
    return FLAGS.get(name, "--" + name.replace("_", "-"))


@click.command(
    name="fab",
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
    epilog="Exit codes: 0 ok, 1 refused, 2 usage, 3 no server, 4 server error, 78 config.",
)
@click.version_option(__version__, "--version", prog_name="fab", message="%(prog)s %(version)s")
@click.option("--serve", is_flag=True, help="Run the API and the worker (foreground).")
@click.option("--prompt", metavar="TEXT", help="Submit a task from a prompt.")
@click.option(
    "--file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Submit a task from a requirements file (.md .txt .pdf .docx).",
)
@click.option("--jira", metavar="KEY", help="Submit a task from a Jira ticket.")
@click.option("--repo", metavar="URL", help="Destination: a GitHub repository.")
@click.option("--dest", type=click.Path(path_type=Path), help="Destination: a local directory.")
@click.option("--stack", metavar="ID", help="Force the target stack (see --stacks).")
@click.option("--summary", metavar="TEXT", help="Short text the branch name is made from.")
@click.option("--stacks", is_flag=True, help="List supported stacks.")
@click.option("--doctor", is_flag=True, help="Toolchain availability per stack.")
@click.option("--list", "list_", is_flag=True, help="List tasks: id | task | status | run id.")
@click.option("--status", metavar="STATUS", help="With --list: only tasks in this status.")
@click.option("--limit", type=click.IntRange(1, 500), default=100, show_default=True,
              help="With --list: at most this many tasks.")  # fmt: skip
@click.option("--show", metavar="TASK_ID", help="Task details: timeline, checks, questions.")
@click.option("--logs", metavar="TASK_ID", help="Print the run log.")
@click.option("--follow", is_flag=True, help="With --logs: stream until the run ends.")
@click.option("--tail", type=click.IntRange(0, 10_000), default=200, show_default=True,
              help="With --logs: lines to show first.")  # fmt: skip
@click.option("--answer", metavar="TASK_ID", help='Answer open questions: --answer ID "text".')
@click.option(
    "--answer-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="With --answer: read the answer from a file.",
)
@click.option("--approve", metavar="TASK_ID", help="Approve the open plan / scope / flash.")
@click.option("--reject", metavar="TASK_ID", help="Reject the open approval.")
@click.option("--comment", metavar="TEXT", help="With --reject: what to change.")
@click.option("--cancel", metavar="TASK_ID", help="Cancel a task.")
@click.option("--retry", metavar="TASK_ID", help="Run a failed or cancelled task again.")
@click.option("--tui", is_flag=True, help="Open the terminal UI.")
@click.option(
    "--config", "show_config", is_flag=True, help="Print effective config (secrets masked)."
)
@click.option(
    "--deploy",
    type=click.Choice(["docker", "k8s"]),
    help="Build and start fab in containers (docker compose / k3d).",
)
@click.option("--down", is_flag=True, help="With --deploy: stop the stack (volumes are kept).")
@click.argument("text", nargs=-1)
@click.pass_context
def cli(ctx: click.Context, /, **opts: Any) -> None:
    """Software factory: plan -> build -> verify, with a human in the loop."""
    chosen = [name for name in ACTIONS if opts[name] not in (None, False)]
    if not chosen:
        click.echo(ctx.get_help())
        ctx.exit(EXIT_USAGE)
    if len(chosen) > 1:
        raise click.UsageError(
            f"choose one action per call, not {' and '.join(_flag(n) for n in chosen)}"
        )
    action = chosen[0]
    for name, allowed in MODIFIERS.items():
        if opts[name] not in (None, DEFAULTS.get(name)) and action not in allowed:
            raise click.UsageError(
                f"{_flag(name)} does not apply to {_flag(action)}; it goes with "
                + " / ".join(_flag(a) for a in allowed)
            )
    if action == "show_config":
        for key, value in _settings(ctx).display().items():
            click.echo(f"{key}={value}")
        return
    settings = _settings(ctx)
    try:
        code = HANDLERS[action](settings, opts)
    except ClientError as exc:
        click.echo(f"fab: {exc.detail}", err=True)
        code = EXIT_SERVER if exc.status >= 500 else EXIT_REFUSED
    except Unreachable as exc:
        click.echo(f"fab: {exc}", err=True)
        code = EXIT_UNREACHABLE
    except KeyboardInterrupt:
        code = EXIT_INTERRUPTED
    ctx.exit(code)


# --- helpers ------------------------------------------------------------------------------------


def _settings(ctx: click.Context) -> Settings:
    try:
        return load_settings()
    except ConfigError as exc:
        click.echo(str(exc), err=True)
        ctx.exit(EXIT_CONFIG)


def make_client(settings: Settings) -> FabClient:
    """A client for the configured server (tests patch this)."""
    return FabClient(settings.client_url, settings.client_key)


def connect(settings: Settings) -> FabClient:
    """A client whose server answers; in local mode a missing server is started (SPEC §4)."""
    client = make_client(settings)
    if client.healthy():
        return client
    if settings.mode is not Mode.LOCAL or settings.api_url:
        client.close()
        raise Unreachable(f"no fab server answers at {client.base_url}")
    from fab.serve import ServeError, spawn_background

    click.echo(f"fab: no server at {client.base_url}; starting one in the background...", err=True)
    try:
        pid = spawn_background(client.healthy)
    except ServeError as exc:
        client.close()
        raise Unreachable(str(exc)) from None
    click.echo(f"fab: server started (pid {pid}, log ~/.fab/serve.log)", err=True)
    return client


Handler = Callable[[Settings, dict[str, Any]], int]


def _with_client(fn: Callable[[FabClient, dict[str, Any]], int]) -> Handler:
    def run(settings: Settings, opts: dict[str, Any]) -> int:
        with connect(settings) as client:
            return fn(client, opts)

    return run


def _usage(message: str) -> NoReturn:
    raise click.UsageError(message)


# --- actions ------------------------------------------------------------------------------------


def _serve(settings: Settings, opts: dict[str, Any]) -> int:
    from fab.serve import ServeError, serve

    try:
        asyncio.run(serve(settings))
    except ServeError as exc:
        click.echo(f"fab: {exc}", err=True)
        return EXIT_UNREACHABLE
    return EXIT_OK


def _submit(settings: Settings, opts: dict[str, Any]) -> int:
    repo, dest = opts["repo"], opts["dest"]
    if (repo is None) == (dest is None):
        _usage("give exactly one destination: --repo URL or --dest PATH")
    kind = next(k for k in SUBMIT if opts[k] is not None)
    value = str(Path(opts["file"]).resolve()) if kind == "file" else opts[kind]
    with connect(settings) as client:
        detail = client.submit(
            source_type=kind,
            value=value,
            destination_type="repo" if repo else "local",
            destination=repo or str(Path(dest).expanduser().resolve()),
            stack=opts["stack"],
            summary=opts["summary"],
        )
    click.echo(render.submitted(detail))
    return EXIT_OK


def _stack_rows(settings: Settings, *, doctor: bool) -> list[dict[str, Any]]:
    """Local mode looks at this machine; docker/k8s ask the server, where the checks run."""
    if settings.mode is not Mode.LOCAL:
        with connect(settings) as client:
            return client.stacks()
    from fab.stacks.base import doctor as check
    from fab.stacks.registry import Registry

    registry = Registry.from_entry_points(enabled=settings.enabled_stacks)
    if not doctor:
        return [{"id": i, "available": True, "missing_tools": []} for i in registry.ids]
    reports = [check(p) for p in registry.profiles.values()]
    return [{"id": r.stack, "available": r.ok, "missing_tools": list(r.missing)} for r in reports]


def _stacks(settings: Settings, opts: dict[str, Any]) -> int:
    click.echo(render.stacks(_stack_rows(settings, doctor=False), doctor=False))
    return EXIT_OK


def _doctor(settings: Settings, opts: dict[str, Any]) -> int:
    rows = _stack_rows(settings, doctor=True)
    click.echo(render.stacks(rows, doctor=True))
    return EXIT_OK if all(r["available"] for r in rows) else EXIT_REFUSED


@_with_client
def _list(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.table(client.list(status=opts["status"], limit=opts["limit"])))
    return EXIT_OK


@_with_client
def _show(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.detail(client.show(opts["show"])))
    return EXIT_OK


@_with_client
def _logs(client: FabClient, opts: dict[str, Any]) -> int:
    task_id = opts["logs"]
    if not opts["follow"]:
        click.echo(client.logs(task_id, tail=opts["tail"]), nl=False)
        return EXIT_OK
    for event in client.follow(task_id, tail=opts["tail"]):
        if event.end_status is not None:
            click.echo(f"fab: task {task_id} is {event.end_status}", err=True)
            return EXIT_OK if event.end_status == "completed" else EXIT_REFUSED
        if event.line is not None:
            click.echo(event.line)
    raise Unreachable("the log stream ended before the run did")


@_with_client
def _answer(client: FabClient, opts: dict[str, Any]) -> int:
    text, path = " ".join(opts["text"]).strip(), opts["answer_file"]
    if bool(text) == bool(path):
        _usage('give the answer as text or --answer-file, e.g. fab --answer ID "use CSV"')
    if path:
        text = Path(path).read_text(encoding="utf-8")
    click.echo(render.action("answered", client.answer(opts["answer"], text)))
    return EXIT_OK


@_with_client
def _approve(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.action("approved", client.approve(opts["approve"])))
    return EXIT_OK


@_with_client
def _reject(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.action("rejected", client.reject(opts["reject"], opts["comment"])))
    return EXIT_OK


@_with_client
def _cancel(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.action("cancel requested", client.cancel(opts["cancel"])))
    return EXIT_OK


@_with_client
def _retry(client: FabClient, opts: dict[str, Any]) -> int:
    click.echo(render.action("queued again", client.retry(opts["retry"])))
    return EXIT_OK


@_with_client
def _tui(client: FabClient, opts: dict[str, Any]) -> int:
    from fab.tui.app import FabApp

    FabApp(client).run()
    return EXIT_OK


def _deploy(settings: Settings, opts: dict[str, Any]) -> int:
    from fab.deploy import DeployError, deploy

    try:
        return deploy(settings, opts["deploy"], down=opts["down"], echo=click.echo)
    except DeployError as exc:
        click.echo(f"fab: {exc}", err=True)
        return EXIT_CONFIG


HANDLERS: dict[str, Handler] = {
    "serve": _serve,
    "deploy": _deploy,
    "prompt": _submit,
    "file": _submit,
    "jira": _submit,
    "stacks": _stacks,
    "doctor": _doctor,
    "list_": _list,
    "show": _show,
    "logs": _logs,
    "answer": _answer,
    "approve": _approve,
    "reject": _reject,
    "cancel": _cancel,
    "retry": _retry,
    "tui": _tui,
}
