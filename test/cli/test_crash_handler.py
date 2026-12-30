from __future__ import annotations

import json
from pathlib import Path
from queue import Queue

import pytest
from flask import jsonify, request

from schemathesis.cli.commands.run.handlers.crashes import (
    _FinishedScenario,
    _run,
)
from schemathesis.config import SanitizationConfig
from schemathesis.core.failures import Failure
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.reporting.crashes import MANIFEST_FILENAME
from test.apps.catalog.graphql import bookstore
from test.apps.catalog.openapi import sign_up
from test.apps.catalog.soap import orders
from test.utils import crash_cache_dir


def _failure() -> Failure:
    return Failure(operation="GET /x", title="Server error", message="boom")


def _failing_recorder(case_factory, response_factory, *, label: str = "GET /users") -> ScenarioRecorder:
    recorder = ScenarioRecorder(label=label)
    case = case_factory()
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    response = response_factory.core(status_code=500, content=b'{"error": "boom"}', url="http://127.0.0.1/users")
    recorder.record_response(case_id=case.id, response=response)
    recorder.record_check_failure(name="not_a_server_error", case_id=case.id, code_sample="curl x", failure=_failure())
    return recorder


def _passing_recorder(case_factory, response_factory, *, label: str = "GET /users") -> ScenarioRecorder:
    recorder = ScenarioRecorder(label=label)
    case = case_factory()
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=case.id, response=response_factory.core())
    recorder.record_check_success(name="not_a_server_error", case_id=case.id)
    return recorder


def _run_crash_writer(queue: Queue, directory: Path) -> None:
    _run(
        directory=directory,
        schema_location="http://x/schema",
        base_url="http://x",
        tls_verify=True,
        sanitization=SanitizationConfig(),
        queue=queue,
    )


def test_failing_case_ids_returns_every_failing_case():
    recorder = ScenarioRecorder(label="GET /users")
    recorder.record_check_success(name="not_a_server_error", case_id="ok")
    recorder.record_check_failure(name="not_a_server_error", case_id="bad-1", code_sample="", failure=_failure())
    recorder.record_check_failure(name="not_a_server_error", case_id="bad-2", code_sample="", failure=_failure())

    assert sorted(recorder.failing_case_ids()) == ["bad-1", "bad-2"]


def test_passing_scenario_does_not_delete_failing_crash(case_factory, response_factory, tmp_path):
    # A passing example of an operation must not wipe the crash recorded by a failing example of the same operation.
    crashes_dir = tmp_path / "crashes"
    queue: Queue = Queue()
    queue.put(
        _FinishedScenario(recorder=_failing_recorder(case_factory, response_factory, label="GET /users"), success=False)
    )
    queue.put(
        _FinishedScenario(recorder=_passing_recorder(case_factory, response_factory, label="GET /users"), success=True)
    )
    queue.put(None)

    _run_crash_writer(queue, crashes_dir)

    assert len(_crash_files(crashes_dir)) == 1


def test_fuzz_crash_records_real_operation_not_phase_label(case_factory, response_factory, tmp_path):
    crashes_dir = tmp_path / "crashes"
    queue: Queue = Queue()
    queue.put(
        _FinishedScenario(recorder=_failing_recorder(case_factory, response_factory, label="Fuzz tests"), success=False)
    )
    queue.put(None)

    _run_crash_writer(queue, crashes_dir)

    (crash_file,) = _crash_files(crashes_dir)
    crash = json.loads(crash_file.read_text())
    assert crash["operation"] == "GET /users"


def test_passing_operation_removes_only_stale_crash(case_factory, response_factory, tmp_path):
    # An operation that passed and never failed this run drops its stale crash from an earlier run.
    crashes_dir = tmp_path / "crashes"
    writer_queue: Queue = Queue()
    writer_queue.put(
        _FinishedScenario(recorder=_failing_recorder(case_factory, response_factory, label="GET /users"), success=False)
    )
    writer_queue.put(None)
    _run_crash_writer(writer_queue, crashes_dir)
    assert _crash_files(crashes_dir)

    heal_queue: Queue = Queue()
    heal_queue.put(
        _FinishedScenario(recorder=_passing_recorder(case_factory, response_factory, label="GET /users"), success=True)
    )
    heal_queue.put(None)
    _run_crash_writer(heal_queue, crashes_dir)

    assert not _crash_files(crashes_dir)


def _crash_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return [path for path in directory.rglob("*.json") if path.name != MANIFEST_FILENAME]


