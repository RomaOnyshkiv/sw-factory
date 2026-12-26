"""`fab` command-line entry point (flag-style actions, see SPEC §4)."""

import click

from fab import __version__
from fab.config import ConfigError, load_settings

EXIT_USAGE = 2
EXIT_CONFIG = 78  # sysexits EX_CONFIG


@click.command(name="fab", context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "--version", prog_name="fab", message="%(prog)s %(version)s")
@click.option(
    "--config", "show_config", is_flag=True, help="Print effective config (secrets masked)."
)
@click.pass_context
def cli(ctx: click.Context, show_config: bool) -> None:
    """Software factory: plan -> build -> verify, with a human in the loop."""
    if show_config:
        _show_config(ctx)
        return
    click.echo(ctx.get_help())
    ctx.exit(EXIT_USAGE)


def _show_config(ctx: click.Context) -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        click.echo(str(exc), err=True)
        ctx.exit(EXIT_CONFIG)
    for key, value in settings.display().items():
        click.echo(f"{key}={value}")
