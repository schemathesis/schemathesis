import shutil
import subprocess

import pytest

from schemathesis.core.shell import (
    MAX_SHELL_SCAN_BYTES,
    ShellType,
    _escape_with_ansi_c,
    _escape_with_hex,
    _parse_shell_name,
    detect_shell,
    escape_for_shell,
    has_non_printable,
)


@pytest.mark.parametrize(
    ("input_value", "expected"),
    [
        ("hello world", False),
        ("hello\tworld", True),
        ("hello\nworld", True),
        ("hello\x00world", True),
        ("hello\x1fworld", True),
        ("hello\x7fworld", True),
        (b"hello\x00world", True),
        (b"\xff\xfe", True),
        ("hello 世界", False),
    ],
    ids=[
        "printable-string",
        "with-tab",
        "with-newline",
        "with-null-byte",
        "with-control-char",
        "with-del",
        "bytes-input",
        "invalid-utf8-bytes",
        "unicode-printable",
    ],
)
def test_has_non_printable(input_value, expected):
    assert has_non_printable(input_value) == expected


@pytest.mark.parametrize(
    ("input_value", "expected"),
    [
        ("hello", "hello"),
        ("a\tb", "a\\tb"),
        ("a\nb", "a\\nb"),
        ("a\rb", "a\\rb"),
        ("a\x00b", "a\\x00b"),
        ("a\x1fb", "a\\x1fb"),
        ("a\x7fb", "a\\x7fb"),
        ("it's", "it\\'s"),
        ("a\\b", "a\\\\b"),
        ("$VAR", "$VAR"),
        ("`cmd`", "`cmd`"),
        ("0\x1f", "0\\x1f"),
    ],
    ids=[
        "printable-string",
        "with-tab",
        "with-newline",
        "with-carriage-return",
        "with-null-byte",
        "with-control-char",
        "with-del",
        "escapes-single-quote",
        "escapes-backslash",
        "keeps-dollar",
        "keeps-backtick",
        "complex-case",
    ],
)
def test_escape_with_ansi_c(input_value, expected):
    assert _escape_with_ansi_c(input_value) == expected


@pytest.mark.parametrize(
    ("input_value", "expected"),
    [
        ("hello", "'hello'"),
        ("a\tb", "'a'\\t'b'"),
        ("a\nb", "'a'\\n'b'"),
        ("a\x00b", "'a'\\x00'b'"),
        ("a\x1fb", "'a'\\x1f'b'"),
        ("it's", "'it\\'s'"),
        ("a\\b", "'a\\\\b'"),
        ("\x1f", "\\x1f"),
        ("", "''"),
    ],
    ids=[
        "printable-string",
        "with-tab",
        "with-newline",
        "with-null-byte",
        "with-control-char",
        "escapes-single-quote",
        "escapes-backslash",
        "only-escapes",
        "empty",
    ],
)
def test_escape_with_hex(input_value, expected):
    assert _escape_with_hex(input_value) == expected


@pytest.mark.parametrize(
    ("input_value", "shell_type", "expected_escaped", "expected_warning"),
    [
        ("hello", ShellType.BASH, "hello", False),
        ("0\x1f", ShellType.BASH, "$'0\\x1f'", False),
        ("0\x1f", ShellType.ZSH, "$'0\\x1f'", False),
        ("0\x1f", ShellType.FISH, "'0'\\x1f", False),
        ("0\x1f", ShellType.UNKNOWN, "$'0\\x1f'", True),
        # autodetect
        ("hello", None, "hello", False),
    ],
    ids=[
        "bash-printable",
        "bash-non-printable",
        "zsh-non-printable",
        "fish-non-printable",
        "unknown-shell",
        "autodetect",
    ],
)
def test_escape_for_shell(input_value, shell_type, expected_escaped, expected_warning):
    result = escape_for_shell(input_value, shell_type)
    assert result.escaped_value == expected_escaped
    assert result.needs_warning == expected_warning
    if expected_warning:
        assert result.original_bytes == b"0\x1f"


@pytest.mark.parametrize(
    ("shell_name", "expected"),
    [
        ("bash", ShellType.BASH),
        ("zsh", ShellType.ZSH),
        ("fish", ShellType.FISH),
        ("BASH", ShellType.BASH),
        ("/bin/bash", ShellType.BASH),
        ("/usr/bin/zsh", ShellType.ZSH),
        ("bash-5.1", ShellType.BASH),
        ("zsh-5.8", ShellType.ZSH),
        ("sh", ShellType.UNKNOWN),
        ("python", ShellType.UNKNOWN),
        ("", ShellType.UNKNOWN),
        ("unknown-shell", ShellType.UNKNOWN),
    ],
    ids=[
        "bash-lowercase",
        "zsh-lowercase",
        "fish-lowercase",
        "bash-uppercase",
        "bash-with-path",
        "zsh-with-path",
        "bash-with-version",
        "zsh-with-version",
        "sh-not-recognized",
        "python-not-shell",
        "empty-string",
        "unknown-shell",
    ],
)
def test_parse_shell_name(shell_name, expected):
    assert _parse_shell_name(shell_name) == expected