@pytest.mark.parametrize("same_schema", [True, False], ids=["same-schema", "another-schema"])
def test_run_moves_crash_files_of_older_versions_into_its_schema_directory(cli, ctx, tmp_path, same_schema):
    schema_url = ctx.openapi.apps.failure().schema_url
    cli.run(schema_url, "--max-examples=1", "--phases=fuzzing")
    crashes = crash_cache_dir(tmp_path)
    (schema_directory,) = [path for path in crashes.iterdir() if path.is_dir()]
    # Older versions kept crash files directly in the crashes directory.
    for path in schema_directory.iterdir():
        path.rename(crashes / path.name)
    schema_directory.rmdir()
    flat = sorted(path.name for path in crashes.glob("*.json"))

    cli.run(
        schema_url if same_schema else ctx.openapi.apps.success().schema_url, "--max-examples=1", "--phases=fuzzing"
    )

    assert sorted(path.name for path in crashes.glob("*.json")) == ([] if same_schema else flat)


def test_crash_file_written_on_failure(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/boom": {
                "get": {
                    "responses": {
                        "200": {"description": "OK"},
                        "500": {"description": "Error"},
                    }
                }
            }
        }
    )

    @app.route("/boom")
    def boom():
        return jsonify({"error": "crash"}), 500

    cli.run_openapi_app(app, "--max-examples=1", config={"project": [{"title": "Test"}]})

    # Crashes co-locate with the project's cache: a named project writes under <title>/cache/crashes.
    crash_files = _crash_files(tmp_path / ".schemathesis" / "test" / "cache" / "crashes")
    assert len(crash_files) == 1, crash_files
    assert not _crash_files(crash_cache_dir(tmp_path))

    crash = json.loads(crash_files[0].read_text())
    step = crash["sequence"][0]
    assert (
        crash["operation"],
        step["method"],
        step["response"]["status_code"],
        [c["name"] for c in step["checks"]],
    ) == ("GET /boom", "GET", 500, ["not_a_server_error"])


def test_crash_file_written_for_failures_in_errored_scenario(cli, ctx, tmp_path):
    # Checks that failed before a scenario errored still get crash files, so the replay hints resolve.
    api = ctx.openapi.apps.missing_path_parameter()

    cli.run(api.schema_url, "--max-examples=5")

    crash_files = _crash_files(crash_cache_dir(tmp_path))
    checks = {
        check["name"] for f in crash_files for step in json.loads(f.read_text())["sequence"] for check in step["checks"]
    }
    assert checks == {"status_code_conformance"}


SERVER_ERROR = ({"error": "boom"}, 500)
BAD_GATEWAY = ("Bad Gateway", 502)
OK = ({}, 200)


@pytest.mark.parametrize(
    ("check", "response", "command", "is_kept"),
    [
        ("status_code_conformance", SERVER_ERROR, "run", True),
        ("status_code_conformance", SERVER_ERROR, "fuzz", True),
        ("status_code_conformance", OK, "run", True),
        ("no_internal_error", BAD_GATEWAY, "run", True),
        ("no_internal_error", OK, "run", False),
        ("no_internal_error", OK, "fuzz", False),
    ],
    ids=[
        "run-without-the-check",
        "fuzz-without-the-check",
        "run-without-the-check-on-fixed-operation",
        "check-does-not-apply",
        "fixed-run",
        "fixed-fuzz",
    ],
)
def test_crash_file_is_removed_only_when_its_check_passes(
    cli, ctx, app_runner, tmp_path, check, response, command, is_kept
):
    responses = {"200": {"description": "OK"}, "500": {"description": "Error"}}
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": responses}}})
    sent = [SERVER_ERROR]

    @app.route("/items")
    def items():
        return sent[-1]

    module = ctx.write_pymodule(
        """
@schemathesis.check
def no_internal_error(ctx, response, case):
    if response.status_code == 502:
        return True
    assert response.status_code != 500
"""
    )
    url = app_runner.openapi_url(app)
    cli.run(url, "--max-examples=1", "--phases=fuzzing", "--checks=no_internal_error", hooks=module)
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert len(recorded) == 1

    sent.append(response)
    limits = ["--max-time=30"] if command == "fuzz" else ["--max-examples=1", "--phases=fuzzing"]
    cli.main(command, url, f"--checks={check}", *limits, hooks=module)

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


VALID_ITEM = ({"id": 1}, 200, {"X-Limit": "5"})
WRONG_BODY = ({"id": "x"}, 200)
WRONG_HEADER = ({"id": 1}, 200, {"X-Limit": "x"})
WRONG_CONTENT_TYPE = ("id", 200, {"Content-Type": "text/csv"})
UNAUTHORIZED = ({}, 401)
NOT_FOUND = ({}, 404)
NO_CONTENT = ("", 204)
UNDOCUMENTED_STATUS = ({"id": 1}, 202)
RATE_LIMITED = ({"id": 1}, 429, {"X-Limit": "1"})
DOCUMENTED_SERVER_ERROR = ({"id": 1}, 500, {"X-Limit": "1"})
IMAGE = (b"\x89PNG", 200, {"Content-Type": "image/png"})
TOO_LONG_STREAM = ("data: 1\n\n" * 15, 200, {"Content-Type": "text/event-stream"})
# Only the first 20 events are read.
STREAM_CUT_SHORT = ("data: 1\n\n" * 30, 200, {"Content-Type": "text/event-stream"})
VALID_STREAM = ("data: 1\n\n", 200, {"Content-Type": "text/event-stream"})


