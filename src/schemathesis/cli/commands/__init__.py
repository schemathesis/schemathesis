from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, NoReturn

import click

from schemathesis._compat import TOMLDecodeError
from schemathesis.cli.commands.explain import explain as explain_command
from schemathesis.cli.commands.fuzz import fuzz as fuzz_command
from schemathesis.cli.commands.replay import replay as replay_command
from schemathesis.cli.commands.run import run as run_command
from schemathesis.cli.constants import EXTENSIONS_DOCUMENTATION_URL, ExitCode
from schemathesis.cli.core import get_terminal_width
from schemathesis.cli.ext.groups import CommandWithGroupedOptions, GroupedOption, StyledGroup, should_use_color
from schemathesis.cli.output import degrade_unencodable_glyphs, display_header
from schemathesis.config import ConfigError, SchemathesisConfig
from schemathesis.core.errors import HookError, format_exception
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.hooks import set_extension_listener

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}
ROOT_CONTEXT_SETTINGS: dict[str, Any] = {"help_option_names": []}


def _set_no_color(ctx: click.Context, param: click.Parameter, value: bool) -> bool:
    """Eager callback to set color context before help is displayed."""
    if value:
        ctx.color = False
    return value


def _show_help(ctx: click.Context, param: click.Parameter, value: bool) -> None:
    """Show help after processing color flags."""
    if value:
        if ctx.color is None:
            ctx.color = should_use_color(ctx)
        click.echo(ctx.get_help(), color=ctx.color)
        ctx.exit()


def _exit_with_config_error(ctx: click.Context, config_file: str | None, detail: str) -> NoReturn:
    display_header(SCHEMATHESIS_VERSION)
    # Without `--config-file`, the file is looked up automatically and there is no path to show.
    source = f" from {config_file}" if config_file else ""
    click.secho(f"❌  Failed to load configuration file{source}", fg="red", bold=True)
    click.echo(f"\n{detail}")
    ctx.exit(ExitCode.ERROR)


@click.group(context_settings=ROOT_CONTEXT_SETTINGS, cls=StyledGroup)
@click.option(
    "--config-file",
    "config_file",
    help="The path to `schemathesis.toml` or `pyproject.toml` file to use for configuration",
    metavar="PATH",
    type=str,
)
@click.option(
    "--no-color",
    is_flag=True,
    help="Disable colored output",
    is_eager=True,
    callback=_set_no_color,
    expose_value=False,
)
@click.pass_context
@click.version_option()
@click.option(
    "-h",
    "--help",
    is_flag=True,
    help="Show this message and exit",
    is_eager=True,
    callback=_show_help,
    expose_value=False,
)
def schemathesis(ctx: click.Context, config_file: str | None) -> None:
    """Property-based API testing for OpenAPI, GraphQL, gRPC, and SOAP."""
    degrade_unencodable_glyphs(sys.stdout)
    # grpc's native logs repeat errors the report shows. grpc reads this on import, which hooks loaded below may do.
    os.environ.setdefault("GRPC_VERBOSITY", "NONE")
    # A command creates its extensions itself, also when it runs inside a pytest session
    listener = set_extension_listener(None)
    ctx.call_on_close(lambda: set_extension_listener(listener))
    try:
        if config_file is not None:
            config = SchemathesisConfig.from_path(config_file)
        else:
            config = SchemathesisConfig.discover()
    except FileNotFoundError:
        _exit_with_config_error(ctx, config_file, "The configuration file does not exist")
    except IsADirectoryError:
        _exit_with_config_error(ctx, config_file, "The path is a directory, not a file")
    except PermissionError:
        _exit_with_config_error(ctx, config_file, "Permission denied")
    except UnicodeDecodeError as exc:
        _exit_with_config_error(ctx, config_file, f"The configuration file is not valid UTF-8\n\n{exc}")
    except (TOMLDecodeError, ConfigError) as exc:
        if isinstance(exc, TOMLDecodeError):
            detail = "The configuration file content is not valid TOML"
        else:
            detail = "The loaded configuration is incorrect"
        _exit_with_config_error(ctx, config_file, f"{detail}\n\n{exc}")
    except HookError as exc:
        click.secho("Unable to load Schemathesis hooks", fg="red", bold=True)
        formatted_module_name = click.style(f"'{exc.module_path}'", bold=True)
        cause = exc.__cause__
        assert isinstance(cause, Exception)
        if isinstance(cause, ModuleNotFoundError) and cause.name == exc.module_path:
            click.echo(
                f"\nAn attempt to import the module {formatted_module_name} failed because it could not be found."
            )
            click.echo("\nEnsure the module name is correct and reachable from the current directory.")
        else:
            click.echo(f"\nAn error occurred while importing the module {formatted_module_name}. Traceback:")
            message = format_exception(cause, with_traceback=True, skip_frames=1)
            click.secho(f"\n{message}", fg="red")
        click.echo(f"\nFor more information on how to work with hooks, visit {EXTENSIONS_DOCUMENTATION_URL}")
        ctx.exit(ExitCode.ERROR)
    ctx.obj = config


@dataclass(slots=True)
class Group:
    name: str

    def add_option(self, *args: Any, **kwargs: Any) -> None:
        for command in (run, fuzz):
            command.params.append(GroupedOption(args, group=self.name, **kwargs))


run = schemathesis.command(
    short_help="Run property-based API tests",
    cls=CommandWithGroupedOptions,
    context_settings={"terminal_width": get_terminal_width(), **CONTEXT_SETTINGS},
)(run_command)

fuzz = schemathesis.command(
    short_help="Run continuous API fuzzing",
    cls=CommandWithGroupedOptions,
    context_settings={"terminal_width": get_terminal_width(), **CONTEXT_SETTINGS},
)(fuzz_command)

schemathesis.add_command(replay_command)
schemathesis.add_command(explain_command)