@pytest.mark.parametrize(
    ("shell_env", "expected", "delete_env"),
    [
        ("/bin/bash", ShellType.BASH, False),
        ("/usr/bin/zsh", ShellType.ZSH, False),
        ("/usr/local/bin/fish", ShellType.FISH, False),
        ("/bin/sh", ShellType.UNKNOWN, False),
        ("", ShellType.UNKNOWN, False),
        (None, ShellType.UNKNOWN, True),
    ],
    ids=[
        "bash-env",
        "zsh-env",
        "fish-env",
        "unknown-shell-env",
        "empty-shell-env",
        "no-shell-env",
    ],
)
def test_detect_shell_from_environment(monkeypatch, shell_env, expected, delete_env):
    if delete_env:
        monkeypatch.delenv("SHELL", raising=False)
    else:
        monkeypatch.setenv("SHELL", shell_env)
    assert detect_shell() == expected


def test_has_non_printable_short_circuits_above_scan_cap():
    huge = "x" * (MAX_SHELL_SCAN_BYTES + 1)
    assert has_non_printable(huge) is True


def test_has_non_printable_short_circuits_above_utf8_byte_cap():
    huge = "😀" * (MAX_SHELL_SCAN_BYTES // 4 + 1)
    assert has_non_printable(huge) is True


def test_escape_for_shell_truncates_above_cap():
    huge = "x" * (MAX_SHELL_SCAN_BYTES * 4)
    result = escape_for_shell(huge, ShellType.BASH)
    assert result.needs_warning is True
    assert "<...truncated" in result.escaped_value
    assert str(len(huge)) in result.escaped_value
    assert len(result.escaped_value) < MAX_SHELL_SCAN_BYTES + 100


def test_escape_for_shell_truncates_unicode_by_utf8_bytes():
    value = "😀" * (MAX_SHELL_SCAN_BYTES + 1)
    result = escape_for_shell(value, ShellType.BASH)
    total_bytes = len(value.encode("utf-8"))
    assert result.needs_warning is True
    truncated = "😀" * (MAX_SHELL_SCAN_BYTES // 4)
    assert result.escaped_value == f"'{truncated} <...truncated, {total_bytes} bytes total>'"


def test_escape_for_shell_truncates_lone_surrogates_by_utf8_bytes():
    value = "\ud800" * (MAX_SHELL_SCAN_BYTES // 3 + 1)
    result = escape_for_shell(value, ShellType.BASH)
    total_bytes = len(value.encode("utf-8", "surrogatepass"))
    assert result.needs_warning is True
    assert result.escaped_value.endswith(f"' <...truncated, {total_bytes} bytes total>'")


def test_escape_for_shell_below_cap_unchanged():
    value = "hello world"
    result = escape_for_shell(value, ShellType.BASH)
    assert result.needs_warning is False
    assert "<...truncated" not in result.escaped_value


SHELL_EXECUTABLES = {ShellType.BASH: "bash", ShellType.ZSH: "zsh", ShellType.FISH: "fish"}


@pytest.mark.parametrize("shell", list(SHELL_EXECUTABLES), ids=lambda shell: shell.value)
@pytest.mark.parametrize(
    "value",
    [
        "0\x1f",
        "line\nnext\ttab\rreturn",
        "a\xa0b\u200bc\x85d",
        "it's \\ $HOME `id` \x01",
        "\ud800",
        "x\udcffy\x1c",
    ],
    ids=["ascii-control", "readable-escapes", "unicode-non-printable", "shell-specials", "lone-surrogate", "mixed"],
)
def test_escaped_value_round_trips_through_shell(shell, value):
    executable = shutil.which(SHELL_EXECUTABLES[shell])
    if executable is None:
        pytest.skip(f"{shell.value} is not installed")
    escaped = escape_for_shell(value, shell).escaped_value
    printed = subprocess.run([executable, "-c", f"printf %s {escaped}"], capture_output=True, check=False)
    assert printed.stderr == b""
    assert printed.stdout == value.encode("utf-8", "surrogatepass")


@pytest.mark.parametrize("shell", list(SHELL_EXECUTABLES), ids=lambda shell: shell.value)
def test_truncated_non_printable_value_is_one_argument(shell):
    executable = shutil.which(SHELL_EXECUTABLES[shell])
    if executable is None:
        pytest.skip(f"{shell.value} is not installed")
    value = "\x01" + "x" * MAX_SHELL_SCAN_BYTES
    escaped = escape_for_shell(value, shell).escaped_value
    # Longer than the Windows command line limit, so the script goes through stdin.
    printed = subprocess.run([executable], input=f"printf '[%s]' {escaped}".encode(), capture_output=True, check=False)
    assert printed.stderr == b""
    assert printed.stdout == f"[{value[:-1]} <...truncated, {len(value)} bytes total>]".encode()