@pytest.mark.parametrize(
    ("check", "broken", "response", "command", "is_kept"),
    [
        ("response_schema_conformance", WRONG_BODY, UNAUTHORIZED, "run", True),
        ("response_schema_conformance", WRONG_BODY, UNAUTHORIZED, "fuzz", True),
        ("response_schema_conformance", WRONG_BODY, NOT_FOUND, "run", True),
        ("response_schema_conformance", WRONG_BODY, NO_CONTENT, "run", True),
        ("response_schema_conformance", WRONG_BODY, RATE_LIMITED, "run", True),
        ("response_schema_conformance", WRONG_BODY, IMAGE, "run", True),
        ("response_schema_conformance", WRONG_BODY, VALID_ITEM, "run", False),
        ("response_schema_conformance", TOO_LONG_STREAM, STREAM_CUT_SHORT, "run", True),
        ("response_schema_conformance", TOO_LONG_STREAM, VALID_STREAM, "run", False),
        ("response_headers_conformance", WRONG_HEADER, UNAUTHORIZED, "run", True),
        ("response_headers_conformance", WRONG_HEADER, NOT_FOUND, "run", True),
        ("response_headers_conformance", WRONG_HEADER, DOCUMENTED_SERVER_ERROR, "run", True),
        ("response_headers_conformance", WRONG_HEADER, VALID_ITEM, "run", False),
        ("content_type_conformance", WRONG_CONTENT_TYPE, UNAUTHORIZED, "run", True),
        ("content_type_conformance", WRONG_CONTENT_TYPE, NOT_FOUND, "run", True),
        ("content_type_conformance", WRONG_CONTENT_TYPE, VALID_ITEM, "run", False),
        ("status_code_conformance", UNDOCUMENTED_STATUS, UNAUTHORIZED, "run", True),
        ("status_code_conformance", UNDOCUMENTED_STATUS, VALID_ITEM, "run", False),
    ],
    ids=[
        "body-not-documented",
        "body-not-documented-in-fuzz",
        "body-of-undocumented-status",
        "status-without-body",
        "body-of-documented-rate-limit",
        "body-of-unreadable-media-type",
        "body-fixed",
        "stream-cut-short",
        "stream-fixed",
        "headers-not-documented",
        "headers-of-undocumented-status",
        "headers-of-documented-server-error",
        "headers-fixed",
        "content-type-not-documented",
        "content-type-of-undocumented-status",
        "content-type-fixed",
        "undocumented-status-hidden-by-documented-unauthorized",
        "undocumented-status-fixed",
    ],
)
def test_crash_file_is_kept_when_response_does_not_show_a_conformance_fix(
    cli, ctx, app_runner, tmp_path, check, broken, response, command, is_kept
):
    item = {"type": "object", "properties": {"id": {"type": "integer"}}}
    success = {
        "description": "OK",
        "headers": {"X-Limit": {"schema": {"type": "integer"}}},
        "content": {
            "application/json": {"schema": item},
            "image/png": {"schema": item},
            "text/event-stream": {"schema": {"type": "array", "maxItems": 10}},
        },
    }
    responses = {
        **dict.fromkeys(["200", "204", "429", "500"], success),
        "401": {"description": "Unauthorized"},
    }
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": responses}}}, version="3.2.0")
    sent = [broken]

    @app.route("/items")
    def items():
        return sent[-1]

    url = app_runner.openapi_url(app)
    cli.run(url, "--max-examples=1", "--phases=fuzzing", f"--checks={check}")
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert len(recorded) == 1

    sent.append(response)
    limits = ["--max-time=1"] if command == "fuzz" else ["--max-examples=1", "--phases=fuzzing"]
    cli.main(command, url, f"--checks={check}", *limits)

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


def _accept_everything():
    return {}, 200


def _reject_everything():
    return {}, 400


def _accept_valid():
    if request.method != "GET":
        return {}, 405, {"Allow": "GET"}
    if request.args.get("limit", "").isdigit() and request.headers.get("X-Key", "").isdigit():
        return {}, 200
    return {}, 400


def _refuse_without_key():
    return ({}, 200) if "X-Key" in request.headers else ({}, 401)


