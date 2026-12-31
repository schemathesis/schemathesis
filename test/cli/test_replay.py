from __future__ import annotations

import contextlib
import io
import itertools
import json
import platform
import re
import socket
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import strawberry
from flask import Flask, Response, jsonify, redirect, request
from rich.console import Console
from werkzeug.http import parse_options_header

import schemathesis
from schemathesis.cli.commands.replay.executor import (
    LinkedValue,
    ReplayOutcome,
    ReplayStatus,
    StepOutcome,
    _build_case,
    bodies_equal,
)
from schemathesis.cli.commands.replay.output import _format_linked_values, render_replay
from schemathesis.cli.output import make_console
from schemathesis.config import OutputConfig
from schemathesis.core import NOT_SET, SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.failures import ServerError
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.reporting.crashes import MANIFEST_FILENAME, CrashCheck, CrashFile, CrashLink, CrashStep, CrashWriter
from schemathesis.schemas import BaseSchema
from test.apps.catalog.graphql import bookstore
from test.apps.catalog.openapi import basic as openapi_basic
from test.apps.catalog.openapi import stateful
from test.apps.catalog.openapi.modifiers.stateful import IndependentInternalError
from test.apps.catalog.openapi.modifiers.under_declared_security import (
    DeclareSecurity,
    ExpectBasicAuth,
    RespondWithStatus,
    RotateTokenOnLogin,
)
from test.apps.catalog.soap import orders, tickets
from test.apps.runtime import GraphQLApp
from test.fixtures.app_runner import unused_port
from test.fixtures.crashes import FailingCheck, Link, LinkParameter, Step
from test.utils import crash_cache_dir

skip_on_windows = pytest.mark.skipif(
    platform.system() == "Windows", reason="A closed socket does not raise a connection error on Windows"
)


def _write_crash(
    directory: Path,
    crash_factory,
    *,
    method: str = "GET",
    url: str,
    schema_location: str,
    path_template: str,
    status: int,
    body: str,
    check: str = "not_a_server_error",
    case_id: str = "Ab1Cd2",
    request_headers: dict[str, str] | None = None,
    **step_fields,
) -> Path:
    parts = urlsplit(url)
    crash = crash_factory.single(
        method=method,
        path=path_template,
        status=status,
        body=body.encode(),
        request_url=url,
        request_headers=request_headers,
        **step_fields,
        checks=[FailingCheck(name=check, message=f"{status} error")],
        code_sample=f"curl -X {method} {url}",
    )
    crash.fingerprint = "testtest"
    crash.case_id = case_id
    writer = CrashWriter(directory=directory)
    writer.open(schema_location=schema_location, base_url=f"{parts.scheme}://{parts.netloc}")
    writer.write(crash)
    return directory / crash.filename()


def _open_writer(tmp_path: Path, schema_url: str) -> CrashWriter:
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    writer = CrashWriter(directory=crash_dir)
    writer.open(schema_location=schema_url, base_url=schema_url.rsplit("/", 1)[0])
    return writer


def _users_app(ctx, app_runner):
    # A healthy GET /users endpoint used as the replay target for crashes recorded against it.
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})

    @app.route("/users")
    def users():
        return jsonify([])

    schema_url = app_runner.openapi_url(app)
    return schema_url, schema_url.rsplit("/", 1)[0]


def _users_crash(ctx, app_runner, crash_factory, directory: Path, *, body='{"error": "was broken"}', **fields) -> Path:
    schema_url, base = _users_app(ctx, app_runner)
    return _write_crash(
        directory,
        crash_factory,
        url=f"{base}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body=body,
        **fields,
    )


def _get_crash(ctx, app_runner, crash_factory, directory: Path, view, *, path: str, body: str, **crash_fields) -> Path:
    # A one-endpoint app serving `view` at GET `path`, with a 500 crash recorded against it.
    app = ctx.openapi.make_flask_app({path: {"get": {"responses": {"500": {"description": "Error"}}}}})
    app.add_url_rule(path, view_func=view)
    schema_url = app_runner.openapi_url(app)
    return _write_crash(
        directory,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}{path}",
        schema_location=schema_url,
        path_template=path,
        status=500,
        body=body,
        **crash_fields,
    )


def test_replay_fixed(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path)

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert not crash_file.exists()


