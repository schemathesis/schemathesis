import json
import os
import platform
import subprocess
import sys

import pytest
from flask import Response

import schemathesis
from schemathesis.cli.output import DEFAULT_INTERNAL_ERROR_MESSAGE


@pytest.mark.parametrize(
    ("exception", "prefix"),
    [(AssertionError, "server said:"), (RuntimeError, "boom:")],
    ids=["check-failure", "engine-error"],
)
def test_lone_surrogate_in_check_message(cli, ctx, exception, prefix):
    # `response.json()` decodes the `\uXXXX` escape into a lone surrogate; the output must show it escaped, not crash.
    app = ctx.openapi.make_flask_app({"/echo": {"post": {}}})

    @app.route("/echo", methods=["POST"])
    def echo():
        return Response(json.dumps({"error": "rejected: \udc4b"}), status=400, content_type="application/json")

    @schemathesis.check
    def surface_rejected_value(ctx, response, case):
        if response.status_code >= 400:
            raise exception(f"{prefix} {response.json()['error']}")

    result = cli.run_openapi_app(app, "--checks=surface_rejected_value", "--max-examples=5")

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert DEFAULT_INTERNAL_ERROR_MESSAGE not in result.stdout, result.stdout
    assert f"{prefix} rejected: \\udc4b" in result.stdout, result.stdout


@pytest.mark.parametrize(
    "env",
    [
        {"PYTHONIOENCODING": "cp1252"},
        # The state of a piped stdout on Windows
        {"PYTHONIOENCODING": "cp1252:surrogateescape"},
        pytest.param(
            {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
            marks=pytest.mark.skipif(
                platform.python_implementation() == "PyPy",
                reason="PyPy writes UTF-8 to piped stdout under the C locale",
            ),
        ),
    ],
    ids=["encoding", "encoding-and-errors", "legacy-locale"],
)
@pytest.mark.parametrize("value", ["ok", "쑅"], ids=["ascii", "non-ascii"])
def test_output_on_non_utf8_stdout(ctx, app_runner, tmp_path, env, value):
    # A stdout that cannot represent the output is normal on Windows and when piping to a file.
    app = ctx.openapi.make_flask_app(
        {
            "/value": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"enum": [value]}),
                    "responses": {"500": {"description": "Error"}},
                }
            }
        }
    )

    @app.route("/value", methods=["POST"])
    def get_value():
        return Response(json.dumps({"detail": value}, ensure_ascii=False), status=500, content_type="application/json")

    result = subprocess.run(
        [sys.executable, "-m", "schemathesis.cli", "run", app_runner.openapi_url(app), "--max-examples=1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="cp1252",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "", **env},
    )

    output = result.stdout + result.stderr
    header, separator = output.splitlines()[:2]
    assert separator == "-" * len(header), output
    assert "UnicodeEncodeError" not in output, output
    assert DEFAULT_INTERNAL_ERROR_MESSAGE not in output, output
    assert result.returncode == 1, output


def test_output_keeps_the_configured_encoding_error_handler(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "schemathesis.cli", "run", "http://127.0.0.1:1/openapi.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="cp1252",
        env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252:backslashreplace"},
    )

    assert "\\u274c  Failed to load specification" in result.stdout, result.stdout