COVERAGE = ("run", "--phases=coverage")
POSITIVE_FUZZING = ("run", "--phases=fuzzing", "--mode=positive", "--max-examples=1")
NEGATIVE_FUZZING = ("run", "--phases=fuzzing", "--mode=negative", "--max-examples=1")
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "QUERY"]


@pytest.mark.parametrize(
    ("check", "broken", "server", "command", "is_kept"),
    [
        ("negative_data_rejection", _accept_everything, _accept_everything, POSITIVE_FUZZING, True),
        (
            "negative_data_rejection",
            _accept_everything,
            _accept_everything,
            ("fuzz", "--mode=positive", "--max-time=1"),
            True,
        ),
        ("negative_data_rejection", _accept_everything, _accept_valid, COVERAGE, False),
        ("positive_data_acceptance", _reject_everything, _reject_everything, NEGATIVE_FUZZING, True),
        ("positive_data_acceptance", _reject_everything, _accept_valid, COVERAGE, False),
        ("missing_required_header", _accept_everything, _accept_everything, NEGATIVE_FUZZING, True),
        ("missing_required_header", _accept_everything, _accept_valid, COVERAGE, False),
        ("missing_required_header", _accept_everything, _refuse_without_key, COVERAGE, False),
        ("unsupported_method", _accept_everything, _accept_everything, NEGATIVE_FUZZING, True),
        ("unsupported_method", _accept_everything, _accept_valid, COVERAGE, False),
    ],
    ids=[
        "invalid-data-not-sent",
        "invalid-data-not-sent-in-fuzz",
        "invalid-data-rejected",
        "valid-data-not-sent",
        "valid-data-accepted",
        "header-not-omitted",
        "omitted-header-rejected",
        "omitted-header-unauthorized",
        "undeclared-method-not-sent",
        "undeclared-method-rejected",
    ],
)
def test_crash_file_is_kept_when_its_kind_of_request_is_not_sent(
    cli, ctx, app_runner, tmp_path, check, broken, server, command, is_kept
):
    parameters = [
        {"name": "limit", "in": "query", "required": True, "schema": {"type": "integer", "minimum": 0}},
        {"name": "X-Key", "in": "header", "required": True, "schema": {"type": "integer", "minimum": 0}},
    ]
    responses = {"200": {"description": "OK"}, "400": {"description": "Bad Request"}}
    app = ctx.openapi.make_flask_app({"/items": {"get": {"parameters": parameters, "responses": responses}}})
    servers = [broken]

    @app.route("/items", methods=ALL_METHODS, provide_automatic_options=False)
    def items():
        return servers[-1]()

    url = app_runner.openapi_url(app)
    cli.run(url, f"--checks={check}", "--phases=coverage")
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    servers.append(server)
    cli.main(command[0], url, f"--checks={check}", *command[1:])

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


def _refuse_credentials():
    return {}, 401


def _fail():
    return {}, 503


def _limit_rate():
    return {}, 429


def _refuse_access():
    return {}, 403


def _refuse_credentials_of_declared_method():
    return ({}, 401) if request.method == "GET" else ({}, 405, {"Allow": "GET"})


def _refuse_all_but_owner():
    return ({}, 200) if request.headers.get("Authorization") == "Bearer owner" else ({}, 401)


def _allow_undeclared_method():
    return {}, 200, {"Allow": "GET, DELETE"}


def _allow_declared_method():
    return {}, 200, {"Allow": "GET"}