def test_replay_fixed_case_with_multiple_checks_shows_single_block(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    schema_url, base = _users_app(ctx, app_runner)
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    for check in ("not_a_server_error", "status_code_conformance"):
        _write_crash(
            crash_dir,
            crash_factory,
            url=f"{base}/users",
            schema_location=schema_url,
            path_template="/users",
            status=500,
            body='{"error": "was broken"}',
            check=check,
            case_id="Fx1Cd2",
        )

    assert cli.main("replay", "Fx1Cd2") == snapshot_cli


def test_replay_still_failing(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    def broken():
        return jsonify({"error": "still broken"}), 500

    crash_file = _get_crash(
        ctx, app_runner, crash_factory, tmp_path, broken, path="/broken", body='{"error": "still broken"}'
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


def test_replay_flaky(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # A crash that reproduces only on some replays must be kept, not reported as fixed.
    statuses = itertools.cycle([200, 500])

    def flaky():
        return jsonify({"error": "intermittent"}), next(statuses)

    crash_file = _get_crash(
        ctx, app_runner, crash_factory, tmp_path, flaky, path="/flaky", body='{"error": "intermittent"}'
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


@pytest.mark.parametrize(("status", "expected_attempts"), [(200, 3), (500, 1)], ids=["fixed", "failing"])
def test_replay_attempt_count(cli, app_runner, ctx, crash_factory, tmp_path, status, expected_attempts):
    calls = []

    def probe():
        calls.append(True)
        return jsonify({"error": "boom"}), status

    crash_file = _get_crash(ctx, app_runner, crash_factory, tmp_path, probe, path="/probe", body='{"error": "boom"}')

    cli.main("replay", str(crash_file))

    assert len(calls) == expected_attempts


def test_replay_response_schema_conformance_fixed(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # An unconstrained 200 response schema always passes on replay, so the crash is reported fixed.
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})

    @app.route("/data")
    def data():
        return jsonify({"value": "new"}), 200

    schema_url = app_runner.openapi_url(app)
    base = schema_url.rsplit("/", 1)[0]
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{base}/data",
        schema_location=schema_url,
        path_template="/data",
        status=200,
        body='{"value": "old"}',
        check="response_schema_conformance",
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert not crash_file.exists()


DOCUMENTED_RESPONSES = {
    "200": {
        "description": "OK",
        "headers": {"X-Id": {"schema": {"type": "integer"}, "required": True}},
        "content": {"application/json": {"schema": {"type": "object", "required": ["id"]}}},
    },
    "404": {"description": "Not found"},
}
VALID_RESPONSE = ('{"id": 1}', 200, {"Content-Type": "application/json", "X-Id": "1"})
INVALID_RESPONSE = ("{}", 200, {"Content-Type": "application/json", "X-Id": "1"})


def _write_conformance_crashes(app_runner, ctx, crash_factory, crash_dir, checks, responses) -> list[Path]:
    # Each replay gets the next response, then the last one again.
    app = ctx.openapi.make_flask_app({"/data": {"get": {"responses": DOCUMENTED_RESPONSES}}})
    pending = list(responses)
    app.add_url_rule("/data", view_func=lambda: pending.pop(0) if len(pending) > 1 else pending[0])
    schema_url = app_runner.openapi_url(app)
    crash_dir.mkdir(parents=True, exist_ok=True)
    return [
        _write_crash(
            crash_dir,
            crash_factory,
            url=f"{schema_url.rsplit('/', 1)[0]}/data",
            schema_location=schema_url,
            path_template="/data",
            status=200,
            body="{}",
            check=check,
        )
        for check in checks
    ]


@pytest.mark.parametrize(
    "response",
    [("Bad Gateway", 502, {"Content-Type": "text/html"}), ('{"error": "Not found"}', 404)],
    ids=["undocumented-status", "status-without-content"],
)
@pytest.mark.parametrize(
    "check", ["response_schema_conformance", "response_headers_conformance", "content_type_conformance"]
)
def test_replay_response_with_nothing_to_compare_is_errored(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli, check, response
):
    (crash_file,) = _write_conformance_crashes(app_runner, ctx, crash_factory, tmp_path, [check], [response])

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


@pytest.mark.parametrize(
    "check", ["response_schema_conformance", "response_headers_conformance", "content_type_conformance"]
)
def test_replay_response_conformance_fixed(cli, app_runner, ctx, crash_factory, tmp_path, check):
    (crash_file,) = _write_conformance_crashes(app_runner, ctx, crash_factory, tmp_path, [check], [VALID_RESPONSE])

    result = cli.main("replay", str(crash_file))

    assert result.exit_code == 0, result.output
    assert not crash_file.exists()


@pytest.mark.parametrize(
    "responses",
    [
        [("{}", 404), VALID_RESPONSE],
        [INVALID_RESPONSE, ("{}", 404)],
        [INVALID_RESPONSE, ("{}", 404), VALID_RESPONSE],
    ],
    ids=["before-pass", "after-failure", "between-failure-and-pass"],
)
def test_replay_attempt_with_nothing_to_compare_does_not_count_as_a_pass(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli, responses
):
    crash_dir = crash_cache_dir(tmp_path)
    server_error, conformance = _write_conformance_crashes(
        app_runner,
        ctx,
        crash_factory,
        crash_dir,
        ["not_a_server_error", "response_schema_conformance"],
        responses,
    )

    assert cli.main("replay") == snapshot_cli
    assert _list_crash_files(crash_dir) == [conformance]


@pytest.mark.parametrize(
    ("check", "method", "recorded", "current", "accepted", "expected"),
    [
        ("unsupported_method", "DELETE", 200, 429, ["2xx"], "ERROR"),
        ("not_a_server_error", "GET", 500, 429, ["2xx"], "ERROR"),
        ("status_code_conformance", "GET", 202, 429, ["2xx"], "ERROR"),
        ("status_code_conformance", "GET", 202, 200, ["2xx"], "FIXED"),
        ("not_a_server_error", "DELETE", 500, 429, ["2xx"], "ERROR"),
        ("not_a_server_error", "DELETE", 500, 405, ["2xx"], "FIXED"),
        ("positive_data_acceptance", "GET", 401, 401, ["2xx", "401"], "FIXED"),
    ],
    ids=[
        "rate-limited",
        "server-error-rate-limited",
        "undocumented-status-rate-limited",
        "undocumented-status-fixed",
        "undeclared-method-rate-limited",
        "undeclared-method-refused",
        "status-accepted-in-config",
    ],
)
def test_replay_counts_only_responses_that_show_a_fix(
    cli, app_runner, ctx, tmp_path, check, method, recorded, current, accepted, expected
):
    app = ctx.openapi.make_flask_app(
        {"/data": {"get": {"responses": {"200": {"description": "OK"}, "429": {"description": "Busy"}}}}}
    )
    statuses = [recorded]

    @app.route("/data", methods=["GET", "DELETE"])
    def data():
        return {}, statuses[-1] if request.method == method else 200

    config = {
        "phases": {"coverage": {"unexpected-methods": ["DELETE"]}},
        "checks": {"positive_data_acceptance": {"expected-statuses": ["2xx"]}},
    }
    cli.run(app_runner.openapi_url(app), f"--checks={check}", "--phases=coverage", config=config)
    recorded_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert recorded_files

    statuses.append(current)
    config["checks"]["positive_data_acceptance"]["expected-statuses"] = accepted
    result = cli.main("replay", config=config)

    assert {status for status, _ in _outcomes(result)} == {expected}, result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == (recorded_files if expected == "ERROR" else [])


def test_replay_base_url_override(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    schema_url, base = _users_app(ctx, app_runner)
    # Recorded against a dead host; the live schema still loads and --url redirects traffic to it.
    _write_crash(
        tmp_path,
        crash_factory,
        url="http://nonexistent-host:9999/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "broken"}',
    )

    assert cli.main("replay", str(tmp_path), "--url", base.replace("http://", "http://user:secret@")) == snapshot_cli


def test_replay_uses_recorded_base_url_without_override(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # Without --url, a crash from a file-based schema (no servers) must replay against the manifest's base URL.
    received = []
    app = ctx.openapi.make_flask_app({"/boom": {"get": {}}})

    @app.route("/boom")
    def boom():
        received.append(True)
        return jsonify([])

    base = app_runner.openapi_url(app).rsplit("/", 1)[0]
    schema_file = tmp_path / "openapi.json"
    schema_file.write_text(json.dumps(ctx.openapi.build_schema({"/boom": {"get": {}}})))
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    _write_crash(
        crash_dir,
        crash_factory,
        url=f"{base}/boom",
        schema_location=str(schema_file),
        path_template="/boom",
        status=500,
        body='{"error": "boom"}',
    )

    result = cli.main("replay", "--keep")
    assert result == snapshot_cli
    assert received, result.output


def test_replay_keep_flag(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path)

    assert cli.main("replay", str(crash_file), "--keep") == snapshot_cli
    assert crash_file.exists()


def test_replay_missing_path_is_errored_not_crash(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # An endpoint removed since recording is reported as errored, not aborted with a traceback.
    schema_url, base = _users_app(ctx, app_runner)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{base}/gone",
        schema_location=schema_url,
        path_template="/gone",
        status=500,
        body='{"error": "boom"}',
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli


def test_replay_removed_method_is_resent_via_sibling_operation(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    # The recorded method is no longer declared, but another operation on the same path still is.
    app = ctx.openapi.make_flask_app({"/users": {"post": {}}})

    @app.route("/users", methods=["GET", "POST"])
    def users():
        if request.method == "GET":
            return jsonify({"error": "still broken"}), 500
        return jsonify({})

    schema_url = app_runner.openapi_url(app)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "still broken"}',
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


def test_replay_corrupt_meta_is_errored_not_crash(cli, app_runner, ctx, tmp_path, snapshot_cli):
    # A crash file whose metadata no longer decodes is reported errored and kept, without a traceback.
    schema_url, base = _users_app(ctx, app_runner)
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    CrashWriter(directory=crash_dir).open(schema_location=schema_url, base_url=base)
    (crash_dir / "corrupt.json").write_text(
        json.dumps(
            {
                "operation": "GET /users",
                "method": "GET",
                "path_template": "/users",
                "fingerprint": "metadrift",
                "case_id": "Md1234",
                "code_sample": f"curl {base}/users",
                "sequence": [
                    {
                        "method": "GET",
                        "url": f"{base}/users",
                        "url_template": "/users",
                        "headers": {},
                        "response": {"status_code": 500, "headers": {"content-type": "application/json"}, "body": "{}"},
                        "link": None,
                        "checks": [{"name": "not_a_server_error", "status": "failure", "message": "boom"}],
                        "meta": {"bogus": 1},
                        "path": "/users",
                    }
                ],
            }
        )
    )

    assert cli.main("replay", "--keep") == snapshot_cli


def test_replay_default_finds_named_project_crashes(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # Replay with no path discovers crashes stored under any project directory, not only the unnamed default.
    schema_url, base = _users_app(ctx, app_runner)
    titled_dir = tmp_path / ".schemathesis" / "test" / "cache" / "crashes"
    titled_dir.mkdir(parents=True, exist_ok=True)
    crash_file = _write_crash(
        titled_dir,
        crash_factory,
        url=f"{base}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "was broken"}',
    )

    assert cli.main("replay") == snapshot_cli
    assert not crash_file.exists()


def test_replay_unsupported_method_crash(cli, ctx, tmp_path):
    # A crash whose method has no declared operation (e.g. TRACE) is re-sent via another operation on the path.
    app = ctx.openapi.make_flask_app(
        {
            "/api/thing/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/api/thing/<id>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "TRACE"])
    def thing(id):
        return jsonify({"ok": True})

    run = cli.run_openapi_app(app, "--phases=coverage", "-c", "unsupported_method")
    case_id = re.search(r"st replay (\S+)", run.stdout).group(1)

    result = cli.main("replay", case_id)

    assert result.exit_code == 1, result.output
    assert "Wrong response to undeclared method" in result.output
    assert "operation not found" not in result.output
    assert "TRACE /api/thing/{id}" in result.output, result.output
    assert "GET /api/thing/{id}" not in result.output, result.output


def test_replay_by_case_id_removes_fixed_crash(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # Replaying by bare case ID removes the fixed crash from its real directory, not the current one.
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    crash_file = _users_crash(ctx, app_runner, crash_factory, crash_dir, case_id="Cd7Xy9")

    assert cli.main("replay", "Cd7Xy9") == snapshot_cli
    assert not crash_file.exists()


def test_replay_by_case_id_from_earlier_run_of_same_failure(cli, ctx, tmp_path):
    api = ctx.openapi.apps.failure()
    case_ids = [
        re.search(r"st replay (\S+)", cli.run(api.schema_url, "--max-examples=1", "--phases=fuzzing").stdout).group(1)
        for _ in range(2)
    ]
    [crash_file] = _list_crash_files(crash_cache_dir(tmp_path))
    crash = json.loads(crash_file.read_text())

    result = cli.main("replay", case_ids[0], "--keep")

    assert (crash["case_id"], crash["aliases"]) == (case_ids[1], [case_ids[0]])
    assert (result.exit_code, re.findall(r"Test Case ID: (\S+)", result.stdout)) == (1, [case_ids[1]]), result.output


def test_replay_by_case_id_without_aliases(cli, app_runner, ctx, crash_factory, tmp_path):
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    crash_file = _users_crash(ctx, app_runner, crash_factory, crash_dir, case_id="Old456")
    data = json.loads(crash_file.read_text())
    del data["aliases"]
    crash_file.write_text(json.dumps(data))

    result = cli.main("replay", "Old456")

    assert (result.exit_code, crash_file.exists()) == (0, False), result.output


def _passing_failure_route(ctx, app_runner):
    # Another API with the same `GET /api/failure` label, where the operation passes.
    app = ctx.openapi.make_flask_app({"/api/failure": {"get": {}}})

    @app.route("/api/failure")
    def failure():
        return jsonify({})

    return app_runner.openapi_url(app)


@pytest.mark.parametrize(
    "other_api",
    [
        lambda ctx, app_runner: ctx.openapi.apps.success().schema_url,
        _passing_failure_route,
    ],
    ids=["different-operations", "same-operation-passing"],
)
def test_replay_case_after_run_against_another_api(cli, app_runner, ctx, snapshot_cli, other_api):
    run = cli.run(ctx.openapi.apps.failure().schema_url, "--max-examples=1", "--phases=fuzzing")
    case_id = re.search(r"st replay (\S+)", run.stdout).group(1)
    cli.run(other_api(ctx, app_runner), "--max-examples=1", "--phases=fuzzing")

    assert cli.main("replay", case_id, "--keep") == snapshot_cli


def test_replay_file_schema_of_a_moved_project_from_another_directory(cli, ctx, tmp_path):
    api = ctx.openapi.apps.failure()
    (tmp_path / "openapi.json").write_text(json.dumps(api.spec))
    cli.run("openapi.json", f"--url={api.base_url}", "--max-examples=1", "--phases=fuzzing")
    moved = tmp_path / "moved"
    moved.mkdir()
    for name in ("openapi.json", ".schemathesis"):
        (tmp_path / name).rename(moved / name)

    result = cli.main("replay", str(crash_cache_dir(moved)), "--keep")

    assert (result.exit_code, re.findall(r"^  ([+x!] [A-Z]+) (.+)$", result.stdout, re.MULTILINE)) == (
        1,
        [("x FAILED", "GET /api/failure")],
    ), result.output


@pytest.mark.parametrize(
    ("options", "setting"),
    [(["--origin={base_url}"], None), ([], {"origin": "{base_url}"})],
    ids=["option", "config"],
)
def test_replay_after_run_with_origin(cli, ctx, tmp_path, options, setting):
    api = ctx.openapi.apps.failure()
    schema = {
        **api.spec,
        "servers": [{"url": "http://production.example/api"}],
        "paths": {path.removeprefix("/api"): item for path, item in api.spec["paths"].items()},
    }
    (tmp_path / "openapi.json").write_text(json.dumps(schema))
    options = [option.format(base_url=api.base_url) for option in options]
    config = setting and {key: value.format(base_url=api.base_url) for key, value in setting.items()}
    cli.run("openapi.json", *options, "--max-examples=1", "--phases=fuzzing", config=config)

    result = cli.main("replay", "--keep", config=config)

    assert (result.exit_code, re.findall(r"^  ([+x!] [A-Z]+) (.+)$", result.stdout, re.MULTILINE)) == (
        1,
        [("x FAILED", "GET /failure")],
    ), result.output


def test_replay_applies_per_operation_headers(cli, app_runner, ctx, crash_factory, tmp_path):
    received = []

    def protected():
        received.append(request.headers.get("X-Op-Key"))
        return jsonify({"error": "boom"}), 500

    crash_file = _get_crash(
        ctx, app_runner, crash_factory, tmp_path, protected, path="/protected", body='{"error": "boom"}'
    )

    cli.main(
        "replay",
        str(crash_file),
        "--keep",
        config={"operations": [{"include-name": "GET /protected", "headers": {"X-Op-Key": "secret"}}]},
    )

    assert received == ["secret"]


def test_build_case_drops_stale_framing_headers(ctx, crash_factory):
    # Stale framing headers (Content-Length, Host) are dropped so the re-sent request isn't misframed.
    operation = ctx.openapi.load_operation("GET /users")
    crash = crash_factory.single(
        path="/users",
        status=500,
        request_headers={"Content-Length": "999", "Host": "old-host", "X-Trace": "keep"},
    )

    case = _build_case(operation, crash.sequence[0])

    lowered = {k.lower() for k in case.headers}
    assert "x-trace" in lowered
    assert "content-length" not in lowered
    assert "host" not in lowered


def test_build_case_drops_stale_cookie_header(ctx, crash_factory):
    # A recorded Cookie header would override the structured cookies, so it is dropped.
    operation = ctx.openapi.load_operation("GET /users")
    crash = crash_factory.single(
        path="/users",
        status=500,
        request_headers={"Cookie": "session=stale", "X-Trace": "keep"},
        cookies={"session": "fresh"},
    )

    case = _build_case(operation, crash.sequence[0])

    assert "cookie" not in {k.lower() for k in case.headers}
    assert case.cookies == {"session": "fresh"}


def _list_crash_files(directory: Path) -> list[Path]:
    return sorted(f for f in directory.rglob("*.json") if f.name != MANIFEST_FILENAME)


@pytest.mark.parametrize("fresh", ["fresh-123", "a%41b", "a?b"])
def test_replay_applies_terminal_step_link(cli, app_runner, ctx, tmp_path, crash_factory, fresh):
    # A linked step's path parameter is re-extracted from the previous response, not the stale recorded value.
    received = []
    app = ctx.openapi.make_flask_app(
        {
            "/tokens": {"get": {}},
            "/resource/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/tokens")
    def tokens():
        return jsonify({"id": fresh})

    @app.route("/resource/<id>")
    def resource(id):
        received.append(id)
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)

    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/tokens", status=200, body=json.dumps({"id": fresh}).encode()),
            Step(
                method="GET",
                path="/resource/{id}",
                status=500,
                body=b'{"error": "boom"}',
                path_parameters={"id": "stale-999"},
                link=Link(
                    operation_id="getResource",
                    parameters=[LinkParameter(location="path", name="id", expression="$response.body#/id")],
                ),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    cli.main("replay")

    assert received == [fresh]


def test_replay_applies_request_path_link(cli, app_runner, ctx, tmp_path, crash_factory):
    received = []
    app = ctx.openapi.make_flask_app(
        {
            "/folders/{id}": {"get": {"parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})]}},
            "/copies/{target}": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("path", "target", {"type": "string"}),
                        ctx.openapi.parameter("query", "folder", {"type": "string"}),
                    ],
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/folders/<id>")
    def folder(id):
        return jsonify({})

    @app.route("/copies/<target>")
    def copy(target):
        received.append((target, request.args["folder"]))
        return jsonify({"error": "boom"}), 500

    writer = _open_writer(tmp_path, app_runner.openapi_url(app))
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/folders/{id}", status=200, body=b"{}", path_parameters={"id": "a%2541b"}),
            Step(
                method="GET",
                path="/copies/{target}",
                status=500,
                body=b'{"error": "boom"}',
                path_parameters={"target": "stale"},
                query={"folder": "stale"},
                link=Link(
                    operation_id="copyFolder",
                    parameters=[
                        LinkParameter(location="path", name="target", expression="$request.path.id"),
                        LinkParameter(location="query", name="folder", expression="$request.path.id"),
                    ],
                ),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    cli.main("replay")

    assert received == [("a%41b", "a%41b")]


def test_replay_applies_non_path_link_parameter(cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli):
    # A link feeding a query parameter (not a path one) is re-extracted from the previous response.
    received = []
    app = ctx.openapi.make_flask_app(
        {
            "/tokens": {"get": {}},
            "/resource": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "token", {"type": "string"})],
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/tokens")
    def tokens():
        return jsonify({"token": "fresh-123"})

    @app.route("/resource")
    def resource():
        received.append(request.args.get("token"))
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)

    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/tokens", status=200, body=b'{"token": "fresh-123"}'),
            Step(
                method="GET",
                path="/resource",
                status=500,
                body=b'{"error": "boom"}',
                query={"token": "stale-999"},
                link=Link(
                    operation_id="getResource",
                    parameters=[LinkParameter(location="query", name="token", expression="$response.body#/token")],
                ),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    assert cli.main("replay") == snapshot_cli
    assert received == ["fresh-123"]


@pytest.mark.parametrize("name", ["\u65e5\u672c", "a\nb"], ids=["non-latin-1", "line-break"])
def test_replay_keeps_recorded_header_when_it_cannot_hold_the_new_link_value(
    cli, app_runner, ctx, tmp_path, crash_factory, name
):
    received = []
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"get": {}},
            "/profile": {"get": {"parameters": [ctx.openapi.parameter("header", "X-Name", {"type": "string"})]}},
        }
    )

    @app.route("/users")
    def users():
        return jsonify({"name": name})

    @app.route("/profile")
    def profile():
        received.append(request.headers.get("X-Name"))
        return jsonify({"error": "boom"}), 500

    writer = _open_writer(tmp_path, app_runner.openapi_url(app))
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/users", status=200, body=b'{"name": "recorded"}'),
            Step(
                method="GET",
                path="/profile",
                status=500,
                body=b'{"error": "boom"}',
                headers={"X-Name": "recorded"},
                link=Link(
                    operation_id="getProfile",
                    parameters=[LinkParameter(location="header", name="X-Name", expression="$response.body#/name")],
                ),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    result = cli.main("replay")

    assert (_outcomes(result), received) == ([("FAILED", "GET /profile")], ["recorded"]), result.output


@pytest.mark.parametrize(
    ("source_body", "request_body", "case_body", "expected"),
    [
        # A link feeding a request body field is re-extracted fresh, not re-sent from the stale recorded body.
        ({"token": "fresh"}, {"token": "$response.body#/token"}, {"token": "stale"}, {"token": "fresh"}),
        ({"other": "no token here"}, "$response.body#/token", {"token": "recorded"}, {"token": "recorded"}),
        ({"token": "fresh"}, "$response.body", NOT_SET, {"token": "fresh"}),
        (
            {"token": "fresh"},
            {"user": {"id": "$response.body#/token"}},
            {"user": {"id": "stale", "name": "kept"}, "a": 1},
            {"user": {"id": "fresh", "name": "kept"}, "a": 1},
        ),
        (
            {"token": "new"},
            [{"id": "$response.body#/token"}],
            [{"id": "old", "name": "kept"}],
            [{"id": "new", "name": "kept"}],
        ),
        (
            {"ids": ["new"]},
            {"ids": "$response.body#/ids"},
            {"ids": ["old-1", "old-2"]},
            {"ids": ["new"]},
        ),
        (
            {"meta": {"size": 2, "state": "new"}},
            {"meta": "$response.body#/meta"},
            {"meta": {"size": 1}},
            {"meta": {"size": 2}},
        ),
        (
            {"meta": {"size": 2, "state": "new"}},
            {"meta": "$response.body#/meta"},
            {"meta": {"size": 1, "state": "old"}},
            {"meta": {"size": 2, "state": "new"}},
        ),
    ],
    ids=[
        "re-extract-field",
        "unresolvable-keeps-recorded",
        "wholesale",
        "nested-keeps-recorded-siblings",
        "top-level-array",
        "fewer-items-in-new-response",
        "read-only-field-not-recorded",
        "read-only-field-recorded",
    ],
)
def test_replay_request_body_link(
    cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli, source_body, request_body, case_body, expected
):
    received = []
    meta = {
        "type": "object",
        "properties": {"size": {"type": "integer"}, "state": {"type": "string", "readOnly": True}},
    }
    app = ctx.openapi.make_flask_app(
        {
            "/source": {"get": {}},
            "/target": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object", "properties": {"meta": meta}}),
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/source")
    def source():
        return jsonify(source_body)

    @app.route("/target", methods=["POST"])
    def target():
        received.append(request.get_json())
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)
    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/source", status=200, body=json.dumps(source_body).encode()),
            Step(
                method="POST",
                path="/target",
                status=500,
                body=b'{"error": "boom"}',
                case_body=case_body,
                media_type="application/json",
                link=Link(operation_id="target", request_body=request_body),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    assert cli.main("replay", "--keep") == snapshot_cli
    assert received == [expected]


def test_replay_reproduces_recorded_unit_failures(cli, ctx, tmp_path, snapshot_cli):
    api = ctx.openapi.apps.failure_multiple_failures_unsatisfiable()

    cli.run(api.schema_url, "--max-examples=3")

    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert crash_files, "Expected `schemathesis run` to record at least one crash"
    case_ids = [json.loads(f.read_text())["case_id"] for f in crash_files]
    # A case failing several checks is merged into a single block with one ID and all checks, not one per check.
    shared = next((cid for cid in case_ids if case_ids.count(cid) > 1), None)
    assert shared is not None, "Expected a case that failed multiple checks"

    assert cli.main("replay", "ZZZZZZ") == snapshot_cli

    by_id = cli.main("replay", shared, "--keep")
    assert (by_id.exit_code, "1 case" in by_id.output, f"{case_ids.count(shared)} failed" in by_id.output) == (
        1,
        True,
        True,
    ), by_id.output
    assert by_id.output.count(f"Test Case ID: {shared}") == 1

    result = cli.main("replay", "--keep")

    assert result.exit_code == 1
    assert f"{len(crash_files)} failed" in result.output
    assert "FIXED" not in result.output
    assert "CHANGED" not in result.output
    assert "ERROR" not in result.output


@pytest.mark.parametrize("root_type", ["Query", "RootQuery"])
def test_replay_graphql_crash(cli, ctx, tmp_path, root_type):
    @strawberry.type(name=root_type)
    class Query:
        @strawberry.field
        def boom(self) -> str:
            raise RuntimeError("planted")

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    run = cli.run(api.schema_url, "--max-examples=1", "--phases=fuzzing")
    case_id = json.loads(_list_crash_files(crash_cache_dir(tmp_path))[0].read_text())["case_id"]

    result = cli.main("replay", case_id, "--keep")

    assert (result.exit_code, "ERROR" in result.output, "1 failed" in result.output) == (1, False, True), result.output
    # Replay labels the case with the same operation label as the run.
    assert (
        re.findall(r"^_+ (.+?) _+$", run.stdout, re.MULTILINE),
        re.findall(r"^_+ (.+?) _+$", result.stdout, re.MULTILINE),
        re.findall(r"^  x FAILED (.+)$", result.stdout, re.MULTILINE),
    ) == ([f"{root_type}.boom"],) * 3, result.output


def test_replay_graphql_crash_at_a_wrong_url_is_errored(cli, ctx, tmp_path):
    @strawberry.type
    class Query:
        @strawberry.field
        def boom(self) -> str:
            raise RuntimeError("planted")

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    cli.run(api.schema_url, "--max-examples=1", "--phases=fuzzing")
    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert crash_files

    result = cli.main("replay", f"--url={api.schema_url}/unknown")

    assert _outcomes(result) == [("ERROR", "Query.boom")], result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == crash_files


def test_replay_graphql_stateful_crash(cli, ctx, tmp_path):
    api = ctx.graphql.apps.generic_id_pool()
    cli.run(api.schema_url, "--max-examples=20", "--phases=stateful", "--mode=positive", "--seed=42")
    crash = json.loads(_list_crash_files(crash_cache_dir(tmp_path))[0].read_text())
    assert len(crash["sequence"]) > 1

    result = cli.main("replay", crash["case_id"], "--keep")

    assert (result.exit_code, "ERROR" in result.output, "1 failed" in result.output) == (1, False, True), result.output


@pytest.mark.parametrize(("fixed", "expected"), [(False, "x FAILED"), (True, "+ FIXED")], ids=["buggy", "fixed"])
def test_replay_graphql_reextracts_created_ids_on_fresh_server(cli, ctx, tmp_path, fixed, expected):
    api = ctx.graphql.apps.generic_id_pool()
    cli.run(api.schema_url, "--max-examples=20", "--phases=stateful", "--mode=positive", "--seed=42")
    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    # A fresh server knows none of the recorded ids, so only an id taken from its own response reaches the bug.
    fresh = ctx.graphql.apps.generic_id_pool(fixed=fixed)

    result = cli.main("replay", f"--url={fresh.schema_url}")

    assert (
        re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE),
        [path.exists() for path in crash_files],
    ) == ([expected] * 2, [not fixed] * 2), result.output


def test_replay_graphql_sends_recorded_id_without_json_response(cli, ctx, app_runner, tmp_path):
    api = ctx.graphql.apps.generic_id_pool()
    cli.run(api.schema_url, "--max-examples=20", "--phases=stateful", "--mode=positive", "--seed=42")
    elsewhere = Flask(__name__)

    @elsewhere.route("/graphql", methods=["POST"])
    def graphql():
        if request.json["query"].startswith("mutation"):
            return "unavailable"
        return jsonify({"data": None, "errors": [{"message": "planted", "path": ["user"]}]})

    result = cli.main("replay", f"--url={app_runner.openapi_url(elsewhere, path='/graphql')}", "--keep")

    assert re.findall(r'^ +2  POST  /graphql  200  ~  (\w+) = "[^"]+" \((.+)\)$', result.stdout, re.MULTILINE) == [
        ("authorId", "recorded, not re-extracted"),
        ("id", "recorded, not re-extracted"),
    ], result.output


def test_replay_graphql_lists_no_link_for_explored_id(cli, ctx, tmp_path):
    api = ctx.graphql.serve(bookstore.unknown_id_failure())
    cli.run(api.schema_url, "--max-examples=20", "--phases=stateful", "--mode=positive", "--seed=42")

    result = cli.main("replay", "--keep")

    # The failing step sends a generated id instead of the one its parent created.
    steps = re.findall(r"^ +\d+  POST  /graphql  200(.*)$", result.stdout, re.MULTILINE)
    assert ["from step 1" in step for step in steps] == [False, True, True, False], result.output


def test_replay_graphql_crash_on_generated_id_is_fixed_once_the_server_accepts_it(cli, ctx, tmp_path):
    # The failing step sent a generated id, so no value from an earlier response can go stale.
    api = ctx.graphql.serve(bookstore.unknown_id_failure())
    cli.run(api.schema_url, "--max-examples=50", "--phases=stateful", "--mode=positive", "--seed=2")
    crash_file = _list_crash_files(crash_cache_dir(tmp_path))[0]
    assert len(json.loads(crash_file.read_text())["sequence"]) == 2
    fixed = ctx.graphql.serve(bookstore.unknown_id_failure(fixed=True))

    result = cli.main("replay", f"--url={fixed.schema_url}")

    assert (re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE), crash_file.exists()) == (
        ["+ FIXED"],
        False,
    ), result.output


def test_graphql_crash_url_template_is_endpoint_url(cli, ctx, tmp_path):
    @strawberry.type
    class Query:
        @strawberry.field
        def boom(self) -> str:
            raise RuntimeError("planted")

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    cli.run(api.schema_url, "--max-examples=1", "--phases=fuzzing")
    step = json.loads(_list_crash_files(crash_cache_dir(tmp_path))[0].read_text())["sequence"][0]

    assert (step["url"], step["url_template"]) == (api.schema_url, api.schema_url)


def test_soap_crash_url_template_is_endpoint_url(cli, ctx, tmp_path):
    server = ctx.soap.serve(tickets.failing_tickets())
    cli.run(server.wsdl_url, "--max-examples=1", "--phases=fuzzing", "--include-name=Tickets.OpenTicket")
    step = json.loads(_list_crash_files(crash_cache_dir(tmp_path))[0].read_text())["sequence"][0]

    url = f"{server.base_url}/soap?v=2"
    assert (step["url"], step["url_template"]) == (url, url)


ORDER_NOT_FOUND = '<detail><OrderNotFound xmlns="urn:orders"><id>7</id></OrderNotFound></detail>'
ORDER_CANCELLED = '<CancelOrderResponse xmlns="urn:orders"><cancelled>true</cancelled></CancelOrderResponse>'
INVALID_ORDER = ORDER_CANCELLED.replace("true", "maybe")
# Deeper than the parser reads.
TOO_DEEP = "<x>" * 1000 + "</x>" * 1000


def _soap_fault(code, detail="", reason="Failed"):
    return (
        f"<soap:Fault><faultcode>soap:{code}</faultcode><faultstring>{reason}</faultstring>{detail}</soap:Fault>",
        500,
    )


@pytest.mark.parametrize(
    ("recorded", "replayed", "expected"),
    [
        (_soap_fault("Server"), ("Not found", 404), "ERROR"),
        (_soap_fault("Server"), _soap_fault("Server", ORDER_NOT_FOUND), "ERROR"),
        (_soap_fault("Server"), _soap_fault("Client"), "FIXED"),
        (_soap_fault("Server"), (ORDER_CANCELLED, 200), "FIXED"),
        (_soap_fault("Custom", reason="no such table: orders"), _soap_fault("Custom"), "ERROR"),
        ((INVALID_ORDER, 200), _soap_fault("Client"), "ERROR"),
        ((INVALID_ORDER, 200), _soap_fault("Server", ORDER_NOT_FOUND), "FIXED"),
        ((INVALID_ORDER, 200), ("Not found", 404), "ERROR"),
        ((INVALID_ORDER, 200), (ORDER_CANCELLED, 200), "FIXED"),
        (("not XML", 200), ("Not found", 404), "ERROR"),
        (("not XML", 200), (ORDER_CANCELLED, 200), "FIXED"),
        (_soap_fault("Server"), (TOO_DEEP, 200), "ERROR"),
        ((INVALID_ORDER, 200), (TOO_DEEP, 200), "ERROR"),
    ],
    ids=[
        "server-fault-then-no-envelope",
        "server-fault-then-declared-fault",
        "server-fault-then-rejection",
        "server-fault-then-success",
        "database-error-then-fault-without-a-verdict",
        "invalid-message-then-rejection",
        "invalid-message-then-declared-fault",
        "invalid-message-then-no-envelope",
        "invalid-message-then-valid-message",
        "malformed-envelope-then-no-envelope",
        "malformed-envelope-then-valid-message",
        "server-fault-then-too-deep-message",
        "invalid-message-then-too-deep-message",
    ],
)
def test_soap_replay_is_fixed_only_when_the_response_shows_it(cli, ctx, tmp_path, recorded, replayed, expected):
    server = ctx.soap.serve(orders.orders_with_response(lambda: recorded))
    cli.run(
        server.wsdl_url, "--mode=positive", "--max-examples=1", "--phases=fuzzing", "--include-name=Orders.CancelOrder"
    )
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))

    responding_again = ctx.soap.serve(orders.orders_with_response(lambda: replayed))
    result = cli.main("replay", f"--url={responding_again.base_url}/soap")

    outcomes = re.findall(r"^  [+x!] ([A-Z]+)", result.stdout, re.MULTILINE)
    assert (outcomes, crash_file.exists()) == ([expected], expected == "ERROR"), result.output
    # The status the server sent, not the one its fault stands for.
    assert set(re.findall(r"the (\d+) response", result.stdout)) <= {str(replayed[1])}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [(("Not found", 404), "ERROR"), (("OK", 200), "ERROR"), (_soap_fault("Client"), "FIXED")],
    ids=["unknown-path", "no-envelope", "rejection"],
)
def test_soap_accepted_invalid_data_is_fixed_only_when_the_service_answers(cli, ctx, tmp_path, answer, expected):
    answers = [(ORDER_CANCELLED, 200)]
    server = ctx.soap.serve(orders.orders_with_response(lambda: answers[-1]))
    run = (
        server.wsdl_url,
        "--mode=negative",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=negative_data_rejection",
        "--include-name=Orders.CancelOrder",
    )
    cli.run(*run)
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))
    answers.append(answer)

    result = cli.main("replay", "--keep")
    cli.run(*run)

    outcomes = re.findall(r"^  [+x!] ([A-Z]+)", result.stdout, re.MULTILINE)
    assert (outcomes, crash_file.exists()) == ([expected], expected == "ERROR"), result.output


@skip_on_windows
@pytest.mark.parametrize(
    ("replayed", "path", "expected"),
    [
        (_soap_fault("Server"), "/soap", "ERROR"),
        (_soap_fault("Client"), "/soap", "FIXED"),
        (("Internal error", 500), "/soap", "ERROR"),
        (_soap_fault("Client"), "/unknown", "ERROR"),
    ],
    ids=["server-fault", "rejection", "no-envelope", "unknown-path"],
)
def test_soap_replay_of_a_dropped_connection(cli, ctx, tmp_path, replayed, path, expected):
    server = ctx.soap.serve(orders.orders_with_response(lambda: (_drop_connection(), 200)))
    cli.run(
        server.wsdl_url, "--mode=positive", "--max-examples=1", "--phases=fuzzing", "--include-name=Orders.CancelOrder"
    )
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))

    responding_again = ctx.soap.serve(orders.orders_with_response(lambda: replayed))
    result = cli.main("replay", f"--url={responding_again.base_url}{path}")

    outcomes = re.findall(r"^  [+x!] ([A-Z]+)", result.stdout, re.MULTILINE)
    assert (outcomes, crash_file.exists()) == ([expected], expected == "ERROR"), result.output


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=stateful", "--mode=positive"),
        ("fuzz", "--max-time=120", "--mode=positive"),
        ("fuzz", "--max-time=120", "--mode=negative", "--exclude-checks=negative_data_rejection"),
    ],
    ids=["run", "fuzz", "fuzz-with-invalid-requests"],
)
@pytest.mark.parametrize(
    ("service", "value"),
    [(tickets.folders, "target/@id"), (tickets.ticket_list, "ticket")],
    ids=["attribute", "last-item-of-a-list"],
)
def test_soap_replay_takes_linked_values_from_new_responses(cli, ctx, tmp_path, service, value, command):
    name, *options = command
    cli.main(name, ctx.soap.serve(service()).wsdl_url, "--seed=1", "--max-failures=1", *options)
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))

    # Values the recorded responses had are unknown to a service that starts again.
    started_again = ctx.soap.serve(service())
    result = cli.main("replay", f"--url={started_again.base_url}/soap")

    outcomes = re.findall(r"^  [+x!] ([A-Z]+)", result.stdout, re.MULTILINE)
    assert (outcomes, crash_file.exists()) == (["FAILED"], True), result.output
    assert re.search(rf'{value} = "[^"]+" \(was "[^"]+", from step 1\)', result.stdout), result.output


def test_soap_replay_of_an_accepted_invalid_request(cli, ctx, tmp_path):
    responses = [(ORDER_CANCELLED, 200)]
    bodies = []
    service = orders.orders_with_response(lambda: responses[-1])

    @service.server.before_request
    def record():
        if request.method == "POST":
            bodies.append(request.get_data())

    server = ctx.soap.serve(service)
    cli.run(
        server.wsdl_url,
        "--max-examples=1",
        "--mode=negative",
        "--phases=fuzzing",
        "--include-name=Orders.CancelOrder",
        "--checks=negative_data_rejection",
    )
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))
    sent = set(bodies)
    bodies.clear()

    result = cli.main("replay")
    assert "x FAILED" in result.stdout, result.stdout
    assert "The service accepted a request that does not match the WSDL" in result.stdout
    assert set(bodies) <= sent
    assert crash_file.exists()

    responses.append(_soap_fault("Client"))
    result = cli.main("replay")
    assert "+ FIXED" in result.stdout, result.stdout
    assert not crash_file.exists()


ACCEPTED = (ORDER_CANCELLED, 200)
AUTHORIZATION = "--header=Authorization: Bearer x"


@pytest.mark.parametrize(
    ("with_credentials", "without_credentials", "options", "expected"),
    [
        (ACCEPTED, ACCEPTED, [AUTHORIZATION], "x FAILED"),
        (ACCEPTED, _soap_fault("Client"), [AUTHORIZATION], "+ FIXED"),
        (ACCEPTED, ("Unauthorized", 401), [AUTHORIZATION], "+ FIXED"),
        # Nothing shows what the service does without credentials.
        (_soap_fault("FailedAuthentication"), _soap_fault("Client"), [AUTHORIZATION], "! ERROR"),
        (ACCEPTED, ("Bad Gateway", 502), [AUTHORIZATION], "! ERROR"),
        (ACCEPTED, ACCEPTED, [], "x FAILED"),
    ],
    ids=["ignored", "fault", "401", "credentials-refused", "proxy-error", "masked-credentials"],
)
def test_soap_replay_of_an_accepted_call_without_credentials(
    cli, ctx, tmp_path, with_credentials, without_credentials, options, expected
):
    responses = [ACCEPTED, ACCEPTED]
    server = ctx.soap.serve(orders.orders_with_response(lambda: responses["Authorization" not in request.headers]))
    cli.run(
        server.wsdl_url,
        "--mode=positive",
        "--phases=fuzzing",
        "--max-examples=10",
        "--checks=ignored_auth",
        "--include-name=Orders.CancelOrder",
        AUTHORIZATION,
    )
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))
    responses[:] = [with_credentials, without_credentials]

    result = cli.main("replay", *options)

    assert expected in result.stdout, result.output
    assert crash_file.exists() is (expected != "+ FIXED")
    assert ("# without credentials" in result.stdout) is (expected == "x FAILED")


