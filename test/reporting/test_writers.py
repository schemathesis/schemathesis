from __future__ import annotations

import sys
import tempfile
from io import StringIO
from pathlib import Path

import click
import pytest
import yaml

from schemathesis.cli import schemathesis as cli
from schemathesis.config import ProjectConfig, SanitizationConfig
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.reporting._command import get_command_representation, sanitize_args
from schemathesis.reporting.har import HarWriter
from schemathesis.reporting.junitxml import JunitXmlWriter
from schemathesis.reporting.ndjson import NdjsonWriter
from schemathesis.reporting.vcr import VcrWriter


def test_ndjson_writer_context_manager():
    stream = StringIO()
    with NdjsonWriter(output=stream) as writer:
        writer.open(seed=42, command="st run http://localhost/openapi.json")
    content = stream.getvalue()
    assert '"Initialize"' in content
    assert '"seed":42' in content


def test_ndjson_writer_context_manager_closes_file():
    with tempfile.NamedTemporaryFile(suffix=".ndjson", delete=False) as f:
        path = Path(f.name)
    try:
        with NdjsonWriter(output=path) as writer:
            writer.open(seed=1, command="st run http://localhost/openapi.json")
        assert path.stat().st_size > 0
    finally:
        path.unlink(missing_ok=True)


def test_junitxml_writer_context_manager():
    stream = StringIO()
    with JunitXmlWriter(output=stream) as writer:
        writer.record_error("test_label", "something went wrong")
    content = stream.getvalue()
    assert "schemathesis" in content
    assert "test_label" in content


def test_vcr_writer_writes_header_to_stream():
    stream = StringIO()
    with VcrWriter(output=stream, config=ProjectConfig.from_dict({})) as writer:
        writer.open(seed=42, command="st run http://localhost/openapi.json")
    assert stream.getvalue() == (
        "command: 'st run http://localhost/openapi.json'\n"
        f"recorded_with: 'Schemathesis {SCHEMATHESIS_VERSION}'\n"
        "seed: 42\n"
        "http_interactions:"
    )


def test_vcr_writer_header_with_single_quote_in_command():
    command = 'st run http://localhost/openapi.json -H "X-Name: O\'Brien"'
    stream = StringIO()
    with VcrWriter(output=stream, config=ProjectConfig.from_dict({})) as writer:
        writer.open(seed=42, command=command)
    assert yaml.safe_load(stream.getvalue())["command"] == command


@pytest.mark.parametrize(
    "writer_cls, kwargs",
    [
        (VcrWriter, {"config": ProjectConfig.from_dict({})}),
        (HarWriter, {"config": ProjectConfig.from_dict({})}),
    ],
    ids=["vcr", "har"],
)
def test_writer_context_manager_no_error_without_open(writer_cls, kwargs):
    with writer_cls(output=StringIO(), **kwargs):
        pass


@pytest.mark.parametrize(
    "args, expected",
    [
        (["-H", "X-API-Key: s3cret"], ["-H", "X-API-Key: [Filtered]"]),
        (["--header=Authorization: Bearer s3cret"], ["--header=Authorization: [Filtered]"]),
        (["-H", "X-Trace-Id: keep-me"], ["-H", "X-Trace-Id: keep-me"]),
        (["-H", "Cookie: sessionid=s3cret; lang=en"], ["-H", "Cookie: sessionid=[Filtered]; lang=en"]),
        (["-H", 'X-Filter: {"token": "s3cret"}'], ["-H", 'X-Filter: {"token":"[Filtered]"}']),
        (["-a", "admin:hunter2"], ["-a", "[Filtered]"]),
        (["--auth=admin:hunter2"], ["--auth=[Filtered]"]),
        (["--proxy", "http://user:pw@proxy:3128"], ["--proxy", "http://[Filtered]@proxy:3128"]),
        (["-u", "https://api.example.com/?token=s3cret"], ["-u", "https://api.example.com/?token=%5BFiltered%5D"]),
        (["https://user:pw@api.example.com/openapi.json"], ["https://[Filtered]@api.example.com/openapi.json"]),
        (["--origin", "http://user:pw@api.example.com"], ["--origin", "http://[Filtered]@api.example.com"]),
        (["--origin=http://user:pw@api.example.com"], ["--origin=http://[Filtered]@api.example.com"]),
        (["--max-examples=5"], ["--max-examples=5"]),
        (["-HX-API-Key: s3cret"], ["-HX-API-Key: [Filtered]"]),
        (["-aadmin:hunter2"], ["-a[Filtered]"]),
        (["-uhttps://api.example.com/?token=s3cret"], ["-uhttps://api.example.com/?token=%5BFiltered%5D"]),
        (["-nauto"], ["-nauto"]),
        (["-x"], ["-x"]),
        (["-H", "Authorization"], ["-H", "Authorization"]),
    ],
    ids=[
        "header-short",
        "header-joined",
        "header-benign",
        "header-cookie",
        "header-json",
        "auth-short",
        "auth-joined",
        "proxy",
        "url-option",
        "url-positional",
        "unknown-url-option",
        "unknown-url-option-joined",
        "unrelated",
        "header-attached",
        "auth-attached",
        "url-attached",
        "unrelated-attached",
        "flag-only",
        "header-name-only",
    ],
)
def test_sanitize_args(args, expected):
    assert sanitize_args(args, config=SanitizationConfig()) == expected