@pytest.mark.parametrize(
    ("check", "broken", "server", "arguments", "is_kept"),
    [
        ("positive_data_acceptance", _reject_everything, _refuse_credentials, COVERAGE, True),
        ("positive_data_acceptance", _reject_everything, _fail, COVERAGE, True),
        ("positive_data_acceptance", _reject_everything, _accept_everything, COVERAGE, False),
        ("unsupported_method", _accept_everything, _refuse_credentials, COVERAGE, True),
        ("ignored_auth", _accept_everything, _reject_everything, COVERAGE, True),
        ("ignored_auth", _accept_everything, _refuse_credentials, COVERAGE, False),
        (
            "ignored_auth",
            _accept_everything,
            _refuse_all_but_owner,
            (*COVERAGE, "--header=Authorization: Bearer owner"),
            False,
        ),
        ("allow_header_conformance", _allow_undeclared_method, _allow_undeclared_method, POSITIVE_FUZZING, True),
        ("allow_header_conformance", _allow_undeclared_method, _accept_everything, COVERAGE, True),
        ("allow_header_conformance", _allow_undeclared_method, _allow_declared_method, COVERAGE, False),
        ("not_a_server_error", _fail, _refuse_credentials, COVERAGE, True),
        ("not_a_server_error", _fail, _refuse_access, COVERAGE, True),
        ("not_a_server_error", _fail, _refuse_credentials_of_declared_method, COVERAGE, True),
        ("not_a_server_error", _fail, _limit_rate, COVERAGE, True),
        ("not_a_server_error", _fail, _reject_everything, COVERAGE, False),
        (
            "not_a_server_error",
            _fail,
            _refuse_all_but_owner,
            (*COVERAGE, "--header=Authorization: Bearer owner"),
            False,
        ),
        ("negative_data_rejection", _accept_everything, _refuse_credentials, COVERAGE, True),
        ("negative_data_rejection", _accept_everything, _limit_rate, COVERAGE, True),
        ("negative_data_rejection", _accept_everything, _fail, COVERAGE, True),
    ],
    ids=[
        "valid-data-unauthorized",
        "valid-data-server-error",
        "valid-data-accepted",
        "undeclared-method-unauthorized",
        "auth-hidden-by-bad-request",
        "auth-required",
        "auth-required-with-valid-credentials",
        "allow-header-not-requested",
        "allow-header-absent",
        "allow-header-fixed",
        "server-error-hidden-by-unauthorized",
        "server-error-hidden-by-forbidden",
        "server-error-not-checked-by-undeclared-method",
        "server-error-hidden-by-rate-limit",
        "server-error-fixed",
        "server-error-fixed-with-valid-credentials",
        "invalid-data-unauthorized",
        "invalid-data-rate-limited",
        "invalid-data-server-error",
    ],
)
def test_crash_file_is_kept_when_response_does_not_show_a_fix(
    cli, ctx, app_runner, tmp_path, check, broken, server, arguments, is_kept
):
    parameters = [{"name": "limit", "in": "query", "schema": {"type": "integer"}}]
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": parameters,
                    "responses": {"200": {"description": "OK"}},
                    "security": [{"Bearer": []}],
                }
            }
        },
        components={"securitySchemes": {"Bearer": {"type": "http", "scheme": "bearer"}}},
    )
    servers = [broken]

    @app.route("/items", methods=ALL_METHODS, provide_automatic_options=False)
    def items():
        return servers[-1]()

    url = app_runner.openapi_url(app)
    cli.run(url, f"--checks={check}", "--phases=coverage")
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    servers.append(server)
    cli.main(arguments[0], url, f"--checks={check}", *arguments[1:])

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


def test_crash_file_is_removed_when_config_accepts_the_server_error(cli, ctx, tmp_path):
    api = ctx.openapi.apps.failure()
    arguments = (api.schema_url, "--checks=not_a_server_error", "--phases=fuzzing", "--max-examples=1")
    cli.run(*arguments)
    assert _crash_files(crash_cache_dir(tmp_path))

    cli.run(*arguments, config={"checks": {"not_a_server_error": {"expected-statuses": ["2xx", "500"]}}})

    assert _crash_files(crash_cache_dir(tmp_path)) == []


def test_crash_file_is_kept_when_hook_reports_missing_resource(cli, ctx, app_runner, tmp_path):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})
    statuses = [400]
    app.add_url_rule("/items", "items", lambda: ({}, statuses[-1]))
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def classify_call_outcome(context, case, response):
    if response.status_code == 422:
        return schemathesis.CallOutcome.UNREACHABLE