@pytest.mark.parametrize(
    ("is_required", "has_login", "expected"),
    [(False, True, "x FAILED"), (True, True, "+ FIXED"), (False, False, "! ERROR")],
    ids=["ignored", "required", "login-not-configured"],
)
def test_soap_replay_of_an_ignored_ws_security_login(cli, ctx, tmp_path, is_required, has_login, expected):
    config = {"auth": orders.RequiredLogin(username="alice", password="secret").config}
    # A service that takes any login, or requires one that is valid.
    service = tickets.tickets()
    cli.run(
        ctx.soap.serve(service).wsdl_url,
        "--mode=positive",
        "--phases=fuzzing",
        "--max-examples=10",
        "--checks=ignored_auth",
        "--include-name=Tickets.OpenTicket",
        config=config,
    )
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))
    if is_required:
        service = orders.RequiredLogin(username="alice", password="secret").protect(tickets.tickets())
    server = ctx.soap.serve(service)

    result = cli.main("replay", f"--url={server.base_url}/soap", config=config if has_login else {})

    assert expected in result.stdout, result.output
    assert crash_file.exists() is not is_required


def test_openapi_crash_url_template_keeps_path_placeholders(cli, app_runner, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/api/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer", "enum": [7]})],
                }
            }
        }
    )

    @app.route("/api/items/<int:item_id>")
    def item(item_id):
        return jsonify({}), 500

    base_url = app_runner.openapi_url(app, path="")
    cli.run(f"{base_url}/openapi.json", "--max-examples=1", "--phases=fuzzing")
    step = json.loads(_list_crash_files(crash_cache_dir(tmp_path))[0].read_text())["sequence"][0]

    assert (step["url"], step["url_template"]) == (f"{base_url}/api/items/7", f"{base_url}/api/items/{{id}}")


def test_replay_reuses_disabled_tls_verification(cli, app_runner, tmp_path):
    port = app_runner.run_https_flask_app(openapi_basic.failure().server)
    cli.run(f"https://127.0.0.1:{port}/openapi.json", "--tls-verify=false")
    assert _list_crash_files(crash_cache_dir(tmp_path))

    result = cli.main("replay", "--keep")

    assert result.exit_code == 1, result.output
    assert "1 failed" in result.output


def test_replay_failure_order_matches_run(cli, ctx, tmp_path):
    # Replay orders a case's checks by severity like a run, not by crash-file name.
    app = ctx.openapi.make_flask_app(
        {"/boom": {"get": {"responses": {"500": ctx.openapi.response({"type": "object"}, description="Error")}}}}
    )

    @app.route("/boom")
    def boom():
        return Response('{"error": "boom"}', status=500, content_type="text/plain")

    run = cli.run_openapi_app(app)

    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    case_ids = [json.loads(f.read_text())["case_id"] for f in crash_files]
    shared = next((cid for cid in case_ids if case_ids.count(cid) > 1), None)
    assert shared is not None, run.output

    def titles(output: str) -> list[str]:
        block = output.split(f"Test Case ID: {shared}", 1)[1].split("\n[", 1)[0]
        return re.findall(r"^- (\S.*?)(?:  \(\d+ violations\))?$", block, re.MULTILINE)

    run_titles = titles(run.output)
    assert run_titles[0] == "ST101 Server error", run.output

    result = cli.main("replay", shared, "--keep")

    assert titles(result.output) == run_titles, result.output


def test_timing_only_failure_not_recorded_or_hinted(cli, ctx, tmp_path):
    # A timing-only failure is not recorded as a crash and the run output adds no replay hint for a missing file.
    api = ctx.openapi.apps.success()

    result = cli.run(api.schema_url, "--max-response-time=0.0001", "--max-examples=1")

    assert result.exit_code == 1
    assert "Response time" in result.output
    assert "st replay" not in result.output
    assert not _list_crash_files(crash_cache_dir(tmp_path))


def _write_not_found_crash(app_runner, ctx, crash_factory, directory, responses, status, method="GET"):
    # The API is under `/api`, so the same path without this prefix is unknown to the server.
    operation = {"parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})], "responses": responses}
    app = ctx.openapi.make_flask_app({"/users/{id}": {"get": operation}})
    app.add_url_rule("/api/users/<user_id>", "user", lambda user_id: ("{}", status), methods=["GET", "TRACE"])
    schema_url = app_runner.openapi_url(app)
    base_url = schema_url.rsplit("/", 1)[0]
    crash_file = _write_crash(
        directory,
        crash_factory,
        method=method,
        url=f"{base_url}/api/users/7",
        schema_location=schema_url,
        path_template="/users/{id}",
        path_parameters={"id": 7},
        status=500,
        body="{}",
    )
    recorded = json.loads(crash_file.read_text())
    recorded["sequence"][0]["url_template"] = f"{base_url}/api/users/{{id}}"
    crash_file.write_text(json.dumps(recorded))
    return base_url, crash_file


DOCUMENTED_NOT_FOUND = {"200": {"description": "OK"}, "404": {"description": "Not found"}}


@pytest.mark.parametrize(
    ("responses", "status", "base_path", "method", "expected"),
    [
        (DOCUMENTED_NOT_FOUND, 404, "/api", "GET", "FIXED"),
        ({"200": {"description": "OK"}, "4XX": {"description": "Error"}}, 404, "/api", "GET", "FIXED"),
        ({"200": {"description": "OK"}}, 404, "/api", "GET", "ERROR"),
        ({"200": {"description": "OK"}}, 410, "/api", "GET", "FIXED"),
        ({"200": {"description": "OK"}, "default": {"description": "Error"}}, 404, "/api", "GET", "ERROR"),
        (DOCUMENTED_NOT_FOUND, 404, "", "GET", "ERROR"),
        (DOCUMENTED_NOT_FOUND, 405, "/api", "GET", "ERROR"),
        (DOCUMENTED_NOT_FOUND, 405, "/api", "TRACE", "FIXED"),
    ],
    ids=[
        "documented",
        "documented-as-range",
        "undocumented",
        "undocumented-gone",
        "only-default-response",
        "url-without-base-path",
        "method-not-allowed",
        "undeclared-method-not-allowed",
    ],
)
def test_replay_with_not_found_response(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli, responses, status, base_path, method, expected
):
    base_url, crash_file = _write_not_found_crash(
        app_runner, ctx, crash_factory, tmp_path, responses, status, method=method
    )

    result = cli.main("replay", str(crash_file), f"--url={base_url}{base_path}")

    assert result == snapshot_cli
    assert ([status for status, _ in _outcomes(result)], crash_file.exists()) == ([expected], expected != "FIXED")


def _drop_connection():
    request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)
    return ""


def _unstable_app(ctx, respond):
    app = ctx.openapi.make_flask_app(
        {"/unstable": {"get": {"responses": {"200": {"description": "OK"}}}}, "/zebra": {"get": {}}}
    )
    app.add_url_rule("/unstable", "unstable", lambda: respond())
    app.add_url_rule("/zebra", "zebra", lambda: ("", 500))
    return app


def _outcomes(result):
    return re.findall(r"^  [+x?!] ([A-Z]+) +(.+)$", result.stdout, re.MULTILINE)


@skip_on_windows
@pytest.mark.parametrize(
    "arguments",
    [
        ("run", "--phases=coverage"),
        ("run", "--phases=fuzzing", "--max-examples=5"),
        ("run", "--phases=fuzzing", "--max-examples=5", "--continue-on-failure"),
        ("run", "--phases=coverage,fuzzing", "--max-examples=5"),
        ("fuzz", "--max-time=30"),
        ("fuzz", "--max-time=30", "--workers=4"),
    ],
    ids=["coverage", "fuzzing", "continue-on-failure", "two-phases", "fuzz", "fuzz-with-workers"],
)
def test_dropped_connection_is_replayed_by_its_case_id(cli, app_runner, ctx, tmp_path, arguments):
    app = _unstable_app(ctx, _drop_connection)
    command, *options = arguments
    run = cli.main(command, app_runner.openapi_url(app), "--include-path=/unstable", *options)

    (case_id,) = re.findall(r"^    st replay (\w+)$", run.stdout, re.MULTILINE)
    result = cli.main("replay", case_id)

    assert (result.exit_code, _outcomes(result)) == (1, [("FAILED", "GET /unstable")]), result.output
    assert len(_list_crash_files(crash_cache_dir(tmp_path))) == 1


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_response_cut_short_is_replayed_by_its_case_id(cli, app_runner, ctx, command):
    def cut_short():
        def body():
            yield '{"id": '
            raise RuntimeError("broken body")

        return Response(body())

    app = _unstable_app(ctx, cut_short)
    options = ["--max-time=30"] if command == "fuzz" else ["--phases=fuzzing"]
    run = cli.main(command, app_runner.openapi_url(app), "--include-path=/unstable", *options)

    (case_id,) = re.findall(r"^    st replay (\w+)$", run.stdout, re.MULTILINE)
    result = cli.main("replay", case_id)

    assert _outcomes(result) == [("FAILED", "GET /unstable")], result.output


