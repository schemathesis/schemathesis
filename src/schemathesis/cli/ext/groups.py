from __future__ import annotations

import os
import shlex
import sys
import textwrap
from collections.abc import Callable
from typing import Any

import click

from schemathesis.cli.constants import REMOVED_RUN_OPTIONS, ExitCode
from schemathesis.core.errors import MIGRATION_GUIDE_URL

GROUPS: dict[str, OptionGroup] = {}
SUBCOMMAND_ARGUMENTS_KEY = "schemathesis.subcommand_arguments"


def should_use_color(ctx: click.Context) -> bool:
    """Whether help text uses color: `ctx.color`, then `--no-color`, `--force-color`, `NO_COLOR`, then TTY detection."""
    color_setting = getattr(ctx, "color", None)
    if color_setting is not None:
        return bool(color_setting)
    # `sys.argv` catches the flags in any order relative to `-h`
    if "--no-color" in sys.argv:
        return False
    if "--force-color" in sys.argv:
        return True
    if "NO_COLOR" in os.environ:
        return False
    # Matches Click's auto-detection; `CliRunner` output is not a TTY, so tests get no colors
    return sys.stdout.isatty() if hasattr(sys.stdout, "isatty") else False


class OptionGroup:
    __slots__ = ("order", "name", "description", "options")

    def __init__(
        self,
        name: str,
        *,
        order: int | None = None,
        description: str | None = None,
    ):
        self.name = name
        self.description = description
        self.order = order if order is not None else len(GROUPS) * 100
        self.options: list[tuple[str, str]] = []


OPTION_COLOR = "cyan"
# `None` keeps the default terminal color, which reads best
HELP_COLOR: str | None = None
SECTION_COLOR = "green"


def _colorize_filtering_description(description: str, style_fn: Callable[..., str]) -> str:
    replacements = [
        ("--include-TYPE VALUE", OPTION_COLOR),
        ("Match operations with exact VALUE", HELP_COLOR),
        ("--include-TYPE-regex PATTERN", OPTION_COLOR),
        ("Match operations using regular expression", HELP_COLOR),
        ("--exclude-TYPE VALUE", OPTION_COLOR),
        ("Exclude operations with exact VALUE", HELP_COLOR),
        ("--exclude-TYPE-regex PATTERN", OPTION_COLOR),
        ("Exclude operations using regular expression", HELP_COLOR),
    ]
    for token, color in replacements:
        description = description.replace(token, style_fn(token, fg=color))
    return description


class CommandWithGroupedOptions(click.Command):
    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # Collect options into groups or ungrouped list
        for group in GROUPS.values():
            group.options = []

        use_color = should_use_color(ctx)

        def style(text: str, **kwargs: Any) -> str:
            if use_color:
                return click.style(text, **kwargs)
            return text

        for param in self.get_params(ctx):
            # Positional arguments are already shown in the usage line
            if not isinstance(param, click.Option):
                continue
            rv = param.get_help_record(ctx)
            if rv is not None:
                option_repr, message = rv
                if isinstance(param.type, click.Choice):
                    message += (
                        getattr(param.type, "choices_repr", None)
                        or f" [possible values: {', '.join(param.type.choices)}]"
                    )

                styled_option = style(option_repr, fg=OPTION_COLOR, bold=True)
                styled_message = style(message, fg=HELP_COLOR)

                if isinstance(param, GroupedOption) and param.group is not None:
                    option_group = GROUPS.get(param.group)
                    if option_group is not None:
                        option_group.options.append((styled_option, styled_message))
                else:
                    global_group = GROUPS.get("Global options")
                    if global_group is not None:
                        global_group.options.append((styled_option, styled_message))

        groups = sorted(GROUPS.values(), key=lambda g: g.order)
        for group in groups:
            with formatter.section(style(group.name, fg=SECTION_COLOR, bold=True)):
                if group.description:
                    description = group.description
                    if use_color and group.name == "Filtering options":
                        description = _colorize_filtering_description(description, style)
                    formatter.write(textwrap.indent(description, " " * formatter.current_indent))
                    formatter.write("\n\n")

                if group.options:
                    formatter.write_dl(group.options)


