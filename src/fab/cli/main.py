"""`fab` command-line entry point (flag-style actions, see SPEC §4)."""

import click

from fab import __version__


@click.command(name="fab", context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "--version", prog_name="fab", message="%(prog)s %(version)s")
@click.pass_context
def cli(ctx: click.Context) -> None:
    """Software factory: plan -> build -> verify, with a human in the loop."""
    click.echo(ctx.get_help())
    ctx.exit(2)