def _write_crash_after_a_response(tmp_path, crash_factory, schema_url, *, steps=2):
    recorded = [
        Step(method="POST", path="/jobs", status=200),
        Step(method="GET", path="/users", status=200, checks=[FailingCheck(name="network_error")]),
    ]
    crash = crash_factory.chain(steps=recorded[-steps:])
    crash.sequence[-1] = replace(crash.sequence[-1], response_status=None, parent_index=None)
    _open_writer(tmp_path, schema_url).write(crash)


@skip_on_windows
@pytest.mark.parametrize(
    ("answered", "expected"),
    [(0, "FAILED"), (1, "FAILED"), (2, "FLAKY")],
    ids=["first-request", "second-request", "next-replay"],
)
def test_replay_reports_a_crash_at_any_request(cli, app_runner, ctx, crash_factory, tmp_path, answered, expected):
    app = ctx.openapi.make_flask_app({"/jobs": {"post": {}}, "/users": {"get": {}}})
    sent = []

    def respond():
        sent.append(request.path)
        return "{}" if len(sent) <= answered else _drop_connection()

    app.add_url_rule("/jobs", "jobs", respond, methods=["POST"])
    app.add_url_rule("/users", "users", respond)
    _write_crash_after_a_response(tmp_path, crash_factory, app_runner.openapi_url(app))

    result = cli.main("replay")

    assert _outcomes(result) == [(expected, "GET /users")], result.output


EXITING_SERVER = """
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

SCHEMA = {
    "openapi": "3.0.2",
    "info": {"title": "Test", "version": "1.0"},
    "paths": {
        "/jobs": {"post": {"responses": {"200": {"description": "OK"}}}},
        "/users": {"get": {"responses": {"200": {"description": "OK"}}}},
    },
}
remaining = int(os.environ["RESPONSES"])


class Handler(BaseHTTPRequestHandler):
    protocol_version = os.environ["PROTOCOL"]

    def log_message(self, *args):
        pass

    def respond(self):
        global remaining
        is_schema = self.path == "/openapi.json"
        remaining -= not is_schema
        is_last = remaining == 0
        if is_last:
            # Before the last response goes out, so that the next request is always refused.
            self.server.socket.close()
        body = json.dumps(SCHEMA if is_schema else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if is_last:
            os._exit(1)

    do_GET = do_POST = respond


HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
"""


@skip_on_windows
@pytest.mark.parametrize("protocol", ["HTTP/1.0", "HTTP/1.1"], ids=["new-connections", "reused-connection"])
@pytest.mark.parametrize(
    ("steps", "responses", "expected"),
    [(1, 1, "FAILED"), (2, 2, "FAILED"), (2, 4, "FLAKY"), (2, 3, "FLAKY")],
    ids=["one-request", "two-requests", "second-replay", "middle-of-the-second-replay"],
)
def test_replay_reports_a_server_that_exits_after_its_last_response(
    cli, subprocess_runner, crash_factory, tmp_path, steps, responses, expected, protocol
):
    port = subprocess_runner.run_app(EXITING_SERVER, env={"RESPONSES": str(responses), "PROTOCOL": protocol})
    _write_crash_after_a_response(tmp_path, crash_factory, f"http://127.0.0.1:{port}/openapi.json", steps=steps)

    result = cli.main("replay")

    assert _outcomes(result) == [(expected, "GET /users")], result.output
    assert ("passed 1 of 2 replays" in result.stdout) == (expected == "FLAKY")


def test_replay_of_a_crash_against_a_stopped_server(cli, app_runner, ctx, crash_factory, tmp_path):
    # Nothing was running to begin with, which says nothing about the crash.
    app = ctx.openapi.make_flask_app({"/jobs": {"post": {}}, "/users": {"get": {}}})
    _write_crash_after_a_response(tmp_path, crash_factory, app_runner.openapi_url(app))

    result = cli.main("replay", "--url", f"http://127.0.0.1:{unused_port()}")

    assert _outcomes(result) == [("ERROR", "GET /users")], result.output


@skip_on_windows
@pytest.mark.parametrize(
    ("responses", "expected"),
    [
        ([_drop_connection], "FAILED"),
        ([lambda: "{}", _drop_connection], "FLAKY"),
        ([lambda: "{}"], "FIXED"),
        ([lambda: ("{}", 400)], "FIXED"),
        ([lambda: ("{}", 500)], "ERROR"),
        ([lambda: ("Bad Gateway", 502)], "ERROR"),
        ([lambda: ("Unauthorized", 401)], "ERROR"),
        ([lambda: redirect("/login")], "ERROR"),
        ([lambda: ("Not Found", 404)], "ERROR"),
        ([lambda: ("Gone", 410)], "ERROR"),
    ],
    ids=[
        "dropped",
        "intermittent",
        "success",
        "rejection",
        "server-error",
        "proxy-error",
        "unauthorized",
        "sign-in-page",
        "not-found",
        "gone",
    ],
)
def test_replay_dropped_connection(cli, app_runner, ctx, tmp_path, snapshot_cli, responses, expected):
    pending = [_drop_connection]
    app = _unstable_app(ctx, lambda: (pending.pop(0) if len(pending) > 1 else pending[0])())
    cli.run(app_runner.openapi_url(app), "--phases=fuzzing", "--max-examples=1", "--include-path=/unstable")
    (crash_file,) = _list_crash_files(crash_cache_dir(tmp_path))
    pending[:] = responses

    result = cli.main("replay", str(crash_file))

    assert result == snapshot_cli
    assert (_outcomes(result), crash_file.exists()) == ([(expected, "GET /unstable")], expected != "FIXED")


@skip_on_windows
def test_replay_request_that_stops_the_server_is_sent_last(cli, app_runner, ctx, tmp_path):
    stopped = []

    def stop():
        stopped.append(True)
        return _drop_connection()

    app = _unstable_app(ctx, stop)
    app.before_request(lambda: _drop_connection() if stopped and request.path != "/openapi.json" else None)
    schema_url = app_runner.openapi_url(app)
    for path in ("/zebra", "/unstable"):
        cli.run(schema_url, "--phases=fuzzing", "--max-examples=1", f"--include-path={path}")
    stopped.clear()

    result = cli.main("replay")

    assert _outcomes(result) == [("FAILED", "GET /zebra"), ("FAILED", "GET /unstable")], result.output


@skip_on_windows
@pytest.mark.parametrize("is_rate_limited", [False, True], ids=["first-attempt", "after-rate-limit"])
def test_replay_dropped_connection_after_linked_request(cli, app_runner, ctx, is_rate_limited):
    user = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": ctx.openapi.response(user, description="Created")}}},
            "/users/{userId}": {
                "get": {"parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})]},
            },
        }
    )
    sent = []
    app.before_request(lambda: sent.append((request.method, request.path)))
    app.add_url_rule("/users", "create", lambda: (jsonify({"id": 7}), 201), methods=["POST"])
    rate_limited = set()

    @app.route("/users/<user_id>")
    def get_user(user_id):
        case_id = request.headers[SCHEMATHESIS_TEST_CASE_HEADER]
        if is_rate_limited and case_id not in rate_limited:
            rate_limited.add(case_id)
            return "", 429, {"Retry-After": "0"}
        return _drop_connection()

    run = cli.run(app_runner.openapi_url(app), "--phases=stateful", "--max-examples=5", "--seed=4", "--rate-limit=auto")
    (case_id,) = re.findall(r"^    st replay (\w+)$", run.stdout, re.MULTILINE)
    is_rate_limited = False
    sent.clear()

    result = cli.main("replay", case_id)

    assert _outcomes(result) == [("FAILED", "GET /users/{userId}")], result.output
    # A request dropped on a reused connection is sent again on a new one.
    requests = [captured for captured in sent if captured[1] != "/openapi.json"]
    assert requests == [("POST", "/users"), ("GET", "/users/7"), ("GET", "/users/7")]


@skip_on_windows
@pytest.mark.snapshot(replace_reproduce_with=False)
@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
def test_connection_dropped_on_a_request_of_a_check(cli, app_runner, ctx, tmp_path, phase):
    user = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": ctx.openapi.response(user, description="Created")}}},
            "/users/{userId}": {
                "get": {
                    "security": [{"Key": []}],
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer", "minimum": 0})],
                    "responses": {"200": {"description": "OK"}},
                },
            },
        },
        components={"securitySchemes": {"Key": {"type": "apiKey", "in": "header", "name": "X-Key"}}},
    )
    user_ids = [7]
    is_fixed = []
    app.add_url_rule("/users", "create", lambda: (jsonify({"id": user_ids[-1]}), 201), methods=["POST"])
    received = []

    @app.route("/users/<user_id>")
    def get_user(user_id):
        received.append((user_id, "X-Key" in request.headers))
        if request.headers.get("X-Key") == "secret":
            return jsonify({"id": 7})
        return ("", 401) if is_fixed else _drop_connection()

    run = cli.run(
        app_runner.openapi_url(app),
        f"--phases={phase}",
        "--max-examples=5",
        "--seed=4",
        "--checks=ignored_auth",
        "--header=X-Key: secret",
        "--report=har",
        f"--report-dir={tmp_path / 'reports'}",
    )
    (command,) = re.findall(r"^    curl -X GET .*$", run.stdout, re.MULTILINE)
    assert "X-Key" not in command
    assert "errored" in run.stdout.split("Test cases:")[1].split("Reports:")[0]
    (report,) = (tmp_path / "reports").iterdir()
    assert {
        (any(header["name"] == "X-Key" for header in entry["request"]["headers"]), entry["response"]["status"])
        for entry in json.loads(report.read_text())["log"]["entries"]
        if entry["request"]["method"] == "GET"
    } == {(True, 200), (False, 0)}

    (case_id,) = re.findall(r"^    st replay (\w+)$", run.stdout, re.MULTILINE)
    user_ids.append(8)
    received.clear()
    result = cli.main("replay", case_id, "--header=X-Key: secret")
    assert _outcomes(result) == [("FAILED", "GET /users/{userId}")], result.output
    # The ID comes from the response of this replay.
    assert phase == "fuzzing" or {user_id for user_id, _ in received} == {"8"}

    is_fixed.append(True)
    result = cli.main("replay", case_id, "--header=X-Key: secret")
    assert _outcomes(result) == [("FIXED", "GET /users/{userId}")], result.output


@pytest.mark.parametrize(
    ("job", "users", "expected"),
    [
        (200, 200, "FIXED"),
        (400, 200, "FIXED"),
        (404, 200, "ERROR"),
        (500, 200, "ERROR"),
        (200, 404, "ERROR"),
        (200, 500, "ERROR"),
    ],
    ids=[
        "both-accepted",
        "first-rejected",
        "first-not-found",
        "first-server-error",
        "second-not-found",
        "second-server-error",
    ],
)
def test_replay_of_a_crash_after_a_response(cli, app_runner, ctx, crash_factory, tmp_path, job, users, expected):
    # Either request may have crashed the server, and the data it crashed on can be missing on a new one.
    app = ctx.openapi.make_flask_app({"/jobs": {"post": {}}, "/users": {"get": {}}})
    app.add_url_rule("/jobs", "jobs", lambda: ("{}", job), methods=["POST"])
    app.add_url_rule("/users", "users", lambda: ("[]", users))
    crash = crash_factory.chain(
        steps=[
            Step(method="POST", path="/jobs", status=200),
            Step(method="GET", path="/users", status=200, checks=[FailingCheck(name="network_error")]),
        ]
    )
    crash.sequence[-1] = replace(crash.sequence[-1], response_status=None, parent_index=None)
    _open_writer(tmp_path, app_runner.openapi_url(app)).write(crash)

    result = cli.main("replay")

    assert _outcomes(result) == [(expected, "GET /users")], result.output


@skip_on_windows
def test_dropped_connection_crash_file_is_removed_once_the_operation_passes(cli, app_runner, ctx, tmp_path):
    respond = [_drop_connection]
    url = app_runner.openapi_url(_unstable_app(ctx, lambda: respond[0]()))
    arguments = (url, "--phases=fuzzing", "--max-examples=1", "--include-path=/unstable")
    cli.run(*arguments)
    assert _list_crash_files(crash_cache_dir(tmp_path))

    respond[0] = lambda: "{}"
    cli.run(*arguments)

    assert not _list_crash_files(crash_cache_dir(tmp_path))


def test_timeout_is_not_recorded_or_hinted(cli, ctx, tmp_path):
    api = ctx.openapi.apps.slow()

    result = cli.run(api.schema_url, "--request-timeout=0.001", "--phases=fuzzing", "--max-examples=1")

    assert "Read timed out" in result.output
    assert "st replay" not in result.output
    assert not _list_crash_files(crash_cache_dir(tmp_path))


def test_replay_kitchen_sink_at_scale(cli, ctx, tmp_path):
    api = ctx.openapi.serve(openapi_basic.kitchen_sink())

    # /api/flaky is non-deterministic; sanitization would mask the `key` body field, which replay cannot restore.
    cli.run(
        api.schema_url,
        "--max-examples=2",
        "--phases=fuzzing",
        "--exclude-path=/api/flaky",
        "--output-sanitize=false",
    )

    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert len(crash_files) >= 10, f"Expected many crashes from kitchen sink, got {len(crash_files)}"

    result = cli.main("replay", "--keep")

    assert result.exit_code == 1
    assert "ERROR" not in result.output
    # Most recordings reproduce; a few may drift from server-side ordering/serialization noise.
    match = re.search(r"(\d+) failed", result.output)
    assert match is not None
    failing = int(match.group(1))
    assert failing >= len(crash_files) - 4, f"{failing}/{len(crash_files)} reproduced; output:\n{result.output}"


def test_replay_stateful_chain(cli, ctx, tmp_path):
    api = ctx.openapi.apps.stateful_users(IndependentInternalError())

    # Enough examples to build a multi-step linked failing scenario.
    cli.run(api.schema_url, "--max-examples=30", "--phases=stateful")

    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert crash_files, "Expected the stateful run to record at least one crash"

    multi_step = [json.loads(f.read_text()) for f in crash_files if len(json.loads(f.read_text())["sequence"]) > 1]
    assert multi_step, "Expected at least one multi-step crash"

    result = cli.main("replay", "--keep")

    # The server always returns 500, so the chain reproduces as a server error rather than bailing.
    assert "Stateful replay is not yet supported" not in result.output
    assert "Traceback" not in result.output
    assert result.exit_code == 1, result.output
    assert "Server error" in result.output, result.output


def test_replay_links_resolve_against_recorded_parent_not_previous_step(cli, app_runner, ctx, tmp_path, crash_factory):
    # A step's link must re-extract from its recorded parent, not the previous step, once a sibling is spliced in.
    created = set()
    counter = {"value": 0}
    app = ctx.openapi.make_flask_app(
        {
            "/items": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/items/{item_id}": {
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                },
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                },
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create():
        counter["value"] += 1
        item_id = f"id-{counter['value']}"
        created.add(item_id)
        return jsonify({"id": item_id}), 201

    @app.route("/items/<item_id>", methods=["DELETE"])
    def delete(item_id):
        return (jsonify({}), 200) if item_id in created else (jsonify({}), 404)

    @app.route("/items/<item_id>")
    def read(item_id):
        # The bug: a created-then-deleted resource stays readable; an id never created returns 404.
        return (jsonify({"id": item_id}), 200) if item_id in created else (jsonify({}), 404)

    schema_url = app_runner.openapi_url(app)
    writer = _open_writer(tmp_path, schema_url)
    extract_id = LinkParameter(location="path", name="item_id", expression="$response.body#/id")
    crash = crash_factory.chain(
        steps=[
            Step(method="POST", path="/items", status=201, body=b'{"id": "stale-id"}'),
            Step(
                method="DELETE",
                path="/items/{item_id}",
                status=200,
                body=b"{}",
                path_parameters={"item_id": "stale-id"},
                parent=0,
                link=Link(operation_id="delete", parameters=[extract_id]),
            ),
            Step(
                method="GET",
                path="/items/{item_id}",
                status=200,
                body=b'{"id": "stale-id"}',
                path_parameters={"item_id": "stale-id"},
                parent=0,
                link=Link(operation_id="read", parameters=[extract_id]),
                checks=[FailingCheck(name="use_after_free", related_step=1)],
            ),
        ]
    )
    writer.write(crash)

    result = cli.main("replay", "--keep")

    assert result.exit_code == 1, result.output
    assert "FIXED" not in result.output, result.output


def _items_app(ctx, app_runner, *, fixed=False, delete_status=200):
    # Every POST creates a new id, so ids recorded in a crash file never exist on a later replay.
    item_id = ctx.openapi.parameter("path", "item_id", {"type": "integer"})
    app = ctx.openapi.make_flask_app(
        {
            "/items": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/items/{item_id}": {
                "delete": {"parameters": [item_id]},
                "get": {"parameters": [item_id]},
            },
            "/items/latest": {"get": {}},
        }
    )
    ids = itertools.count(100)
    items = {}

    @app.route("/items", methods=["POST"])
    def create():
        new_id = next(ids)
        items[new_id] = {"id": new_id, "name": request.get_json()["name"]}
        return jsonify(items[new_id]), 201

    @app.route("/items/<int:item_id>", methods=["DELETE"])
    def delete(item_id):
        if item_id not in items:
            return jsonify({"error": "not found"}), 404
        if fixed:
            del items[item_id]
        return jsonify({"id": item_id}), delete_status

    @app.route("/items/latest")
    def latest():
        return jsonify({"id": max(items)}), 500

    @app.route("/items/<int:item_id>")
    def read(item_id):
        # The bug: DELETE never removes the item, so it stays readable.
        if item_id not in items:
            return jsonify({"error": "not found"}), 404
        return jsonify(items[item_id]), 200

    schema_url = app_runner.openapi_url(app)
    return schema_url, schema_url.rsplit("/", 1)[0]


