from click.testing import CliRunner

from fab import __version__
from fab.cli.main import cli


def test_version_flag_prints_version() -> None:
    result = CliRunner().invoke(cli, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"fab {__version__}"


def test_no_action_prints_help_and_exits_with_usage_error() -> None:
    result = CliRunner().invoke(cli, [])

    assert result.exit_code == 2
    assert "Usage: fab" in result.output