SECRET = "s3cret"
SECRET_URLS = [f"http://user:{SECRET}@host/", f"https://host/?api_key={SECRET}"]
UPPER_CASE_URL = f"HTTP://user:{SECRET}@host/"
# By the placeholder in `--help`; any other option may still get a URL
SECRET_VALUES = {
    "URL": [*SECRET_URLS, UPPER_CASE_URL],
    "NAME:VALUE": [f"Authorization: Bearer {SECRET}", f"X-API-Key:{SECRET}", f"Cookie: session={SECRET}"],
    "USER:PASS": [f"user:{SECRET}"],
}
KNOWN_LEAKS = {
    UPPER_CASE_URL,
    f"--origin {UPPER_CASE_URL}",
    f"--origin={UPPER_CASE_URL}",
    f"--proxy user:{SECRET}@host:80",
    f"--proxy=user:{SECRET}@host:80",
}


def options_with_secret():
    # Every text option and argument of every command, in each spelling the command line accepts
    for command in cli.commands.values():
        for parameter in command.get_params(click.Context(command)):
            if not isinstance(parameter.type, (click.types.StringParamType, click.Path)):
                continue
            if isinstance(parameter, click.Argument):
                yield from ([value] for value in SECRET_VALUES["URL"])
                continue
            values = SECRET_VALUES.get(parameter.metavar, SECRET_URLS)
            if parameter.name == "request_proxy":
                values = [*values, f"user:{SECRET}@host:80"]
            for flag in parameter.opts:
                for value in values:
                    yield [flag, value]
                    yield [f"{flag}={value}" if flag.startswith("--") else f"{flag}{value}"]


def test_sanitize_args_covers_every_option():
    leaks = {
        " ".join(args)
        for args in options_with_secret()
        if SECRET in " ".join(sanitize_args(args, config=SanitizationConfig()))
    }
    assert leaks == KNOWN_LEAKS


@pytest.mark.parametrize(
    "entrypoint, expected",
    [
        ("/venv/bin/pytest", "pytest -x"),
        ("/venv/bin/py.test", "pytest -x"),
        ("pytest.exe", "pytest -x"),
        ("st", "st -x"),
        ("/venv/bin/st", "st -x"),
        ("st.exe", "st -x"),
        ("schemathesis", "st -x"),
        ("/venv/bin/schemathesis", "st -x"),
        ("schemathesis.exe", "st -x"),
        ("/venv/lib/python/site-packages/schemathesis/__main__.py", "python -m schemathesis -x"),
        ("/venv/lib/python/site-packages/pytest/__main__.py", "python -m pytest -x"),
        ("/venv/lib/python/site-packages/runner/__main__.py", "<unknown entrypoint>"),
        ("/venv/bin/python", "<unknown entrypoint>"),
    ],
    ids=[
        "pytest",
        "py.test",
        "pytest-exe",
        "st",
        "st-path",
        "st-exe",
        "schemathesis",
        "schemathesis-path",
        "schemathesis-exe",
        "python-m-schemathesis",
        "python-m-pytest",
        "python-m-other-package",
        "unknown",
    ],
)
def test_command_representation(monkeypatch, entrypoint, expected):
    monkeypatch.setattr(sys, "argv", [entrypoint, "-x"])

    assert get_command_representation() == expected