def _items_chain(crash_factory, *, parent: int | None, request_headers: dict[str, str] | None = None) -> CrashFile:
    extract_id = LinkParameter(location="path", name="item_id", expression="$response.body#/id")
    crash = crash_factory.chain(
        steps=[
            Step(
                method="POST",
                path="/items",
                status=201,
                body=b'{"id": 7, "name": "x"}',
                case_body={"name": "x"},
                media_type="application/json",
                request_headers=request_headers or {},
            ),
            Step(
                method="DELETE",
                path="/items/{item_id}",
                status=200,
                body=b'{"id": 7}',
                path_parameters={"item_id": 7},
                parent=parent,
                link=Link(operation_id="deleteItem", parameters=[extract_id]),
                request_headers=request_headers or {},
            ),
            Step(
                method="GET",
                path="/items/{item_id}",
                status=200,
                body=b'{"id": 7, "name": "x"}',
                path_parameters={"item_id": 7},
                parent=parent,
                link=Link(operation_id="getItem", parameters=[extract_id]),
                checks=[FailingCheck(name="use_after_free", related_step=1)],
                request_headers=request_headers or {},
            ),
        ]
    )
    crash.code_sample = (
        "curl -X POST -H 'Content-Type: application/json' -d '{\"name\": \"x\"}' http://127.0.0.1/items\n"
        "curl -X DELETE http://127.0.0.1/items/7\n"
        "curl -X GET http://127.0.0.1/items/7"
    )
    return crash


@pytest.mark.parametrize(
    ("fixed", "delete_status", "expected"),
    [
        # The schema documents no 404, but the steps before it show that the base URL is right.
        (True, 200, "FIXED"),
        # Nothing was deleted, so reading the item is right.
        (False, 409, "ERROR"),
    ],
    ids=["item-deleted", "delete-refused"],
)
def test_replay_reads_an_item_after_its_deletion(
    cli, app_runner, ctx, tmp_path, crash_factory, fixed, delete_status, expected
):
    schema_url, _ = _items_app(ctx, app_runner, fixed=fixed, delete_status=delete_status)
    _open_writer(tmp_path, schema_url).write(_items_chain(crash_factory, parent=0))

    result = cli.main("replay")

    assert _outcomes(result) == [(expected, "GET /items/{item_id}")], result.output


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_replay_chain_reproduces_with_fresh_ids(cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli):
    # The reproduce commands and step diffs must use the ids this replay created, not the recorded ones.
    schema_url, _ = _items_app(ctx, app_runner)
    writer = _open_writer(tmp_path, schema_url)
    writer.write(_items_chain(crash_factory, parent=0))

    assert cli.main("replay", "--keep") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_replay_sibling_link_values_do_not_mask_body_changes(
    cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli
):
    # The last step shares only the root with the linked DELETE, so its changed id is a real difference.
    schema_url, _ = _items_app(ctx, app_runner)
    writer = _open_writer(tmp_path, schema_url)
    extract_id = LinkParameter(location="path", name="item_id", expression="$response.body#/id")
    crash = crash_factory.chain(
        steps=[
            Step(
                method="POST",
                path="/items",
                status=201,
                body=b'{"id": 7, "name": "x"}',
                case_body={"name": "x"},
                media_type="application/json",
            ),
            Step(
                method="DELETE",
                path="/items/{item_id}",
                status=200,
                body=b'{"id": 7}',
                path_parameters={"item_id": 7},
                parent=0,
                link=Link(operation_id="deleteItem", parameters=[extract_id]),
            ),
            Step(
                method="GET",
                path="/items/latest",
                status=500,
                body=b'{"id": 7}',
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    crash.sequence[2] = replace(crash.sequence[2], parent_index=0)
    writer.write(crash)

    assert cli.main("replay", "--keep") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_replay_old_crash_file_without_parent_index_or_case_headers(
    cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli
):
    # Without recorded parents or case headers, each step links to the previous one and resends the wire headers.
    schema_url, base = _items_app(ctx, app_runner)
    crash_dir = crash_cache_dir(tmp_path)
    CrashWriter(directory=crash_dir).open(schema_location=schema_url, base_url=base)
    data = _items_chain(crash_factory, parent=None, request_headers={"X-Api-Key": "secret-key"}).to_dict()
    for step in data["sequence"]:
        del step["parent_index"]
        del step["case_headers"]
    (crash_dir / "old.json").write_text(json.dumps(data))

    assert cli.main("replay", "--keep") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_replay_resends_custom_wire_headers_but_not_generated_ones(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    received = []

    def broken():
        received.append(
            (
                request.headers.get("X-Api-Key"),
                request.headers.get("User-Agent"),
                request.headers.get("X-Schemathesis-TestCaseId"),
            )
        )
        return jsonify({"error": "still broken"}), 500

    crash_file = _get_crash(
        ctx,
        app_runner,
        crash_factory,
        tmp_path,
        broken,
        path="/broken",
        body='{"error": "still broken"}',
        request_headers={
            "User-Agent": "schemathesis/0.0.0",
            "X-Schemathesis-TestCaseId": "Old123",
            "X-Api-Key": "secret-key",
        },
    )

    assert cli.main("replay", str(crash_file), "--keep") == snapshot_cli
    [(api_key, user_agent, test_case_id)] = received
    assert (api_key, user_agent == "schemathesis/0.0.0", test_case_id == "Old123") == ("secret-key", False, False)


def test_build_case_keeps_wire_headers_alongside_header_parameters(ctx, crash_factory):
    operation = ctx.openapi.load_operation("GET /users")
    crash = crash_factory.single(
        path="/users",
        status=500,
        request_headers={"X-Tenant-Id": "t1", "x-version": "1", "User-Agent": "schemathesis/0.0.0"},
    )

    case = _build_case(operation, replace(crash.sequence[0], case_headers={"X-Version": "2"}))

    assert case.headers == {"X-Tenant-Id": "t1", "X-Version": "2"}


def test_linked_values_are_shortened_capped_and_marked_once():
    links = [
        LinkedValue(location="path", name="item_id", recorded=7, fresh=100),
        LinkedValue(location="query", name="token", recorded="stale-token", fresh=UNRESOLVABLE),
        LinkedValue(location="query", name="trace", recorded="a" * 40, fresh="b" * 40),
        LinkedValue(location="header", name="X-Org", recorded="acme", fresh=UNRESOLVABLE),
        LinkedValue(location="query", name="page", recorded=1, fresh=2),
    ]

    assert _format_linked_values(links, source=1) == (
        'item_id = 100 (was 7, from step 1), token = "stale-token" (recorded, not re-extracted), '
        'trace = "bbbbbbbbbbbb ..." (was "aaaaaaaaaaaa ...", from step 1), +2 more'
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            LinkedValue(location="query", name="token", recorded="stale", fresh="fresh"),
            'token = "fresh" (was "stale", from step 2)',
        ),
        (LinkedValue(location="query", name="token", recorded="same", fresh="same"), 'token = "same" (from step 2)'),
        (LinkedValue(location="path", name="id", recorded=7, fresh=7), "id = 7 (from step 2)"),
        (
            LinkedValue(location="query", name="token", recorded="stale", fresh=UNRESOLVABLE),
            'token = "stale" (recorded, not re-extracted)',
        ),
        (
            LinkedValue(location="query", name="token", recorded=NOT_SET, fresh=UNRESOLVABLE),
            "token unset (not re-extracted)",
        ),
        (
            LinkedValue(location="body", name="body", recorded=NOT_SET, fresh={"token": "fresh"}),
            'body = {"token": "f ... (from step 2)',
        ),
    ],
    ids=["changed", "unchanged", "unchanged-number", "not-re-extracted", "not-re-extracted-unset", "body-unset"],
)
def test_linked_value_leads_with_the_sent_value(value, expected):
    assert _format_linked_values([value], source=2) == expected


@pytest.mark.parametrize(
    ("recorded", "actual", "ignored_pointers", "expected"),
    [
        ('{"id": 7, "name": "x"}', '{"id": 100, "name": "x"}', [], True),
        ('{"id": 7, "name": "x"}', '{"id": 100, "name": "y"}', [], False),
        ('{"id": 7, "qty": 7}', '{"id": 100, "qty": 100}', [], False),
        ('{"id": "7"}', '{"id": "100"}', [], False),
        ('{"items": [{"id": 1}]}', '{"items": [{"id": 2}]}', ["/items/0/id"], True),
        ('{"items": [{"id": 1}]}', '{"items": []}', ["/items/0/id"], False),
        ('{"id": 1}', '{"id": null}', ["/id"], False),
    ],
    ids=[
        "echoed-link-value",
        "real-change",
        "same-value-elsewhere",
        "different-type",
        "extraction-source",
        "extraction-source-gone",
        "extraction-source-becomes-null",
    ],
)
def test_link_derived_values_are_not_body_changes(recorded, actual, ignored_pointers, expected):
    linked = [LinkedValue(location="path", name="item_id", recorded=7, fresh=100, pointers=["/id"])]

    assert (
        bodies_equal(
            recorded, actual, content_type="application/json", ignored_pointers=ignored_pointers, linked=linked
        )
        is expected
    )


INTERRUPT_ON_RESPONSE = """
@schemathesis.hook
def after_call(context, case, response):
    raise KeyboardInterrupt
"""


def test_replay_keyboard_interrupt(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {path: {"get": {"responses": {"500": {"description": "Error"}}}} for path in ("/a", "/b")}
    )

    @app.route("/a")
    @app.route("/b")
    def endpoint():
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)
    base = schema_url.rsplit("/", 1)[0]
    for name in ("a", "b"):
        _write_crash(
            tmp_path,
            crash_factory,
            url=f"{base}/{name}",
            schema_location=schema_url,
            path_template=f"/{name}",
            status=500,
            body='{"error": "boom"}',
            case_id=f"Ab1Cd{name}",
        )

    module = ctx.write_pymodule(
        """
calls = 0

@schemathesis.hook
def after_call(context, case, response):
    global calls
    calls += 1
    if calls > 1:
        raise KeyboardInterrupt
"""
    )

    assert cli.main("replay", str(tmp_path), "--keep", hooks=module) == snapshot_cli


def test_replay_interrupt_before_first_outcome(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # Ctrl-C before the first crash finishes exits without rendering a partial report.
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, body='{"error": "boom"}')

    module = ctx.write_pymodule(INTERRUPT_ON_RESPONSE)
    assert cli.main("replay", str(crash_file), "--keep", hooks=module) == snapshot_cli
    assert crash_file.exists()


def test_replay_interrupt_exit_code(cli, app_runner, ctx, crash_factory, tmp_path):
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, body='{"error": "boom"}')
    module = ctx.write_pymodule(INTERRUPT_ON_RESPONSE)
    result = cli.main("replay", str(crash_file), hooks=module)
    assert (result.exit_code, crash_file.exists()) == (130, True), result.output


def test_summary_not_green_when_no_outcomes_ran(ctx):
    console = Console(file=io.StringIO(), force_terminal=True, color_system="standard", width=100)
    render_replay(
        crashes=[],
        outcomes=[],
        source="x",
        base_url=None,
        duration_ms=10,
        output_config=OutputConfig(),
        schema=ctx.openapi.load_schema({}),
        incompatible_count=2,
        console=console,
    )

    assert "\x1b[1;32m" not in console.file.getvalue()


def _capture_render(
    *,
    schema: BaseSchema,
    crashes: list[CrashFile],
    outcomes: list[ReplayOutcome],
    source: str = ".schemathesis/crashes/",
    base_url: str | None = None,
    duration_ms: int = 142,
    removal_count: int = 0,
) -> str:
    # One buffer captures Rich and `click.echo` output in order, so the snapshot mirrors the terminal.
    buffer = io.StringIO()
    console = make_console(file=buffer)
    with contextlib.redirect_stdout(buffer):
        render_replay(
            crashes=crashes,
            outcomes=outcomes,
            source=source,
            base_url=base_url,
            duration_ms=duration_ms,
            output_config=OutputConfig(),
            schema=schema,
            removal_count=removal_count,
            console=console,
        )
    return buffer.getvalue()


def _render_fixed_crash(ctx, crash_factory, **kwargs):
    crashes = [
        crash_factory.single(
            path="/users",
            status=500,
            body=b'{"error": "boom"}',
            checks=[FailingCheck(name="not_a_server_error")],
        )
    ]
    outcomes = [ReplayOutcome(status=ReplayStatus.FIXED, duration_ms=142)]
    return _capture_render(schema=ctx.openapi.load_schema({}), crashes=crashes, outcomes=outcomes, **kwargs)


def test_render_unit_fixed(ctx, snapshot, crash_factory):
    assert _render_fixed_crash(ctx, crash_factory) == snapshot


def test_render_error_outcome(ctx, snapshot, crash_factory):
    crashes = [
        crash_factory.single(
            path="/accounts/{id}/verify",
            status=500,
            path_parameters={"id": "1"},
            checks=[FailingCheck(name="positive_data_acceptance")],
        )
    ]
    outcomes = [
        ReplayOutcome(
            status=ReplayStatus.ERRORED,
            duration_ms=62,
            error_message="extraction failed at step 2 - $response.body#/id not found",
        )
    ]
    assert _capture_render(schema=ctx.openapi.load_schema({}), crashes=crashes, outcomes=outcomes) == snapshot


def test_render_removal_notice(ctx, snapshot, crash_factory):
    assert _render_fixed_crash(ctx, crash_factory, removal_count=5) == snapshot


def test_render_step_chain(ctx, snapshot, crash_factory, response_factory):
    # Step rows colour each status and flag a body change even when the recorded body is invalid JSON.
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/a", status=200, body=b'{"ok": 1}'),
            Step(method="GET", path="/b", status=404, body=b"{not valid json"),
            Step(method="GET", path="/d", status=200, body=b"old text", content_type="text/plain"),
            Step(
                method="GET",
                path="/c",
                status=500,
                body=b'{"error": "boom"}',
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    # Pin the ephemeral case id so the captured `Test Case ID` / `st replay` lines are deterministic.
    crash.case_id = "Cd1234"
    crashes = [crash]
    response = response_factory.core(status_code=503, content=b'{"error": "down"}', url="http://127.0.0.1/c")
    outcomes = [
        ReplayOutcome(
            status=ReplayStatus.FAILED,
            duration_ms=120,
            failures=[ServerError(operation="GET /c", status_code=503)],
            terminal_response=response,
            code_sample="curl http://127.0.0.1",
            step_outcomes=[
                StepOutcome(302, '{"ok": 1}'),
                StepOutcome(404, '{"y": 2}'),
                StepOutcome(200, "new text"),
                StepOutcome(503, '{"error": "down"}'),
            ],
        )
    ]
    assert _capture_render(schema=ctx.openapi.load_schema({}), crashes=crashes, outcomes=outcomes) == snapshot


def test_replay_unrunnable_check_is_not_deleted(cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli):
    schema_url, base = _users_app(ctx, app_runner)

    crash_dir = crash_cache_dir(tmp_path)
    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.single(
        path="/users",
        status=500,
        body=b'{"error": "boom"}',
        request_url=f"{base}/users",
        checks=[FailingCheck(name="check_defined_in_an_extension_we_did_not_load")],
    )
    writer.write(crash)
    crash_path = crash_dir / crash.filename()

    # An unrunnable check is reported as errored, not as fixed.
    assert cli.main("replay") == snapshot_cli
    assert crash_path.exists(), "A check we cannot re-run must never be auto-deleted"


def test_replay_without_schema_bails(cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli):
    # An unloadable schema with a live 200 server would falsely mark the crash fixed and delete it without a bail.
    _, base = _users_app(ctx, app_runner)

    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    writer = CrashWriter(directory=crash_dir)
    # Point the schema location at a URL that serves non-schema content; older versions recorded its credentials.
    writer.open(schema_location=f"{base}/users".replace("http://", "http://user:secret@"), base_url=base)
    crash = crash_factory.single(
        path="/users",
        status=500,
        body=b'{"error": "boom"}',
        request_url=f"{base}/users",
    )
    writer.write(crash)
    crash_path = crash_dir / crash.filename()

    assert cli.main("replay") == snapshot_cli
    assert crash_path.exists()


def test_replay_applies_per_operation_check_config(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # Per-operation expected statuses are honored on replay: a 500 the config allows is reported fixed.
    def boom():
        return jsonify({"error": "boom"}), 500

    crash_file = _get_crash(ctx, app_runner, crash_factory, tmp_path, boom, path="/boom", body='{"error": "boom"}')

    assert (
        cli.main(
            "replay",
            str(crash_file),
            config={
                "operations": [
                    {
                        "include-name": "GET /boom",
                        "checks": {"not_a_server_error": {"expected-statuses": ["2xx", "4xx", "500"]}},
                    }
                ]
            },
        )
        == snapshot_cli
    )
    assert not crash_file.exists()


def _write_empty_sequence(path):
    # Foreign file the writer never emits: an empty sequence, treated as incompatible rather than crashing.
    path.write_text(
        json.dumps(
            {
                "operation": "GET /users",
                "method": "GET",
                "path_template": "/users",
                "fingerprint": "x",
                "case_id": "y",
                "code_sample": "",
                "sequence": [],
            }
        )
    )


@pytest.mark.parametrize(
    "plant",
    # A directory matches the `*.json` scan but raises OSError on read, like a permission error or a vanished file.
    [_write_empty_sequence, Path.mkdir],
    ids=["empty-sequence", "unreadable"],
)
def test_replay_incompatible_crash_file_is_skipped_and_kept(cli, app_runner, ctx, tmp_path, snapshot_cli, plant):
    schema_url, _ = _users_app(ctx, app_runner)
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    CrashWriter(directory=crash_dir).open(schema_location=schema_url, base_url=schema_url.rsplit("/", 1)[0])
    plant(crash_dir / "broken_x.json")

    assert cli.main("replay") == snapshot_cli
    # An unreadable crash file is never auto-deleted; another version may still reproduce it.
    assert (crash_dir / "broken_x.json").exists()


def test_replay_query_link_param_falls_back_to_recorded_when_unresolvable(
    cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli
):
    # When a query link can't re-extract from a fresh response, the recorded value is reused instead of bailing.
    received = []
    status = {"code": 500}
    app = ctx.openapi.make_flask_app(
        {
            "/first": {"get": {}},
            "/second": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "token", {"type": "string"})],
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/first")
    def first():
        return jsonify({"other": "no token here"})

    @app.route("/second")
    def second():
        received.append(request.args.get("token"))
        return jsonify({"error": "boom"}), status["code"]

    schema_url = app_runner.openapi_url(app)
    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/first", status=200, body=b'{"other": "no token here"}'),
            Step(
                method="GET",
                path="/second",
                status=500,
                body=b'{"error": "boom"}',
                query={"token": "recorded"},
                link=Link(
                    operation_id="second",
                    parameters=[LinkParameter(location="query", name="token", expression="$response.body#/token")],
                ),
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    assert cli.main("replay", "--keep") == snapshot_cli
    assert received == ["recorded"]

    # A pass with the recorded value does not show that the bug is fixed.
    status["code"] = 200
    result = cli.main("replay")
    assert (
        re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE),
        len(_list_crash_files(crash_cache_dir(tmp_path))),
    ) == (["! ERROR"], 1), result.output


@pytest.mark.parametrize(
    "link",
    [
        {"parameters": {"id": "$response.body#/id", "extra": "$response.body#/extra"}},
        {"parameters": {"id": "$response.body#/id"}, "requestBody": {"extra": "$response.body#/extra"}},
    ],
    ids=["parameter", "request-body"],
)
def test_replay_fixed_when_link_value_was_missing_from_recorded_response(cli, ctx, tmp_path, link):
    # The run could not extract `extra` either, so the recorded step never had a linked value to go stale.
    status = {"code": 500}
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {"description": "OK", "links": {"UpdateItem": {"operationId": "updateItem", **link}}}
                    }
                }
            },
            "/items/{id}": {
                "put": {
                    "operationId": "updateItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "integer"}),
                        ctx.openapi.parameter("query", "extra", {"type": "string"}, required=None),
                    ],
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                    "responses": {"200": {"description": "OK"}, "500": {"description": "Error"}},
                }
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": 1}), 201

    @app.route("/items/<int:item_id>", methods=["PUT"])
    def update_item(item_id):
        return jsonify({}), status["code"]

    cli.run_openapi_app(app, "--max-examples=10", "--phases=stateful", "--mode=positive", "--seed=1")
    crash_dir = crash_cache_dir(tmp_path)
    [crash_file] = _list_crash_files(crash_dir)
    assert len(json.loads(crash_file.read_text())["sequence"]) == 2
    status["code"] = 200

    result = cli.main("replay")

    assert (
        re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE),
        len(_list_crash_files(crash_dir)),
    ) == (["+ FIXED"], 0), result.output