"""
    )
    arguments = (
        app_runner.openapi_url(app),
        "--checks=positive_data_acceptance",
        "--phases=fuzzing",
        "--max-examples=1",
    )
    cli.run(*arguments, hooks=module)
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    statuses.append(422)
    cli.run(*arguments, hooks=module)

    assert _crash_files(crash_cache_dir(tmp_path)) == recorded


@pytest.mark.parametrize(
    ("body", "status", "is_kept"),
    [
        ("Not found", 404, True),
        ("<soap:Fault><faultcode>soap:Client</faultcode><faultstring>Refused</faultstring></soap:Fault>", 401, True),
        ("<soap:Fault><faultcode>soap:Client</faultcode><faultstring>Refused</faultstring></soap:Fault>", 500, False),
    ],
    ids=["no-envelope", "unauthorized", "rejection"],
)
def test_soap_crash_file_is_kept_when_response_does_not_show_a_fix(cli, ctx, tmp_path, body, status, is_kept):
    fault = "<soap:Fault><faultcode>soap:Server</faultcode><faultstring>Failed</faultstring></soap:Fault>"
    responses = [(fault, 500)]
    server = ctx.soap.serve(orders.orders_with_response(lambda: responses[-1]))
    arguments = (server.wsdl_url, "--max-examples=1", "--phases=fuzzing", "--include-name=Orders.CancelOrder")
    cli.run(*arguments)
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    responses.append((body, status))
    cli.run(*arguments)

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


def _refuse_credentials_in_graphql_error():
    return {"data": None, "errors": [{"message": "Log in", "extensions": {"code": "UNAUTHENTICATED"}}]}, 200


def _reject_graphql_query():
    return {"errors": [{"message": "Cannot query field"}]}, 200


def _fail_in_graphql_error():
    return {"data": None, "errors": [{"message": "Failed", "path": ["getBooks"]}]}, 200


def _return_wrong_graphql_data():
    return {"data": {"getBooks": 1}}, 200


def _return_graphql_null():
    return {"data": None}, 200


def _return_graphql_data():
    return {"data": {"getBooks": []}}, 200


@pytest.mark.parametrize(
    ("check", "broken", "server", "is_kept"),
    [
        ("not_a_server_error", _fail, _refuse_credentials, True),
        ("not_a_server_error", _fail, _refuse_credentials_in_graphql_error, True),
        ("not_a_server_error", _fail, _limit_rate, True),
        ("not_a_server_error", _fail, _return_graphql_data, False),
        ("positive_data_acceptance", _reject_graphql_query, _refuse_credentials_in_graphql_error, True),
        ("positive_data_acceptance", _reject_graphql_query, _fail, True),
        ("positive_data_acceptance", _reject_graphql_query, _return_graphql_data, False),
        ("response_schema_conformance", _return_wrong_graphql_data, _fail, True),
        ("response_schema_conformance", _return_wrong_graphql_data, _fail_in_graphql_error, True),
        ("response_schema_conformance", _return_wrong_graphql_data, _return_graphql_null, True),
        ("response_schema_conformance", _return_wrong_graphql_data, _return_graphql_data, False),
    ],
    ids=[
        "server-error-hidden-by-unauthorized",
        "server-error-hidden-by-unauthorized-in-body",
        "server-error-hidden-by-rate-limit",
        "server-error-fixed",
        "valid-data-unauthorized-in-body",
        "valid-data-server-error",
        "valid-data-accepted",
        "wrong-data-hidden-by-server-error",
        "wrong-data-hidden-by-error-in-body",
        "wrong-data-replaced-by-null",
        "wrong-data-fixed",
    ],
)
def test_graphql_crash_file_is_kept_when_response_does_not_show_a_fix(
    cli, ctx, tmp_path, check, broken, server, is_kept
):
    api = bookstore.books()
    servers = [broken]

    @api.server.before_request
    def respond():
        if b"__schema" not in request.get_data():
            return servers[-1]()

    arguments = [
        ctx.graphql.serve(api).schema_url,
        f"--checks={check}",
        "--include-name=Query.getBooks",
        *POSITIVE_FUZZING[1:],
    ]
    cli.run(*arguments)
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    servers.append(server)
    cli.run(*arguments)

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


# Enough scenarios for one of them to read an item between its creation and deletion.
STATEFUL = ("--phases=stateful", "--max-examples=30")


@pytest.mark.parametrize(
    ("check", "broken", "read_statuses", "arguments", "is_kept"),
    [
        ("use_after_free", {"deleted": 200}, {"deleted": 200}, POSITIVE_FUZZING[1:], True),
        ("use_after_free", {"deleted": 200}, {"deleted": 401}, STATEFUL, True),
        ("use_after_free", {"deleted": 200}, {"deleted": 404}, STATEFUL, False),
        ("ensure_resource_availability", {"created": 404}, {"created": 404}, POSITIVE_FUZZING[1:], True),
        ("ensure_resource_availability", {"created": 404}, {"created": 401, "deleted": 401}, STATEFUL, True),
        ("ensure_resource_availability", {"created": 404}, {"created": 200}, STATEFUL, False),
    ],
    ids=[
        "nothing-deleted",
        "read-after-delete-unauthorized",
        "read-after-delete-fixed",
        "nothing-created",
        "read-after-create-unauthorized",
        "read-after-create-fixed",
    ],
)
def test_crash_file_is_kept_when_request_sequence_does_not_show_a_fix(
    cli, ctx, app_runner, tmp_path, check, broken, read_statuses, arguments, is_kept
):
    item = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    parameters = [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}]
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {"application/json": {"schema": item}},
                            "links": {
                                "Read": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}},
                                "Delete": {"operationId": "deleteItem", "parameters": {"id": "$response.body#/id"}},
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": parameters,
                    "responses": {"200": {"description": "OK"}},
                },
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": parameters,
                    "responses": {
                        "204": {
                            "description": "Deleted",
                            "links": {
                                "Read": {"operationId": "getItem", "parameters": {"id": "$request.path.id"}},
                            },
                        }
                    },
                },
            },
        }
    )
    created = []
    deleted = set()
    statuses = [broken]

    @app.route("/items", methods=["POST"])
    def create_item():
        created.append(len(created) + 1)
        return {"id": created[-1]}, 201

    @app.route("/items/<id>", methods=["GET", "DELETE"])
    def one_item(id):
        # Neither check reports 400 for an item that was never created
        if id not in map(str, created):
            return {}, 400
        if request.method == "DELETE":
            deleted.add(id)
            return "", 204
        return {}, statuses[-1].get("deleted" if id in deleted else "created", 200)

    url = app_runner.openapi_url(app)
    cli.run(url, f"--checks={check}", *STATEFUL)
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert recorded

    statuses.append(read_statuses)
    cli.run(url, f"--checks={check}", *arguments)

    assert _crash_files(crash_cache_dir(tmp_path)) == (recorded if is_kept else [])


def test_known_failure_keeps_its_crash_file(cli, ctx, tmp_path):
    arguments = [ctx.openapi.apps.failure().schema_url, "--max-examples=1", "--phases=fuzzing"]
    cli.run(*arguments, "--baseline=baseline.json")
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert len(recorded) == 1

    result = cli.run(*arguments, "--baseline=baseline.json")

    assert (result.exit_code, _crash_files(crash_cache_dir(tmp_path))) == (0, recorded)


def test_sign_up_keeps_crash_file_of_its_operation(cli, ctx, tmp_path):
    api = sign_up.sign_up_and_login("ok")
    is_broken = [True]

    @api.server.before_request
    def register_error():
        if is_broken[-1] and request.path == "/auth/register":
            return jsonify({"error": "boom"}), 500

    url = ctx.openapi.serve(api).schema_url
    cli.run(url, "--max-examples=1", "--phases=fuzzing", "--include-path=/auth/register", "--checks=not_a_server_error")
    recorded = _crash_files(crash_cache_dir(tmp_path))
    assert len(recorded) == 1

    is_broken.append(False)
    cli.run(url, "--phases=examples")

    assert _crash_files(crash_cache_dir(tmp_path)) == recorded


def test_no_crash_file_when_cache_disabled(cli, ctx, tmp_path, snapshot_cli):
    # With recording off, no crash file is written and the failure must not hint `st replay`.
    app = ctx.openapi.make_flask_app({"/boom": {"get": {"responses": {"500": {"description": "Error"}}}}})

    @app.route("/boom")
    def boom():
        return jsonify({"error": "crash"}), 500

    assert cli.run_openapi_app(app, "--max-examples=1", config={"cache": {"enabled": False}}) == snapshot_cli
    assert not _crash_files(crash_cache_dir(tmp_path))


def test_no_crash_file_on_success(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app({"/ok": {"get": {}}})

    @app.route("/ok")
    def ok():
        return jsonify({})

    cli.run_openapi_app(app, "--max-examples=1")

    assert not _crash_files(crash_cache_dir(tmp_path))


LEAK_PARAMETERS = [
    {"name": "api_key", "in": "query", "required": True, "schema": {"type": "string", "example": "SECRETVALUE"}}
]


def test_crash_file_sanitizes_url_headers_and_typed_values(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {"/leak": {"get": {"parameters": LEAK_PARAMETERS, "responses": {"500": {"description": "Error"}}}}}
    )

    @app.route("/leak")
    def leak():
        return jsonify({"error": "boom"}), 500, {"Authorization": "super-secret-token"}

    cli.run_openapi_app(
        app,
        "--max-examples=1",
        "--phases=coverage",
        "--mode=positive",
        config={"parameters": {"api_key": "SECRETVALUE"}},
    )

    crash = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())
    step = crash["sequence"][0]
    assert "super-secret-token" not in json.dumps(crash)
    assert "SECRETVALUE" not in json.dumps(crash)
    assert "%5BFiltered%5D" in step["url"] or "[Filtered]" in step["url"], step["url"]
    assert step["response"]["headers"].get("authorization") == "[Filtered]"
    assert step["meta"]["raw_containers"] == {"QUERY": {"api_key": "[Filtered]"}}


@pytest.mark.parametrize(
    ("media_type", "value", "masked", "masked_query"),
    [
        (
            "application/x-www-form-urlencoded",
            "api_key=SECRETVALUE&page=1",
            "api_key=%5BFiltered%5D&page=1",
            "api_key=%5BFiltered%5D&page=1",
        ),
        (
            "application/json",
            {"api_key": "SECRETVALUE", "page": 1},
            {"api_key": "[Filtered]", "page": 1},
            "%7B%22api_key%22%3A%22%5BFiltered%5D%22%2C%22page%22%3A1%7D",
        ),
    ],
    ids=["form", "json"],
)
def test_crash_file_sanitizes_whole_query_string(cli, ctx, tmp_path, media_type, value, masked, masked_query):
    parameter = {
        "name": "filter",
        "in": "querystring",
        "required": True,
        "content": {media_type: {"schema": {"enum": [value]}}},
    }
    app = ctx.openapi.make_flask_app({"/leak": {"get": {"parameters": [parameter]}}}, version="3.2.0")

    @app.route("/leak")
    def leak():
        return jsonify({"error": "boom"}), 500

    result = cli.run_openapi_app(app, "--max-examples=1", "--phases=coverage", "--mode=positive")

    crash = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())
    step = crash["sequence"][0]
    assert f"/leak?{masked_query}" in result.stdout
    assert "SECRETVALUE" not in result.stdout + json.dumps(crash)
    assert step["query"] == {RAW_QUERY_STRING_KEY: masked_query}
    assert step["meta"]["raw_containers"] == {"QUERY": {"filter": masked}}


@pytest.mark.parametrize(("location", "field"), [("header", "case_headers"), ("cookie", "cookies")])
def test_crash_file_sanitizes_json_parameters(cli, ctx, tmp_path, location, field):
    parameter = {
        "name": "X-Filter",
        "in": location,
        "required": True,
        "content": {"application/json": {"schema": {"enum": [{"api_key": "SECRETVALUE", "page": 1}]}}},
    }
    app = ctx.openapi.make_flask_app({"/leak": {"get": {"parameters": [parameter]}}})

    @app.route("/leak")
    def leak():
        return jsonify({"error": "boom"}), 500

    result = cli.run_openapi_app(app, "--max-examples=1", "--phases=coverage", "--mode=positive")

    crash = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())
    step = crash["sequence"][0]
    assert "SECRETVALUE" not in result.stdout + json.dumps(crash)
    assert step[field] == {"X-Filter": '{"api_key":"[Filtered]","page":1}'}
    assert step["meta"]["raw_containers"] == {location.upper(): {"X-Filter": {"api_key": "[Filtered]", "page": 1}}}


def test_crash_file_respects_disabled_sanitization(cli, ctx, tmp_path):
    # Crash files follow the output.sanitization rules; disabling sanitization persists raw values.
    app = ctx.openapi.make_flask_app(
        {"/leak": {"get": {"parameters": LEAK_PARAMETERS, "responses": {"500": {"description": "Error"}}}}}
    )

    @app.route("/leak")
    def leak():
        return jsonify({"error": "boom"}), 500

    cli.run_openapi_app(
        app,
        "--max-examples=1",
        "--phases=coverage",
        "--mode=positive",
        config={"parameters": {"api_key": "SECRETVALUE"}, "output": {"sanitization": {"enabled": False}}},
    )

    step = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())["sequence"][0]
    assert "SECRETVALUE" in step["url"]
    assert step["meta"]["raw_containers"] == {"QUERY": {"api_key": "SECRETVALUE"}}


def test_crash_file_stores_structured_case(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    ),
                    "responses": {"500": {"description": "Error"}},
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        if request.is_json and isinstance(request.get_json(silent=True), dict):
            return jsonify({"error": "boom"}), 500
        return jsonify({}), 200

    # One check, so the run writes one crash file
    cli.run_openapi_app(app, "--max-examples=5", "--phases=fuzzing", "--checks=not_a_server_error")

    crash = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())
    step = crash["sequence"][0]
    # The raw wire body can contain secrets, so only the structured case body is persisted.
    assert "body" not in step
    # The generated body value varies, so assert its shape; the rest of the structured case is fixed.
    assert step["case_body"]["encoding"] == "json"
    assert isinstance(step["case_body"]["value"], dict)
    structured = {
        key: step[key]
        for key in ("method", "path", "path_parameters", "query", "case_headers", "cookies", "media_type")
    }
    assert structured == {
        "method": "POST",
        "path": "/items",
        "path_parameters": {},
        "query": {},
        "case_headers": {},
        "cookies": {},
        "media_type": "application/json",
    }


def test_crash_file_stores_decimals_in_body_as_sent(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app({"/orders": {"post": {"requestBody": ctx.openapi.request_body({})}}})
    app.add_url_rule("/orders", "orders", lambda: ("", 500), methods=["POST"])
    module = ctx.write_pymodule(
        """
from decimal import Decimal

@schemathesis.hook
def before_call(ctx, case, kwargs):
    case.body = {"prices": [Decimal("1.5"), Decimal("77.0")]}
"""
    )

    result = cli.run_openapi_app(
        app, "--max-examples=1", "--phases=fuzzing", "--checks=not_a_server_error", hooks=module
    )

    assert """-d '{"prices": [1.5, 77]}'""" in result.stdout
    step = json.loads(_crash_files(crash_cache_dir(tmp_path))[0].read_text())["sequence"][0]
    assert step["case_body"] == {"encoding": "json", "value": {"prices": [1.5, 77]}}
