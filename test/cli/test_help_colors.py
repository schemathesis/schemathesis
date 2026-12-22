import re
import sys

import click
import pytest
from click.testing import CliRunner

import schemathesis
from schemathesis.cli.ext.groups import StyledGroup, should_use_color


@pytest.mark.parametrize(
    ("ctx_color", "argv", "env_no_color", "expected"),
    [
        # Priority 1: ctx.color (highest)
        (True, ["st", "--no-color", "-h"], False, True),
        (False, ["st", "--force-color", "-h"], False, False),
        # Priority 2: --no-color flag
        (None, ["st", "--no-color", "-h"], False, False),
        (None, ["st", "run", "--no-color", "-h"], False, False),
        (None, ["st", "run", "-h", "--no-color"], False, False),
        # Priority 3: --force-color flag
        (None, ["st", "--force-color", "-h"], False, True),
        (None, ["st", "--force-color", "-h"], True, True),  # Overrides NO_COLOR
        # Priority 4: NO_COLOR environment
        (None, ["st", "-h"], True, False),
        # Priority 5: Default (False in non-TTY environments like tests)
        (None, ["st", "-h"], False, False),
    ],
)
def test_should_use_color(monkeypatch, ctx_color, argv, env_no_color, expected):
    if env_no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys, "argv", argv)

    ctx = click.Context(click.Command("test"))
    ctx.color = ctx_color

    assert should_use_color(ctx) is expected


@pytest.mark.parametrize(
    ("command", "args", "use_env"),
    [
        ("root", ["--no-color", "-h"], False),
        ("root", ["-h"], True),
        ("run", ["run", "--no-color", "-h"], False),
        ("run", ["run", "-h", "--no-color"], False),
        ("run", ["run", "-h"], True),
    ],
)
def test_help_output_no_colors(cli, monkeypatch, command, args, use_env):
    if use_env:
        monkeypatch.setenv("NO_COLOR", "1")

    result = cli.main(*args)

    assert "\x1b[" not in result.stdout


# The CLI picks colors from sys.argv; --force-color is not a root option, so it goes into argv only.
def test_root_help_force_color(cli, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["st", "--force-color", "-h"])

    stdout = cli.main("-h", color=True).stdout

    assert click.style("Options", fg="green", bold=True) in stdout
    assert click.style("Commands", fg="green", bold=True) in stdout
    assert click.style("run", fg="cyan", bold=True) in stdout


def test_run_help_force_color(cli, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["st", "run", "--force-color", "-h"])

    stdout = cli.run("--force-color", "-h", color=True).stdout

    assert click.style("Filtering options", fg="green", bold=True) in stdout
    assert click.style("--include-TYPE VALUE", fg="cyan") in stdout


def test_run_output_keeps_colors_without_color_options(cli):
    stdout = cli.run("http://127.0.0.1:1/openapi.json", color=True, env={"NO_COLOR": None}).stdout

    assert click.style("Schemathesis dev", bold=True) in stdout, stdout


def test_run_help_with_custom_group_without_options(cli):
    schemathesis.cli.add_group("Empty group")

    result = cli.run("-h")

    assert result.exit_code == 0, result.stdout
    assert "Empty group:" in result.stdout


def test_group_help_omits_hidden_options_and_commands():
    group = StyledGroup(
        "tool",
        params=[click.Option(["--verbose"]), click.Option(["--internal"], hidden=True)],
        commands=[click.Command("check"), click.Command("debug", hidden=True)],
    )

    stdout = CliRunner().invoke(group, ["--help"]).stdout

    assert re.findall(r"^  (\S+)", stdout, flags=re.MULTILINE) == ["--verbose", "--help", "check"]