@pytest.mark.parametrize(
    ("link", "generated", "failing_after_run"),
    # A generated value stays as it is, while one equal to the linked value is an ID that changes with the response.
    [
        ({"parameters": {"query.value": "$response.body#/id"}}, "generated", "generated"),
        ({"parameters": {"query.value": "$response.body#/id"}}, "linked", "fresh"),
        ({"requestBody": {"value": "$response.body#/id"}}, "generated", "generated"),
        ({"parameters": {"body.value": "$response.body#/id"}}, "linked", "fresh"),
    ],
    ids=["query-other-value", "query-same-value", "request-body-other-value", "body-field-same-value"],
)
def test_replay_link_that_the_run_did_not_follow(cli, ctx, tmp_path, link, generated, failing_after_run):
    state = {"id": "linked", "failing": generated}
    value = {"type": "string", "enum": [generated]}
    is_query = "query.value" in link.get("parameters", {})
    target = (
        {"parameters": [ctx.openapi.parameter("query", "value", value, required=None)]}
        if is_query
        else {"requestBody": ctx.openapi.request_body({"type": "object", "properties": {"value": value}})}
    )
    # The run follows some links and generates the value for others.
    names = [f"target{index}" for index in range(8)]
    links = {name: {"operationId": name, **link} for name in names}
    app = ctx.openapi.make_flask_app(
        {
            "/source": {"post": {"responses": {"201": {"description": "Created", "links": links}}}},
            **{
                f"/{name}": {"post": {"operationId": name, "responses": {"200": {"description": "OK"}}, **target}}
                for name in names
            },
        }
    )

    @app.route("/source", methods=["POST"])
    def source():
        return jsonify({"id": state["id"]}), 201

    @app.route("/<name>", methods=["POST"])
    def receive(name):
        sent = request.args.get("value") if is_query else request.get_json().get("value")
        return jsonify({}), 500 if sent == state["failing"] else 200

    cli.run_openapi_app(
        app, "--max-examples=50", "--phases=stateful", "--mode=positive", "--seed=1", "--checks=not_a_server_error"
    )
    crash_dir = crash_cache_dir(tmp_path)
    for crash_file in _list_crash_files(crash_dir):
        if len(json.loads(crash_file.read_text())["sequence"]) == 1:
            crash_file.unlink()
    assert _list_crash_files(crash_dir)
    state.update(id="fresh", failing=failing_after_run)

    result = cli.main("replay")

    assert set(re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE)) == {"x FAILED"}, result.output


@pytest.mark.parametrize(
    "command",
    [("run", "--phases=stateful", "--max-examples=10"), ("fuzz", "--max-time=60", "--mode=positive")],
    ids=["run", "fuzz"],
)
@pytest.mark.parametrize("consumer", ["path", "body"])
@pytest.mark.parametrize(
    ("item_ids", "fresh_ids"),
    [([1, 2], [1, 2]), ([1, 2], [3, 4]), (["a b", "a%41b"], ["new", "a b", "a%41b"])],
    ids=["recorded-match", "first-match", "percent-encoded-match"],
)
def test_replay_inferred_list_link_uses_live_wildcard_match(cli, ctx, tmp_path, item_ids, fresh_ids, consumer, command):
    api = ctx.openapi.serve(stateful.replay_inferred_list_link(item_ids=item_ids, failing=True, consumer=consumer))
    cli.main(command[0], api.schema_url, *command[1:], "--seed=1")
    crash_dir = crash_cache_dir(tmp_path)
    [crash_file] = _list_crash_files(crash_dir)
    crash = json.loads(crash_file.read_text())
    assert json.loads(crash["sequence"][0]["response"]["body"]) == {"data": [{"id": item_id} for item_id in item_ids]}
    target = crash["sequence"][1]
    id_type = type(item_ids[0])
    recorded_id = (
        id_type(unquote(target["url"].rsplit("/", 1)[1]))
        if consumer == "path"
        else target["case_body"]["value"]["lines"][0]["itemId"]
    )
    fresh = ctx.openapi.serve(stateful.replay_inferred_list_link(item_ids=fresh_ids, failing=False, consumer=consumer))

    result = cli.main("replay", f"--url={fresh.base_url}")

    sent = [
        id_type(request.path.rsplit("/", 1)[1]) if consumer == "path" else request.json()["lines"][0]["itemId"]
        for request in fresh.requests
        if request.path != "/items"
    ]
    expected_id = recorded_id if recorded_id in fresh_ids else fresh_ids[0]
    assert (
        re.findall(r"^  ([+x!] [A-Z]+)", result.stdout, re.MULTILINE),
        sent,
        len(_list_crash_files(crash_dir)),
    ) == (["+ FIXED"], [expected_id] * 3, 0), result.output


def test_replay_reruns_recorded_check_disabled_in_config(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # A recorded check is re-run on replay even when the current config disables it.
    def boom():
        return jsonify({"error": "boom"}), 500

    crash_file = _get_crash(ctx, app_runner, crash_factory, tmp_path, boom, path="/boom", body='{"error": "boom"}')

    assert (
        cli.main("replay", str(crash_file), "--keep", config={"checks": {"not_a_server_error": {"enabled": False}}})
        == snapshot_cli
    )


def test_replay_check_raising_unexpected_error_is_errored_not_crash(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    @schemathesis.check
    def boom_check(ctx, response, case):
        raise ValueError("boom in check")

    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, body='{"error": "boom"}', check="boom_check")

    assert cli.main("replay", str(crash_file), "--keep") == snapshot_cli


def test_replay_intermediate_step_operation_removed_is_errored(
    cli, app_runner, ctx, tmp_path, snapshot_cli, crash_factory
):
    schema_url, _ = _users_app(ctx, app_runner)
    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/gone", status=200, body=b"{}"),
            Step(
                method="GET",
                path="/users",
                status=500,
                body=b'{"error": "boom"}',
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    assert cli.main("replay", "--keep") == snapshot_cli


def test_replay_connection_failure_is_errored(cli, app_runner, ctx, crash_factory, tmp_path):
    # The connection error wording is OS-specific (and line-wrapped), so assert behavior, not the exact output.
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, body='{"error": "boom"}')

    result = cli.main("replay", str(crash_file), "--url", "http://127.0.0.1:1")

    assert "Traceback" not in result.output, result.output
    assert result.exit_code == 2, result.output
    assert crash_file.exists()


def test_replay_non_utf8_response_body_does_not_abort(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # A replayed response with non-UTF-8 bytes must decode lossily, not abort the command.
    def boom():
        return Response(b"\xff\xfe\xfd", status=500, content_type="application/octet-stream")

    crash_file = _get_crash(ctx, app_runner, crash_factory, tmp_path, boom, path="/boom", body='{"error": "boom"}')

    assert cli.main("replay", str(crash_file), "--keep") == snapshot_cli


def _write_crash_with_broken_link(ctx, app_runner, tmp_path, *, link_parameter, parent_index=None):
    app = ctx.openapi.make_flask_app(
        {
            "/source": {"get": {}},
            "/target": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "id", {"type": "string"})],
                    "responses": {"500": {"description": "Error"}},
                }
            },
        }
    )
    sent_ids = []

    @app.route("/source")
    def source():
        return jsonify({"id": "x"})

    @app.route("/target")
    def target():
        sent_ids.append(request.args.get("id"))
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)
    base = schema_url.rsplit("/", 1)[0]
    writer = _open_writer(tmp_path, schema_url)
    step1 = CrashStep(
        method="GET",
        url=f"{base}/source",
        url_template="/source",
        request_headers={},
        response_status=200,
        response_headers={"content-type": "application/json"},
        response_body='{"id": "x"}',
        link=None,
        checks=[],
        meta=None,
        path="/source",
    )
    step2 = CrashStep(
        method="GET",
        url=f"{base}/target?id=stale",
        url_template="/target",
        request_headers={},
        response_status=500,
        response_headers={"content-type": "application/json"},
        response_body='{"error": "boom"}',
        link=CrashLink(operation_id="target", parameters={link_parameter: "$response.body#/id"}),
        checks=[CrashCheck(name="not_a_server_error", status="failure", message="boom")],
        meta=None,
        path="/target",
        query={"id": "stale"},
        parent_index=parent_index,
    )
    writer.write(
        CrashFile(
            operation="GET /target",
            method="GET",
            path_template="/target",
            fingerprint="badloc",
            case_id="Bl4Lk8",
            code_sample="",
            sequence=[step1, step2],
        )
    )
    return sent_ids


def test_replay_invalid_link_location_is_errored(cli, app_runner, ctx, tmp_path, snapshot_cli):
    # Foreign file the writer never emits: a link parameter with an unrecognized location.
    _write_crash_with_broken_link(ctx, app_runner, tmp_path, link_parameter="bogus.id")

    assert cli.main("replay", "--keep") == snapshot_cli


def test_replay_multi_step_terminal_without_link(cli, app_runner, ctx, tmp_path, snapshot_cli, crash_factory):
    app = ctx.openapi.make_flask_app(
        {
            "/first": {"get": {}},
            "/second": {"get": {"responses": {"500": {"description": "Error"}}}},
        }
    )

    @app.route("/first")
    def first():
        return jsonify({"ok": True})

    @app.route("/second")
    def second():
        return jsonify({"error": "boom"}), 500

    schema_url = app_runner.openapi_url(app)
    writer = _open_writer(tmp_path, schema_url)
    crash = crash_factory.chain(
        steps=[
            Step(method="GET", path="/first", status=200, body=b'{"ok": true}'),
            Step(
                method="GET",
                path="/second",
                status=500,
                body=b'{"error": "boom"}',
                checks=[FailingCheck(name="not_a_server_error")],
            ),
        ]
    )
    writer.write(crash)

    assert cli.main("replay", "--keep") == snapshot_cli


def test_replay_honors_configured_cache_directory(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    schema_url, base = _users_app(ctx, app_runner)
    cache_dir = tmp_path / "custom_cache"
    crash_dir = cache_dir / "crashes"
    crash_dir.mkdir(parents=True)
    crash_file = _write_crash(
        crash_dir,
        crash_factory,
        url=f"{base}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "was broken"}',
    )

    assert cli.main("replay", config={"cache": {"directory": str(cache_dir)}}) == snapshot_cli
    assert not crash_file.exists()


def _empty_directory(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    return [str(empty)]


@pytest.mark.parametrize(
    ("make_args", "config"),
    [
        (lambda tmp_path: [], lambda tmp_path: {"cache": {"directory": str(tmp_path / "fresh")}}),
        (lambda tmp_path: [], lambda tmp_path: None),
        (_empty_directory, lambda tmp_path: None),
    ],
    ids=["configured-cache", "default-cache", "empty-directory"],
)
def test_replay_without_crashes_reports_none_found(cli, tmp_path, snapshot_cli, make_args, config):
    assert cli.main("replay", *make_args(tmp_path), config=config(tmp_path)) == snapshot_cli


def test_replay_nonexistent_path_errors(cli, tmp_path, snapshot_cli):
    assert cli.main("replay", str(tmp_path / "missing.json")) == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
@pytest.mark.parametrize(
    ("args", "locked", "mode"),
    [
        (["cache/crashes/api/crash.json"], "cache/crashes", 0o000),
        (["cache/crashes"], "cache/crashes", 0o444),
        (["cache/crashes"], "cache/crashes/api", 0o000),
        (["Ab1Cd2"], "cache", 0o000),
        ([], "cache", 0o000),
    ],
    ids=["file", "directory-entries", "subdirectory", "case-id", "configured-cache"],
)
def test_replay_path_without_access(cli, tmp_path, snapshot_cli, args, locked, mode):
    directory = tmp_path / "cache" / "crashes" / "api"
    directory.mkdir(parents=True)
    (directory / "crash.json").write_text("{}")
    (tmp_path / locked).chmod(mode)
    try:
        assert cli.main("replay", *args, config={"cache": {"directory": "cache"}}) == snapshot_cli
    finally:
        (tmp_path / locked).chmod(0o755)


def test_replay_without_manifest_needs_schema_location(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    schema_url, base = _users_app(ctx, app_runner)
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    crash_file = _write_crash(
        crash_dir,
        crash_factory,
        url=f"{base}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "boom"}',
    )
    (crash_dir / MANIFEST_FILENAME).unlink()

    assert cli.main("replay") == snapshot_cli
    assert crash_file.exists()
    assert cli.main("replay", f"--schema-location={schema_url}") == snapshot_cli


def test_replay_case_id_scan_skips_unreadable_files(cli, tmp_path, snapshot_cli):
    # Foreign file the writer never emits: garbage JSON the case-ID scan must skip without aborting.
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    (crash_dir / "garbage.json").write_text("{not valid json")

    assert cli.main("replay", "Zz9Qx2") == snapshot_cli


def test_replay_case_id_scan_skips_non_object_json(cli, tmp_path, snapshot_cli):
    # Foreign file the writer never emits: valid JSON that isn't an object must be skipped, not abort the scan.
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    (crash_dir / "list.json").write_text("[]")

    assert cli.main("replay", "Nb7Yt3") == snapshot_cli


def test_replay_no_recorded_checks_is_errored(cli, app_runner, ctx, tmp_path, snapshot_cli):
    # Foreign file the writer never emits: a crash with no recorded checks, reported as an error.
    schema_url, base = _users_app(ctx, app_runner)
    writer = _open_writer(tmp_path, schema_url)
    step = CrashStep(
        method="GET",
        url=f"{base}/users",
        url_template="/users",
        request_headers={},
        response_status=500,
        response_headers={"content-type": "application/json"},
        response_body='{"error": "boom"}',
        link=None,
        checks=[],
        meta=None,
        path="/users",
    )
    writer.write(
        CrashFile(
            operation="GET /users",
            method="GET",
            path_template="/users",
            fingerprint="nochecks",
            case_id="Nk1234",
            code_sample=f"curl {base}/users",
            sequence=[step],
        )
    )

    assert cli.main("replay", "--keep") == snapshot_cli


def _write_partially_fixed_crash(app_runner, ctx, crash_factory, tmp_path, **step_fields) -> Path:
    app = ctx.openapi.make_flask_app(
        {
            "/data": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "object",
                                "required": ["value"],
                                "properties": {"value": {"type": "string"}},
                            }
                        )
                    }
                }
            }
        }
    )

    @app.route("/data")
    def data():
        # 200 fixes the server error, but the body omits a required field so schema conformance still fails.
        return jsonify({"wrong": "shape"}), 200

    schema_url = app_runner.openapi_url(app)
    base = schema_url.rsplit("/", 1)[0]
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    for check in ("not_a_server_error", "response_schema_conformance"):
        _write_crash(
            crash_dir,
            crash_factory,
            url=f"{base}/data",
            schema_location=schema_url,
            path_template="/data",
            status=500,
            body='{"error": "boom"}',
            check=check,
            case_id="Pf1Cd2",
            **step_fields,
        )
    return crash_dir