class StyledGroup(click.Group):
    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        ctx.meta[SUBCOMMAND_ARGUMENTS_KEY] = list(args)
        return super().resolve_command(ctx, args)

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except KeyboardInterrupt:
            # Ctrl-C outside a test run, e.g. while loading hooks or configuration.
            ctx.exit(ExitCode.INTERRUPTED)
        except click.NoSuchOption as exc:
            hint = REMOVED_RUN_OPTIONS.get(exc.option_name)
            if hint is not None and exc.ctx is not None and exc.ctx.info_name == "run":
                raise click.UsageError(
                    f"Schemathesis 4 removed the '{exc.option_name}' option. {hint}\n\n"
                    f"See the migration guide: {MIGRATION_GUIDE_URL}",
                    ctx=exc.ctx,
                ) from None
            option = self._find_own_option(exc.option_name)
            if option is None or exc.ctx is None or exc.ctx.parent is not ctx:
                raise
            corrected = _move_option_before_command(
                ctx.command_path,
                ctx.meta[SUBCOMMAND_ARGUMENTS_KEY],
                exc.option_name,
                value_placeholder=None if option.is_flag else option.metavar or "VALUE",
            )
            raise click.UsageError(
                f"Option '{exc.option_name}' goes before the '{exc.ctx.info_name}' command:\n\n    {corrected}",
                ctx=exc.ctx,
            ) from None

    def _find_own_option(self, name: str) -> click.Option | None:
        for param in self.params:
            if isinstance(param, click.Option) and name in (*param.opts, *param.secondary_opts):
                return param
        return None

    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        use_color = should_use_color(ctx)

        def style(text: str, **kwargs: Any) -> str:
            if use_color:
                return click.style(text, **kwargs)
            return text

        options = []
        for param in self.get_params(ctx):
            rv = param.get_help_record(ctx)
            if rv is not None:
                option_repr, message = rv
                options.append((style(option_repr, fg=OPTION_COLOR, bold=True), style(message, fg=HELP_COLOR)))

        if options:
            with formatter.section(style("Options", fg=SECTION_COLOR, bold=True)):
                formatter.write_dl(options)

        self.format_commands(ctx, formatter)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        use_color = should_use_color(ctx)

        def style(text: str, **kwargs: Any) -> str:
            if use_color:
                return click.style(text, **kwargs)
            return text

        commands = []
        for subcommand in self.list_commands(ctx):
            cmd = self.get_command(ctx, subcommand)
            if cmd is None:
                continue
            if cmd.hidden:
                continue

            commands.append((style(subcommand, fg=OPTION_COLOR, bold=True), cmd.get_short_help_str()))

        if commands:
            with formatter.section(style("Commands", fg=SECTION_COLOR, bold=True)):
                formatter.write_dl(commands)


def _move_option_before_command(program: str, arguments: list[str], name: str, *, value_placeholder: str | None) -> str:
    command, *rest = arguments
    moved: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if not moved and token == name:
            moved.append(token)
            if value_placeholder is not None:
                if index + 1 < len(rest) and not rest[index + 1].startswith("-"):
                    index += 1
                    moved.append(rest[index])
                else:
                    moved.append(value_placeholder)
        elif not moved and token.startswith(f"{name}="):
            moved.append(token)
        else:
            remaining.append(token)
        index += 1
    return f"{program} {shlex.join([*moved, command, *remaining])}"


class GroupedOption(click.Option):
    def __init__(self, *args: Any, group: str | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.group = group


def group(
    name: str,
    *,
    description: str | None = None,
) -> Callable:
    GROUPS[name] = OptionGroup(name, description=description)

    def _inner(cmd: Callable) -> Callable:
        for param in reversed(cmd.__click_params__):  # type: ignore[attr-defined]
            if not isinstance(param, GroupedOption) or param.group is not None:
                break
            param.group = name
        return cmd

    return _inner


def grouped_option(*args: Any, **kwargs: Any) -> Callable:
    kwargs.setdefault("cls", GroupedOption)
    return click.option(*args, **kwargs)
