"""The command line."""

import sys
from collections.abc import Sequence
from contextlib import suppress
from io import TextIOWrapper
from pathlib import Path

import click
from pymongo.errors import PyMongoError

from cikilop import runner, signals
from cikilop.config import load_config
from cikilop.store import reason

BANNER = r"""
      _ _    _ _
  ___(_) | _(_) | ___  _ __
 / __| | |/ / | |/ _ \| '_ \
| (__| |   <| | | (_) | |_) |
 \___|_|_|\_\_|_|\___/| .__/
                      |_|
"""

ACTIONS = {"migrate": runner.migrate, "revert": runner.revert, "status": runner.status}


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument(
    "action", type=click.Choice(list(ACTIONS)), required=False, metavar="[migrate|revert|status]"
)
@click.option(
    "-c",
    "--config",
    type=Path,
    envvar="CIKILOP_CONFIG",
    default="config.json",
    show_default=True,
    show_envvar=True,
    metavar="FILE",
    help="Config file, one entry per environment.",
)
@click.option(
    "-m",
    "--migrations",
    type=Path,
    envvar="CIKILOP_MIGRATIONS",
    default="migrations",
    show_default=True,
    show_envvar=True,
    metavar="DIRECTORY",
    help="Folder with the migration files.",
)
@click.option(
    "-e",
    "--env",
    envvar=["CIKILOP_ENV", "env"],
    default="local",
    show_default=True,
    show_envvar=True,
    metavar="NAME",
    help="Environment to use from the config file.",
)
@click.option("--revert", is_flag=True, help="Same as the action revert.")
@click.version_option(package_name="cikilop")
def command(action: str | None, config: Path, migrations: Path, env: str, revert: bool) -> None:
    """Easy mongo migration for all <3

    \b
    migrate  apply the new migration files in order (default)
    revert   undo the files of the last run in reverse order
    status   show what is applied, what is pending and what a revert would undo

    If the environment variable CIKILOP_MONGO_URI is set, it replaces mongo_uri of the config file.
    """
    if revert and action not in (None, "revert"):
        raise click.UsageError(f"--revert cannot be used together with {action}.")
    action = "revert" if revert else action or "migrate"

    run = ACTIONS[action]

    try:
        signals.take_over()
        # A name that the encoding of the output does not know must not stop a run half way.
        if isinstance(sys.stdout, TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")

        if action != "status":
            click.secho(BANNER, fg="bright_cyan")
            click.secho("Easy mongo migration for all <3", fg="bright_cyan")
        click.echo(f"Running for environment: {env}")
        # Signals raise in here, too, until the lock is taken. Before that there is nothing to lose.
        signals.interruptible(lambda folder: run(load_config(config, env), folder), migrations)
    except KeyboardInterrupt:
        raise click.ClickException("Interrupted.") from None
    except PyMongoError as error:
        raise click.ClickException(f"MongoDB: {reason(error)}.") from error


def main(arguments: Sequence[str] | None = None) -> None:
    """Run the command. When everything is printed, a signal ends the process at once."""
    try:
        command(arguments)
    except SystemExit as end:
        # What a script has printed can still be in the buffer, and os._exit() would drop it.
        for stream in (sys.stdout, sys.stderr):
            with suppress(AttributeError, OSError, ValueError):  # None, broken or closed
                stream.flush()
        signals.exit_at_once(int(end.code or 0))
        raise