def test_replay_partial_fix_shows_per_check_breakdown(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # When some checks pass, the case stays failed; the breakdown marks the fixed checks, and only those are removed.
    crash_dir = _write_partially_fixed_crash(app_runner, ctx, crash_factory, tmp_path)

    assert cli.main("replay") == snapshot_cli
    assert len(_list_crash_files(crash_dir)) == 1


def test_replay_partial_fix_without_masked_credentials_keeps_every_file(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    crash_dir = _write_partially_fixed_crash(
        app_runner, ctx, crash_factory, tmp_path, request_headers={"Authorization": "[Filtered]"}
    )

    assert cli.main("replay") == snapshot_cli
    assert len(_list_crash_files(crash_dir)) == 2


def test_sanitized_crash_is_never_removed(cli, app_runner, ctx, crash_factory, tmp_path):
    # The stored request has `[Filtered]` in place of the credential, so a `fixed` replay proves nothing; keep the file.
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, request_headers={"Authorization": "[Filtered]"})

    cli.main("replay", str(tmp_path))

    assert crash_file.exists()


VALID_TOKEN = "real-token"


def _replayed_authorization(api) -> list[str | None]:
    return [request.headers.get("Authorization") for request in api.requests if request.path == "/protected"]


@pytest.mark.parametrize(
    "config",
    [
        {"headers": {"Authorization": f"Bearer {VALID_TOKEN}"}},
        {"auth": {"openapi": {"BearerAuth": {"bearer": VALID_TOKEN}}}},
    ],
    ids=["headers", "openapi-bearer"],
)
def test_replay_restores_masked_credentials_from_config(cli, ctx, tmp_path, config):
    # The server fails only for an authenticated request, so replaying the masked value would hide the failure.
    api = ctx.openapi.apps.under_declared_security(DeclareSecurity(), RespondWithStatus(500))
    cli.run(
        api.schema_url,
        "--phases=examples,fuzzing",
        "--max-examples=1",
        "-c",
        "not_a_server_error",
        config=config,
    )
    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert "[Filtered]" in crash_files[0].read_text()
    api.requests.clear()

    result = cli.main("replay", config=config)

    assert result.exit_code == 1, result.output
    assert _replayed_authorization(api) == [f"Bearer {VALID_TOKEN}"]
    assert _list_crash_files(crash_cache_dir(tmp_path)) == crash_files


@pytest.mark.parametrize(
    ("phase", "sanitize"),
    [("fuzzing", True), ("coverage", True), ("fuzzing", False)],
    ids=["fuzzing", "coverage", "raw"],
)
def test_replay_sends_configured_header_over_invalid_one(cli, ctx, tmp_path, phase, sanitize):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [
                        {"name": "X-Token", "in": "header", "schema": {"type": "string", "pattern": "^good$"}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.headers.get("X-Token"))
        return "", 500

    cli.run_openapi_app(
        app,
        f"--phases={phase}",
        "--mode=negative",
        "--max-examples=5",
        "-c",
        "not_a_server_error",
        f"--output-sanitize={sanitize}",
    )
    assert _list_crash_files(crash_cache_dir(tmp_path))
    assert any(value is not None for value in sent)
    sent.clear()

    result = cli.main("replay", "-H", "X-Token: good")

    assert result.exit_code == 1, result.output
    assert set(sent) == {"good"}


LOGIN_AUTH_MODULE = """
import requests
import schemathesis


@schemathesis.auth(refresh_interval=None)
class LoginAuth:
    def get(self, case, context):
        return requests.post(f"{case.operation.base_url}/login").json()["access_token"]

    def set(self, case, data, context):
        case.headers = {**(case.headers or {}), "Authorization": f"Bearer {data}"}
"""


def test_replay_applies_auth_provider_from_hooks(cli, ctx, tmp_path):
    # Each login revokes the previous token, so only a provider that runs during replay can authenticate.
    api = ctx.openapi.apps.under_declared_security(DeclareSecurity(), RespondWithStatus(500), RotateTokenOnLogin())
    module = ctx.write_pymodule(LOGIN_AUTH_MODULE)
    cli.run(api.schema_url, "--phases=examples,fuzzing", "--max-examples=1", "-c", "not_a_server_error", hooks=module)
    assert _list_crash_files(crash_cache_dir(tmp_path))
    api.requests.clear()

    result = cli.main("replay", hooks=module)

    assert result.exit_code == 1, result.output
    assert [(request.method, request.path) for request in api.requests] == [("POST", "/login"), ("GET", "/protected")]


@pytest.mark.parametrize(
    ("parameter", "sent"),
    [
        ({"in": "query", "style": "form", "explode": False}, "color=red,dark%20blue"),
        ({"in": "query", "style": "spaceDelimited", "explode": False}, "color=red%20dark%20blue"),
        ({"in": "query", "style": "pipeDelimited", "explode": False}, "color=red%7Cdark%20blue"),
        ({"in": "query", "allowReserved": True, "schema": {"type": "string", "enum": ["red/blue"]}}, "color=red/blue"),
        ({"in": "cookie", "style": "cookie", "explode": True}, "color=red; color=dark%20blue"),
    ],
    ids=["form", "space-delimited", "pipe-delimited", "allow-reserved", "cookie"],
)
def test_replay_sends_parameter_as_encoded_in_run(cli, ctx, parameter, sent):
    schema = {"type": "array", "items": {"type": "string"}, "enum": [["red", "dark blue"]]}
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [{"name": "color", "required": True, "schema": schema, **parameter}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        version="3.2.0",
    )

    @app.route("/items")
    def items():
        received = (request.query_string.decode(), request.headers.get("Cookie"))
        return ("", 500) if sent in received else jsonify([])

    api = ctx.openapi.serve(app)
    result = cli.run(
        api.schema_url, "--phases=fuzzing", "--mode=positive", "--max-examples=1", "-c", "not_a_server_error"
    )
    assert result.exit_code == 1, result.output

    result = cli.main("replay")

    assert result.exit_code == 1, result.output
    assert "1 failed" in result.output


@pytest.mark.parametrize(
    ("query", "sent"),
    [
        ("id=1&id=2&name=a%20b&flag=", {"id": ["1", "2"], "name": ["a b"], "flag": [""]}),
        ([("id", "1"), ("name", "a b"), ("id", "2")], {"id": ["1", "2"], "name": ["a b"]}),
        ([("id", ["1", "2"]), ("id", 3)], {"id": ["1", "2", "3"]}),
        ("id=1&api_key=secret", {"id": ["1"], "api_key": ["[Filtered]"]}),
    ],
    ids=["string", "pairs", "pairs-with-list", "masked"],
)
def test_replay_sends_query_set_by_hook(cli, ctx, tmp_path, query, sent):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def before_call(context, case, kwargs):
    case.query = {query!r}
"""
    )
    cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", "-c", "not_a_server_error", hooks=module)
    schemathesis.hooks.unregister_all()
    api.requests.clear()

    cli.main("replay")

    assert [parse_qs(request.raw_query, keep_blank_values=True) for request in api.requests] == [sent]


def _received_payload(captured) -> tuple[str, str, bytes]:
    # Every request gets its own multipart boundary.
    content_type = captured.headers.get("Content-Type", "")
    boundary = parse_options_header(content_type)[1].get("boundary", "")
    return (
        captured.raw_query,
        content_type.replace(boundary, ""),
        captured.body.replace(boundary.encode(), b""),
    )


def _request_body(media_type, schema, **media_type_fields):
    return {"requestBody": {"required": True, "content": {media_type: {"schema": schema, **media_type_fields}}}}


def _object_schema(**properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _operation_with_querystring(media_type, schema):
    return {
        "parameters": [
            {"name": "q", "in": "querystring", "required": True, "content": {media_type: {"schema": schema}}}
        ]
    }


FILE_SCHEMA = {"type": "string", "format": "binary", "minLength": 1}


@pytest.mark.parametrize(
    ("version", "definition", "is_broken"),
    [
        (
            "3.0.3",
            _request_body("multipart/form-data", _object_schema(name={"type": "string", "enum": ["report"]})),
            lambda: request.form.get("name") == "report",
        ),
        (
            "3.0.3",
            _request_body(
                "multipart/form-data",
                _object_schema(file=FILE_SCHEMA, pages={"type": "array", "items": FILE_SCHEMA, "minItems": 2}),
            ),
            lambda: (
                len(request.files.getlist("file")) == 1
                and len(request.files.getlist("pages")) >= 2
                and all(file.read() for _, file in request.files.items(multi=True))
            ),
        ),
        (
            "3.0.3",
            _request_body(
                "multipart/form-data",
                _object_schema(file=FILE_SCHEMA),
                encoding={"file": {"contentType": "image/png, image/gif, image/bmp, image/jpeg, image/webp"}},
            ),
            lambda: request.files["file"].mimetype != "image/png",
        ),
        ("3.0.3", _request_body("application/octet-stream", FILE_SCHEMA), lambda: request.get_data() != b""),
        (
            "3.2.0",
            _operation_with_querystring("application/json", _object_schema(page={"type": "integer"})),
            lambda: unquote(request.query_string.decode()).startswith('{"page":'),
        ),
        (
            "3.2.0",
            _operation_with_querystring(
                "application/x-www-form-urlencoded", {"type": "string", "enum": ["page=2&size=1"]}
            ),
            lambda: request.args.get("page") == "2",
        ),
    ],
    ids=[
        "multipart-text",
        "multipart-files",
        "multipart-part-content-type",
        "binary",
        "querystring-json",
        "querystring-form",
    ],
)
def test_replay_sends_recorded_payload(cli, ctx, tmp_path, version, definition, is_broken):
    app = ctx.openapi.make_flask_app(
        {"/reports": {"post": {**definition, "responses": {"200": {"description": "OK"}}}}}, version=version
    )

    @app.route("/reports", methods=["POST"])
    def reports():
        return ("", 500) if is_broken() else jsonify({})

    api = ctx.openapi.serve(app)
    cli.run(api.schema_url, "--phases=fuzzing", "--mode=positive", "--max-examples=10", "-c", "not_a_server_error")
    [crash_file] = _list_crash_files(crash_cache_dir(tmp_path))
    case_id = json.loads(crash_file.read_text())["case_id"]
    [recorded] = [
        captured for captured in api.requests if captured.headers.get(SCHEMATHESIS_TEST_CASE_HEADER.title()) == case_id
    ]
    api.requests.clear()

    result = cli.main("replay")

    assert result.exit_code == 1, result.output
    assert "1 failed" in result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == [crash_file]
    assert [_received_payload(captured) for captured in api.requests] == [_received_payload(recorded)]


def test_replay_keeps_custom_content_type_of_multipart_request(cli, ctx):
    app = ctx.openapi.make_flask_app(
        {"/reports": {"post": _request_body("multipart/form-data", _object_schema(name={"type": "string"}))}}
    )

    @app.route("/reports", methods=["POST"])
    def reports():
        return "", 500

    api = ctx.openapi.serve(app)
    header = "Content-Type: text/plain"
    cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", "-c", "not_a_server_error", "-H", header)
    api.requests.clear()

    cli.main("replay")

    assert [captured.headers["Content-Type"] for captured in api.requests] == ["text/plain"]


@pytest.mark.parametrize("container", ["path_parameters", "query", "headers", "cookies"])
def test_replay_case_with_container_set_to_none_by_hook(cli, ctx, container):
    api = ctx.openapi.apps.failure()
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def before_call(context, case, kwargs):
    case.{container} = None
"""
    )
    cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", "-c", "not_a_server_error", hooks=module)
    schemathesis.hooks.unregister_all()
    api.requests.clear()

    cli.main("replay")

    assert [(request.method, request.path) for request in api.requests] == [("GET", "/api/failure")]


@pytest.mark.parametrize(
    ("modifiers", "args", "config", "expected"),
    [
        ((), ("-H", f"Authorization: Bearer {VALID_TOKEN}"), None, f"Bearer {VALID_TOKEN}"),
        (
            (),
            ("--header", f"Authorization: Bearer {VALID_TOKEN}"),
            {"headers": {"Authorization": "Bearer stale"}},
            f"Bearer {VALID_TOKEN}",
        ),
        ((ExpectBasicAuth("user", "pass"),), ("--auth", "user:pass"), None, "Basic dXNlcjpwYXNz"),
    ],
    ids=["header", "header-over-config", "basic-auth"],
)
def test_replay_credentials_from_cli(cli, ctx, tmp_path, modifiers, args, config, expected):
    api = ctx.openapi.apps.under_declared_security(RespondWithStatus(500), *modifiers)
    cli.run(api.schema_url, "--phases=examples,fuzzing", "--max-examples=1", "-c", "not_a_server_error", *args)
    assert _list_crash_files(crash_cache_dir(tmp_path))
    api.requests.clear()

    result = cli.main("replay", *args, config=config)

    assert result.exit_code == 1, result.output
    assert _replayed_authorization(api) == [expected]


@pytest.mark.parametrize(
    "args",
    [("-H", "Invalid"), ("--auth", "no-colon"), ("--auth", "user:pass", "-H", "Authorization: Bearer x")],
    ids=["invalid-header", "invalid-auth", "auth-overlap"],
)
def test_replay_invalid_credentials_options(cli, tmp_path, args, snapshot_cli):
    assert cli.main("replay", *args) == snapshot_cli


def test_replay_names_every_masked_value_not_provided(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    crash_file = _users_crash(
        ctx,
        app_runner,
        crash_factory,
        tmp_path,
        request_headers={
            "Authorization": "[Filtered]",
            "Cookie": "sid=[Filtered]; theme=dark; filter=%7B%22token%22%3A%22%5BFiltered%5D%22%7D",
        },
        query={"api_key": "[Filtered]"},
        cookies={"session": "[Filtered]"},
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


@pytest.mark.parametrize(
    ("masked", "header"),
    [
        ({"request_headers": {"Authorization": "[Filtered]"}}, f"Authorization: Bearer {VALID_TOKEN}"),
        (
            {
                "request_headers": {"Cookie": "session=[Filtered]; lang=en"},
                "cookies": {"session": "[Filtered]", "lang": "en"},
            },
            f"Cookie: session={VALID_TOKEN}",
        ),
    ],
    ids=["header", "cookie"],
)
def test_replay_removes_fixed_crash_once_masked_credentials_are_provided(
    cli, app_runner, ctx, crash_factory, tmp_path, masked, header
):
    crash_file = _users_crash(ctx, app_runner, crash_factory, tmp_path, **masked)

    result = cli.main("replay", str(crash_file), "-H", header)

    assert result.exit_code == 0, result.output
    assert not crash_file.exists()


def test_replay_masked_body_is_errored(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli):
    # The masked body value is sent as-is, so a passing replay proves nothing about the recorded request.
    app = ctx.openapi.make_flask_app({"/users": {"post": {"responses": {"201": {"description": "Created"}}}}})

    @app.route("/users", methods=["POST"])
    def create():
        return jsonify({}), 201

    schema_url = app_runner.openapi_url(app)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        method="POST",
        url=f"{schema_url.rsplit('/', 1)[0]}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "was broken"}',
        case_body={"name": "x", "password": "[Filtered]"},
        media_type="application/json",
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


@pytest.mark.parametrize(
    ("url_path", "step_fields", "replacement"),
    [
        ("/users/[Filtered]", {"path_parameters": {"id": "[Filtered]"}}, "[Filtered]"),
        (
            "/users/1",
            {"path_parameters": {"id": "1"}, "request_headers": {"X-Trace": "abc [Filtered] def"}},
            "[Filtered]",
        ),
        (
            "/users/1?api_key=%5BFiltered%5D&page=1",
            {"path_parameters": {"id": "1"}, "query": {RAW_QUERY_STRING_KEY: "api_key=%5BFiltered%5D&page=1"}},
            "[Filtered]",
        ),
        (
            "/users/1?%7B%22api_key%22%3A%22hidden%20value%22%7D",
            {
                "path_parameters": {"id": "1"},
                "query": {RAW_QUERY_STRING_KEY: "%7B%22api_key%22%3A%22hidden%20value%22%7D"},
            },
            "hidden value",
        ),
        (
            "/users/1",
            {"path_parameters": {"id": "1"}, "cookies": {"filter": "%7B%22token%22%3A%22%5BFiltered%5D%22%7D"}},
            "[Filtered]",
        ),
    ],
    ids=[
        "masked-path-parameter",
        "partially-masked-header",
        "masked-query-string",
        "masked-json-query-string",
        "masked-json-cookie",
    ],
)
def test_replay_unrestorable_masked_value_is_errored(
    cli, app_runner, ctx, crash_factory, tmp_path, url_path, step_fields, replacement, snapshot_cli
):
    app = ctx.openapi.make_flask_app(
        {
            "/users/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            }
        }
    )

    @app.route("/users/<id>")
    def user(id):
        return jsonify({}), 200

    schema_url = app_runner.openapi_url(app)
    fields = dict(step_fields)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}{url_path}",
        schema_location=schema_url,
        path_template="/users/{id}",
        status=500,
        body='{"error": "was broken"}',
        request_headers=fields.pop("request_headers", None),
        **fields,
    )

    config = {"output": {"sanitization": {"replacement": replacement}}}
    assert cli.main("replay", str(crash_file), config=config) == snapshot_cli
    assert crash_file.exists()


def test_replay_ignores_link_with_out_of_range_parent_index(cli, app_runner, ctx, tmp_path):
    sent_ids = _write_crash_with_broken_link(ctx, app_runner, tmp_path, link_parameter="query.id", parent_index=7)

    result = cli.main("replay", "--keep")

    assert result.exit_code == 1, result.output
    assert sent_ids == ["stale"]


def test_replay_keeps_recorded_alternative_credentials(cli, app_runner, ctx, crash_factory, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"ApiKey": []}, {"Bearer": []}],
                }
            }
        },
        components={
            "securitySchemes": {
                "ApiKey": {"type": "apiKey", "name": "X-Api-Key", "in": "header"},
                "Bearer": {"type": "http", "scheme": "bearer"},
            }
        },
    )
    api_keys = []

    @app.route("/items")
    def items():
        api_keys.append(request.headers.get("X-Api-Key"))
        return jsonify({"error": "boom"}), 500

    module = ctx.write_pymodule(
        f"""
import schemathesis


@schemathesis.auth()
class TokenAuth:
    def get(self, case, context):
        return "{VALID_TOKEN}"

    def set(self, case, data, context):
        case.headers = {{**(case.headers or {{}}), "Authorization": f"Bearer {{data}}"}}
"""
    )
    schema_url = app_runner.openapi_url(app)
    _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}/items",
        schema_location=schema_url,
        path_template="/items",
        status=500,
        body='{"error": "boom"}',
        request_headers={"X-Api-Key": "recorded-key"},
    )

    cli.main("replay", str(tmp_path), hooks=module)

    assert api_keys == ["recorded-key"]


def test_replay_config_auth_disables_auth_providers_from_hooks(cli, app_runner, ctx, crash_factory, tmp_path):
    # As in a run, configured auth replaces hook providers, even for operations it does not cover.
    api = ctx.openapi.apps.under_declared_security(RespondWithStatus(500))
    module = ctx.write_pymodule(
        f"""
import schemathesis


@schemathesis.auth()
class TokenAuth:
    def get(self, case, context):
        return "{VALID_TOKEN}"

    def set(self, case, data, context):
        case.headers = {{**(case.headers or {{}}), "Authorization": f"Bearer {{data}}"}}
"""
    )
    _write_crash(
        tmp_path,
        crash_factory,
        url=f"{api.base_url}/protected",
        schema_location=api.schema_url,
        path_template="/protected",
        status=500,
        body='{"error": "boom"}',
        request_headers={"Authorization": "[Filtered]"},
    )

    cli.main("replay", str(tmp_path), hooks=module, config={"auth": {"openapi": {"BearerAuth": {"bearer": "unused"}}}})

    assert set(_replayed_authorization(api)) == {"[Filtered]"}


def test_replay_masked_credentials(cli, ctx, tmp_path, snapshot_cli):
    # The API returns 500 only for the valid token; a missing or wrong one gets 401, which must not read as a fix.
    api = ctx.openapi.apps.under_declared_security(RespondWithStatus(500))
    cli.run(
        api.schema_url,
        "--phases=examples,fuzzing",
        "--max-examples=1",
        "-c",
        "not_a_server_error",
        "-H",
        f"Authorization: Bearer {VALID_TOKEN}",
    )
    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert crash_files

    assert cli.main("replay") == snapshot_cli
    assert cli.main("replay", "-H", "Authorization: Bearer nope") == snapshot_cli
    assert _list_crash_files(crash_cache_dir(tmp_path)) == crash_files

    wfc_file = tmp_path / "auth.json"
    wfc_file.write_text(
        json.dumps(
            {
                "auth": [
                    {"name": "stale", "fixedHeaders": [{"name": "Authorization", "value": "Bearer stale"}]},
                    {"name": "valid", "fixedHeaders": [{"name": "Authorization", "value": f"Bearer {VALID_TOKEN}"}]},
                ]
            }
        )
    )
    api.requests.clear()

    result = cli.main("replay", f"--auth-wfc={wfc_file}", "--auth-wfc-user=valid")

    assert result.exit_code == 1, result.output
    assert _replayed_authorization(api) == [f"Bearer {VALID_TOKEN}"]


def _graphql_error(code):
    return {"data": None, "errors": [{"message": "Error", "path": ["value"], "extensions": {"code": code}}]}


def test_replay_graphql_rejected_credentials(cli, ctx, tmp_path, snapshot_cli):
    app = Flask(__name__)

    @app.post("/graphql")
    def graphql():
        is_authenticated = request.headers.get("Authorization") == f"Bearer {VALID_TOKEN}"
        return jsonify(_graphql_error("INTERNAL_SERVER_ERROR" if is_authenticated else "UNAUTHENTICATED"))

    api = ctx.graphql.serve(GraphQLApp(server=app, kind="flask", endpoint="/graphql"))
    cli.run(
        str(ctx.graphql.write_sdl("type Query { value: Int }")),
        f"--url={api.schema_url}",
        "--phases=fuzzing",
        "--max-examples=1",
        "--checks=not_a_server_error",
        "-H",
        f"Authorization: Bearer {VALID_TOKEN}",
    )
    crash_files = _list_crash_files(crash_cache_dir(tmp_path))
    assert crash_files

    assert cli.main("replay", "-H", "Authorization: Bearer nope") == snapshot_cli
    assert _list_crash_files(crash_cache_dir(tmp_path)) == crash_files


def test_replay_failure_recorded_for_an_undocumented_not_found_is_fixed(cli, app_runner, ctx):
    app = ctx.openapi.make_flask_app({"/users": {"get": {"responses": {"200": {"description": "OK"}}}}})
    headers = {}
    app.add_url_rule("/users", "users", lambda: ("{}", 404, headers))
    module = ctx.write_pymodule(
        """
@schemathesis.check
def has_request_id(ctx, response, case):
    assert "x-request-id" in response.headers
"""
    )
    cli.run(
        app_runner.openapi_url(app),
        "--phases=fuzzing",
        "--max-examples=1",
        "--checks=has_request_id",
        hooks=module,
    )
    headers["X-Request-Id"] = "1"

    result = cli.main("replay", hooks=module)

    assert _outcomes(result) == [("FIXED", "GET /users")], result.output


@pytest.mark.parametrize(
    ("response", "expected"),
    [(("{}", 429), "ERROR"), (('{"items": []}', 200), "FIXED")],
    ids=["no-verdict", "fixed"],
)
def test_replay_check_without_a_verdict(cli, app_runner, ctx, tmp_path, response, expected):
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})
    responses = [("{}", 200)]
    app.add_url_rule("/users", "users", lambda: responses[-1])
    module = ctx.write_pymodule(
        """
@schemathesis.check
def has_items(ctx, response, case):
    if response.status_code != 200:
        return True
    assert "items" in response.json()
"""
    )
    options = ("--phases=fuzzing", "--max-examples=1", "--checks=has_items")
    cli.run(app_runner.openapi_url(app), *options, hooks=module)
    responses.append(response)

    result = cli.main("replay", hooks=module)

    assert _outcomes(result) == [(expected, "GET /users")], result.output
    assert bool(_list_crash_files(crash_cache_dir(tmp_path))) is (expected == "ERROR")


def test_replay_ignored_auth_is_fixed_once_the_schema_makes_the_operation_public(cli, app_runner, ctx):
    operation = {"security": [{"BearerAuth": []}], "responses": {"200": {"description": "OK"}}}
    schema = ctx.openapi.build_schema(
        {"/data": {"get": operation}},
        components={"securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    app = ctx.openapi.make_flask_app_from_schema(schema)
    app.add_url_rule("/data", "data", lambda: "{}")
    options = ("--phases=fuzzing", "--max-examples=1", "--checks=ignored_auth", "--output-sanitize=false")
    cli.run(app_runner.openapi_url(app), *options)
    operation["security"].append({})

    result = cli.main("replay")

    assert _outcomes(result) == [("FIXED", "GET /data")], result.output


def test_replay_graphql_recorded_auth_failure_is_verified(cli, ctx, tmp_path):
    # The recorded response was itself an auth error, so the same error on replay is a faithful reproduction.
    app = Flask(__name__)
    headers = {}

    @app.post("/graphql")
    def graphql():
        return jsonify(_graphql_error("UNAUTHENTICATED")), headers

    module = ctx.write_pymodule(
        """
@schemathesis.check
def has_request_id(ctx, response, case):
    assert "x-request-id" in response.headers
"""
    )
    api = ctx.graphql.serve(GraphQLApp(server=app, kind="flask", endpoint="/graphql"))
    cli.run(
        str(ctx.graphql.write_sdl("type Query { value: Int }")),
        f"--url={api.schema_url}",
        "--phases=fuzzing",
        "--max-examples=1",
        "--checks=has_request_id",
        hooks=module,
    )
    assert _list_crash_files(crash_cache_dir(tmp_path))
    headers["X-Request-Id"] = "1"

    result = cli.main("replay", hooks=module)

    assert result.exit_code == 0, result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == []


def test_replay_rejected_credentials_with_failing_check_keeps_every_file(
    cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli
):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})

    @app.route("/data")
    def data():
        return jsonify({"error": "no auth"}), 401

    schema_url = app_runner.openapi_url(app)
    crash_dir = crash_cache_dir(tmp_path)
    crash_dir.mkdir(parents=True, exist_ok=True)
    for check in ("not_a_server_error", "status_code_conformance"):
        _write_crash(
            crash_dir,
            crash_factory,
            url=f"{schema_url.rsplit('/', 1)[0]}/data",
            schema_location=schema_url,
            path_template="/data",
            status=500,
            body='{"error": "boom"}',
            check=check,
            case_id="Au1Cd2",
        )

    assert cli.main("replay") == snapshot_cli
    assert len(_list_crash_files(crash_dir)) == 2


@pytest.mark.parametrize(
    ("responses", "exit_code", "kept"),
    [
        ({"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}, 0, False),
        ({"200": {"description": "OK"}}, 1, True),
    ],
    ids=["fixed", "still-failing"],
)
def test_replay_recorded_auth_failure_is_verified(
    cli, app_runner, ctx, crash_factory, tmp_path, responses, exit_code, kept
):
    # The recorded failure was itself a 401, so a 401 on replay is a faithful reproduction.
    app = ctx.openapi.make_flask_app({"/data": {"get": {"responses": responses}}})

    @app.route("/data")
    def data():
        return jsonify({"error": "no auth"}), 401

    schema_url = app_runner.openapi_url(app)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}/data",
        schema_location=schema_url,
        path_template="/data",
        status=401,
        body='{"error": "no auth"}',
        check="status_code_conformance",
    )

    result = cli.main("replay", str(crash_file))

    assert result.exit_code == exit_code, result.output
    assert crash_file.exists() is kept


@pytest.mark.parametrize(
    ("header", "credentials", "status", "expected"),
    [
        ("Authorization", (), 401, "FIXED"),
        ("X-Tenant", (), 403, "FIXED"),
        # The token may have expired, so the response does not show that the header is required.
        ("X-Tenant", ("-H", "Authorization: Bearer token"), 401, "ERROR"),
    ],
    ids=["authorization", "custom-header", "credentials-sent"],
)
def test_replay_missing_header_refused_as_unauthorized(cli, app_runner, ctx, header, credentials, status, expected):
    parameters = [{"name": header, "in": "header", "required": True, "schema": {"type": "string"}}]
    app = ctx.openapi.make_flask_app({"/data": {"get": {"parameters": parameters}}})
    is_required = [False]

    @app.route("/data")
    def data():
        return {}, status if is_required[-1] and header not in request.headers else 200

    cli.run(app_runner.openapi_url(app), "--phases=coverage", "--checks=missing_required_header", *credentials)
    is_required.append(True)

    result = cli.main("replay", *credentials)

    assert _outcomes(result) == [(expected, "GET /data")], result.output


def test_replay_ignored_auth_after_an_earlier_refused_step_is_errored(cli, app_runner, ctx, tmp_path, crash_factory):
    app = ctx.openapi.make_flask_app(
        {"/users": {"get": {}}, "/orders": {"get": {"security": [{"ApiKey": []}]}}},
        components={"securitySchemes": {"ApiKey": {"type": "apiKey", "name": "X-Key", "in": "header"}}},
    )
    app.add_url_rule("/users", "users", lambda: ({}, 401))
    app.add_url_rule("/orders", "orders", lambda: ({}, 401))
    checks = [FailingCheck(name="ignored_auth")]
    steps = [
        Step(method="GET", path="/users", status=200),
        Step(method="GET", path="/orders", status=200, checks=checks),
    ]
    _open_writer(tmp_path, app_runner.openapi_url(app)).write(crash_factory.chain(steps=steps))

    result = cli.main("replay")

    assert _outcomes(result) == [("ERROR", "GET /orders")], result.output


def test_replay_ignored_auth_failure_is_fixed_once_credentials_are_enforced(cli, app_runner, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/data": {
                "get": {
                    "security": [{"BearerAuth": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    accepted_without_credentials = [True]

    @app.route("/data")
    def data():
        if not accepted_without_credentials and request.headers.get("Authorization") != f"Bearer {VALID_TOKEN}":
            return jsonify({"error": "no auth"}), 401
        return jsonify({})

    credentials = ("-H", f"Authorization: Bearer {VALID_TOKEN}")
    cli.run(app_runner.openapi_url(app), "--phases=fuzzing", "--max-examples=1", "--checks=ignored_auth", *credentials)
    assert _list_crash_files(crash_cache_dir(tmp_path))
    accepted_without_credentials.clear()

    result = cli.main("replay", *credentials)

    assert result.exit_code == 0, result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == []


def test_replay_chain_with_rejected_credentials_at_earlier_step_is_errored(
    cli, app_runner, ctx, tmp_path, crash_factory, snapshot_cli
):
    # Only the creating step needs credentials; the terminal step's 404 would otherwise read as a fix.
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/users/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )

    @app.route("/users", methods=["POST"])
    def create():
        if request.headers.get("Authorization") != f"Bearer {VALID_TOKEN}":
            return jsonify({"error": "no auth"}), 401
        return jsonify({"id": "u1"}), 201

    @app.route("/users/<id>")
    def get_user(id):
        return jsonify({"error": "not found"}), 404

    schema_url = app_runner.openapi_url(app)
    crash_dir = crash_cache_dir(tmp_path)
    writer = _open_writer(tmp_path, schema_url)
    writer.write(
        crash_factory.chain(
            steps=[
                Step(method="POST", path="/users", status=201, body=b'{"id": "u1"}'),
                Step(
                    method="GET",
                    path="/users/{id}",
                    status=500,
                    body=b'{"error": "boom"}',
                    path_parameters={"id": "u1"},
                    link=Link(
                        operation_id="getUser",
                        parameters=[LinkParameter(location="path", name="id", expression="$response.body#/id")],
                    ),
                    checks=[FailingCheck(name="not_a_server_error")],
                ),
            ]
        )
    )
    crash_files = _list_crash_files(crash_dir)

    assert cli.main("replay", "-H", "Authorization: Bearer nope") == snapshot_cli
    assert _list_crash_files(crash_dir) == crash_files


@pytest.mark.parametrize(
    ("statuses", "exit_code", "verdict"),
    [([401, 500], 1, "x FAILED"), ([200, 401, 401], 2, "! ERROR")],
    ids=["rejected-then-failing", "passing-then-rejected"],
)
def test_replay_attempts_rejected_for_credentials_do_not_count_as_passes(
    cli, app_runner, ctx, crash_factory, tmp_path, statuses, exit_code, verdict
):
    # Each replay attempt gets the next status, as when a token is revoked or refreshed between attempts.
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})
    pending = list(statuses)

    @app.route("/users")
    def users():
        return jsonify([]), pending.pop(0)

    schema_url = app_runner.openapi_url(app)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}/users",
        schema_location=schema_url,
        path_template="/users",
        status=500,
        body='{"error": "was broken"}',
    )

    result = cli.main("replay", str(crash_file))

    assert result.exit_code == exit_code, result.output
    assert verdict in result.output
    assert crash_file.exists()


@pytest.mark.parametrize(
    "location", ["/login?next=/data", "https://sso.example.com/authorize?client_id=1"], ids=["same-host", "other-host"]
)
def test_replay_redirected_to_sign_in_is_errored(cli, app_runner, ctx, crash_factory, tmp_path, snapshot_cli, location):
    crash_file = _get_crash(
        ctx, app_runner, crash_factory, tmp_path, lambda: redirect(location), path="/data", body="{}"
    )

    assert cli.main("replay", str(crash_file)) == snapshot_cli
    assert crash_file.exists()


@pytest.mark.parametrize(
    ("path", "location", "recorded"),
    [
        ("/data", "/data/1", {}),
        ("/login", "/login/", {}),
        (
            "/data",
            "/login",
            {"status": 302, "response_headers": {"Location": ["/login"]}, "check": "status_code_conformance"},
        ),
    ],
    ids=["another-page", "operation-is-sign-in", "recorded-sign-in-redirect"],
)
def test_replay_fixed_with_redirect(cli, app_runner, ctx, crash_factory, tmp_path, path, location, recorded):
    app = ctx.openapi.make_flask_app(
        {path: {"get": {"responses": {"200": {"description": "OK"}, "302": {"description": "Found"}}}}}
    )
    app.add_url_rule(path, view_func=lambda: redirect(location))
    schema_url = app_runner.openapi_url(app)
    crash_file = _write_crash(
        tmp_path,
        crash_factory,
        url=f"{schema_url.rsplit('/', 1)[0]}{path}",
        schema_location=schema_url,
        path_template=path,
        body="{}",
        **{"status": 500, **recorded},
    )

    result = cli.main("replay", str(crash_file))

    assert result.exit_code == 0, result.output
    assert not crash_file.exists()


def test_replay_ignored_auth_is_fixed_once_the_server_redirects_to_sign_in(cli, app_runner, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {"/data": {"get": {"security": [{"BearerAuth": []}]}}},
        components={"securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    views = [lambda: jsonify({})]
    app.add_url_rule("/data", "data", lambda: views[-1]())
    app.add_url_rule("/login", "login", lambda: "Sign in")
    cli.run(
        app_runner.openapi_url(app),
        "--phases=fuzzing",
        "--max-examples=1",
        "--checks=ignored_auth",
        "--output-sanitize=false",
    )
    assert _list_crash_files(crash_cache_dir(tmp_path))
    views.append(lambda: redirect("/login"))

    result = cli.main("replay")

    assert result.exit_code == 0, result.output
    assert _list_crash_files(crash_cache_dir(tmp_path)) == []


def test_replay_failure_of_in_process_app(ctx, cli, snapshot_cli):
    schema = ctx.openapi.build_schema({"/api/crash": {"get": {}}})
    module = ctx.write_pymodule(
        f"""
from flask import Flask, jsonify

app = Flask("crashing")

@app.route("/openapi.json")
def spec():
    return jsonify({schema!r})

@app.route("/api/crash")
def crash():
    raise RuntimeError("boom in handler")
""",
        filename="crashing_app",
    )
    run = cli.run(
        "/openapi.json", f"--app={module}:app", "--max-examples=1", "--phases=fuzzing", "-c", "not_a_server_error"
    )
    case_id = re.search(r"st replay (\S+)", run.stdout).group(1)
    assert cli.main("replay", case_id, f"--app={module}:app") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_replay_lets_the_check_send_its_extra_request_again(cli, ctx, tmp_path, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/value": {"get": {}}})

    @app.route("/value")
    def old_value():
        return jsonify({"version": "old"})

    @app.route("/v2/value")
    def candidate_value():
        return jsonify({"version": "new"})

    @app.route("/v3/value")
    def other_candidate_value():
        return jsonify({"version": "other"})

    api = ctx.openapi.serve(app)
    module = ctx.write_pymodule(
        f"""
@schemathesis.check
def differential(ctx, response, case):
    ctx.send(case, base_url="{api.base_url}/v3")
    candidate = ctx.send(case, base_url="{api.base_url}/v2", label="candidate")
    assert candidate.json() == response.json(), f"Candidate returned {{candidate.json()}}"
"""
    )
    header = "X-Token: secret"
    cli.run(api.schema_url, "-c", "differential", "--phases=fuzzing", "--max-examples=1", "-H", header, hooks=module)
    api.requests.clear()

    assert cli.main("replay", "-H", header, hooks=module) == snapshot_cli
    assert [(captured.path, captured.headers.get("X-Token")) for captured in api.requests] == [
        ("/value", "secret"),
        ("/v3/value", "secret"),
        ("/v2/value", "secret"),
    ]


def test_replay_reruns_class_based_check_with_configured_arguments(cli, ctx, snapshot_cli, monkeypatch):
    app = ctx.openapi.make_flask_app({"/quote": {"get": {}}})

    @app.route("/quote")
    def quote():
        return jsonify({"price": 1})

    @app.route("/v2/quote")
    def candidate_quote():
        return jsonify({"price": 2})

    api = ctx.openapi.serve(app)
    module = ctx.write_pymodule(
        """
@schemathesis.check
class SameAsCandidate:
    def __init__(self, candidate_url):
        self.candidate_url = candidate_url

    def after_response(self, ctx, response, case):
        candidate = ctx.send(case, base_url=self.candidate_url)
        assert candidate.json() == response.json(), f"Candidate returned {candidate.json()}"
"""
    )
    monkeypatch.setenv("CANDIDATE_HOST", api.base_url)
    config = {"checks": {"SameAsCandidate": {"candidate_url": "${CANDIDATE_HOST}/v2"}}}
    cli.run(
        api.schema_url, "-c", "SameAsCandidate", "--phases=fuzzing", "--max-examples=1", hooks=module, config=config
    )

    assert cli.main("replay", hooks=module, config=config) == snapshot_cli
