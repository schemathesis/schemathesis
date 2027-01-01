from __future__ import annotations

import _thread
import gc
import itertools
import json
import math
import platform
import signal
import socket
import sys
import threading
import time
from dataclasses import asdict
from typing import Annotated
from unittest.mock import ANY
from urllib.parse import urlsplit

import flask
import pytest
from fastapi import FastAPI, Header

import schemathesis
from schemathesis.checks import not_a_server_error
from schemathesis.config import ChecksConfig, FuzzConfig, SchemathesisConfig, SchemathesisWarning
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.errors import HookExecutionError
from schemathesis.core.transport import USER_AGENT
from schemathesis.engine import Status, StopReason, events, from_schema
from schemathesis.engine.recorder import Request
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import CoverageScenario, TestPhase, coverage_scenario
from schemathesis.generation.stateful.state_machine import APIStateMachine
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    positive_data_acceptance,
    response_schema_conformance,
    status_code_conformance,
)
from test.apps.catalog.openapi import basic, error_feedback
from test.apps.fragments import handlers
from test.apps.fragments.schemas import linked_users
from test.utils import EventStream, interrupt_during_finalization


def _api_requests(api):
    return [request for request in api.requests if request.path.startswith("/api/")]


def _scenario(stream, **attrs):
    return stream.find(events.ScenarioFinished, **attrs)


def _last_scenario(stream):
    return stream.find_all(events.ScenarioFinished)[-1]


def _scenario_interactions(stream, **attrs):
    return list(_scenario(stream, **attrs).recorder.interactions.values())


def _scenario_cases(stream, **attrs):
    return list(_scenario(stream, **attrs).recorder.cases.values())


def _all_scenario_cases(stream):
    return [case for scenario in stream.find_all(events.ScenarioFinished) for case in scenario.recorder.cases.values()]


def _scenario_checks(scenario):
    return [check for checks in scenario.recorder.checks.values() for check in checks]


def _last_scenario_checks(stream):
    return _scenario_checks(_last_scenario(stream))


def test_execute_base_url_not_found(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=f"{api.base_url}/404/")
    EventStream(schema).execute()
    assert _api_requests(api) == []


@pytest.mark.parametrize("workers", [1, 2])
def test_interactions(ctx, workers):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, workers=workers).execute()

    assert stream.finished.stop_reason == StopReason.COMPLETED
    api_calls = _api_requests(api)
    assert sorted({r.path for r in api_calls}) == ["/api/failure", "/api/success"]
    for request in api_calls:
        assert (request.method, request.headers["User-Agent"]) == ("GET", USER_AGENT)

    if sys.version_info >= (3, 14):
        encoding = ["gzip, deflate, zstd"]
    else:
        encoding = ["gzip, deflate"]

    interactions = _scenario_interactions(stream, status=Status.FAILURE)
    # Hypothesis tries to shrink the failing input, then replays the minimal one
    assert len(interactions) == 3
    failure = interactions[-1]
    assert asdict(failure.request) == {
        "uri": f"{api.base_url}/api/failure",
        "method": "GET",
        "body": None,
        "body_size": None,
        "headers": {
            "Accept": ["*/*"],
            "Accept-Encoding": encoding,
            "Connection": ["keep-alive"],
            "User-Agent": [USER_AGENT],
            SCHEMATHESIS_TEST_CASE_HEADER: [ANY],
        },
    }
    assert failure.response.status_code == 500
    interactions = _scenario_interactions(stream, status=Status.SUCCESS)
    assert len(interactions) == 1
    success = interactions[0]
    assert asdict(success.request) == {
        "uri": f"{api.base_url}/api/success",
        "method": "GET",
        "body": None,
        "body_size": None,
        "headers": {
            "Accept": ["*/*"],
            "Accept-Encoding": encoding,
            "Connection": ["keep-alive"],
            "User-Agent": [USER_AGENT],
            SCHEMATHESIS_TEST_CASE_HEADER: [ANY],
        },
    }
    assert success.response.status_code == 200
    assert success.response.json() == {"success": True}
    assert success.response.headers["content-type"] == ["application/json"]


def test_asgi_interactions():
    app = FastAPI()
    received = []

    @app.get("/users")
    async def users(
        authorization: Annotated[str | None, Header()] = None, x_custom: Annotated[str | None, Header()] = None
    ):
        received.append((authorization, x_custom))
        return {"success": True}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    stream = EventStream(schema, max_examples=5, auth=("user", "pass"), headers={"X-Custom": "value"}).execute()
    interactions = stream.find_all_interactions()
    assert interactions[0].request.uri == "http://testserver/users"
    assert [interaction.response is not None for interaction in interactions] == [True] * len(interactions)
    assert set(received) == {("Basic dXNlcjpwYXNz", "value")}


def test_wsgi_interactions(ctx):
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})
    received = []

    @app.route("/users")
    def users():
        received.append((flask.request.headers.get("authorization"), flask.request.headers.get("x-custom")))
        return flask.jsonify({"success": True})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    stream = EventStream(schema, max_examples=5, auth=("user", "pass"), headers={"X-Custom": "value"}).execute()
    stream.assert_no_errors()
    interactions = stream.find_all_interactions()
    assert [interaction.response is not None for interaction in interactions] == [True] * len(interactions)
    assert set(received) == {("Basic dXNlcjpwYXNz", "value")}


def test_empty_response_interaction(ctx):
    schema = ctx.openapi.load_app_schema(basic.empty())
    # The endpoint returns 204 with no content.
    stream = EventStream(schema).execute()
    interactions = _scenario_interactions(stream)
    for interaction in interactions:
        assert interaction.request.body is None
        assert interaction.response.encoding is None


LARGE_RESPONSE_BODY = json.dumps({"padding": "x" * 2000, "marker": "tail"}).encode()


def _large_response_schema(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/api/large": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "object",
                                "required": ["marker"],
                                "properties": {"marker": {"enum": ["tail"]}},
                            }
                        )
                    }
                }
            }
        }
    )

    @app.route("/api/large")
    def large():
        return flask.Response(LARGE_RESPONSE_BODY, content_type="application/json")

    return ctx.openapi.load_app_schema(app)


def test_checks_see_full_body_when_recorded_copy_is_truncated(ctx):
    schema = _large_response_schema(ctx)
    schema.config.output.truncation.max_recorded_payload_size = 64
    stream = EventStream(
        schema, checks=[response_schema_conformance], phases=[PhaseName.FUZZING], max_examples=1
    ).execute()

    assert [(check.name, check.status) for check in _last_scenario_checks(stream)] == [
        ("response_schema_conformance", Status.SUCCESS)
    ]
    response = _scenario_interactions(stream)[0].response
    assert (response.content, response.body_size) == (LARGE_RESPONSE_BODY[:64], len(LARGE_RESPONSE_BODY))


def test_response_under_recorded_payload_limit_is_kept_intact(ctx):
    schema = _large_response_schema(ctx)
    schema.config.output.truncation.max_recorded_payload_size = len(LARGE_RESPONSE_BODY) + 1
    stream = EventStream(
        schema, checks=[response_schema_conformance], phases=[PhaseName.FUZZING], max_examples=1
    ).execute()

    response = _scenario_interactions(stream)[0].response
    assert (response.content, response.body_size) == (LARGE_RESPONSE_BODY, len(LARGE_RESPONSE_BODY))


def test_empty_string_response_interaction(ctx):
    schema = ctx.openapi.load_app_schema(basic.empty_string())
    stream = EventStream(schema).execute()
    interactions = _scenario_interactions(stream)
    for interaction in interactions:
        assert interaction.response.content == b""
        assert interaction.response.encoding == "utf-8"


def test_basic_auth_is_sent_with_every_request(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    EventStream(schema, auth=("test", "test")).execute()

    api_calls = _api_requests(api)
    assert sorted({r.path for r in api_calls}) == ["/api/failure", "/api/success"]
    for request in api_calls:
        assert request.headers["Authorization"] == "Basic dGVzdDp0ZXN0"


@pytest.mark.parametrize("converter", [lambda x: x, lambda x: x + "/"], ids=["as-is", "trailing-slash"])
def test_base_url(ctx, converter):
    api = ctx.openapi.apps.success_and_failure()
    base_url = converter(api.base_url)
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=base_url)
    EventStream(schema).execute()

    api_calls = _api_requests(api)
    assert sorted({r.path for r in api_calls}) == ["/api/failure", "/api/success"]


def test_root_url():
    app = FastAPI(
        title="Silly",
        version="1.0.0",
    )

    @app.get("/")
    def empty():
        return {}

    @schemathesis.check
    def check(ctx, response, case):
        assert case.as_transport_kwargs()["url"] == "/"
        assert response.status_code == 200

    schema = schemathesis.openapi.from_asgi("/openapi.json", app=app)
    stream = EventStream(schema, checks=(check,)).execute()
    stream.assert_no_failures()


def test_execute_with_headers(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    headers = {"Authorization": "Bearer 123"}
    EventStream(schema, headers=headers).execute()

    api_calls = _api_requests(api)
    assert sorted({r.path for r in api_calls}) == ["/api/failure", "/api/success"]
    for request in api_calls:
        assert request.headers["Authorization"] == "Bearer 123"


def test_execute_filter_endpoint(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url).include(path_regex="success")
    EventStream(schema).execute()

    api_calls = _api_requests(api)
    assert [(r.method, r.path) for r in api_calls] == [("GET", "/api/success")]


def test_execute_filter_method(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url).include(method="POST")
    # The app defines no POST operations.
    EventStream(schema).execute()
    assert _api_requests(api) == []


def test_form_data(ctx):
    api = ctx.openapi.apps.multipart()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.check
    def is_ok(ctx, response, case):
        assert response.status_code == 200

    @schemathesis.check
    def check_content(ctx, response, case):
        data = response.json()
        assert isinstance(data["key"], str)
        assert data["value"].lstrip("-").isdigit()

    # `formData` parameters must not get a 415 Unsupported Media Type.
    stream = EventStream(
        schema, checks=(is_ok, check_content), max_examples=3, modes=[GenerationMode.POSITIVE]
    ).execute()
    stream.assert_no_errors()
    stream.assert_no_failures()
    multipart_requests = api.calls_to("/api/multipart", method="POST")
    assert len(multipart_requests) == 3
    assert multipart_requests[0].headers["Content-Type"].startswith("multipart/form-data")


def test_headers_override(ctx):
    api = ctx.openapi.apps.headers()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.check
    def check_headers(ctx, response, case):
        data = response.json()
        assert data["X-Token"] == "test"

    stream = EventStream(schema, checks=(check_headers,), headers={"X-Token": "test"}, max_examples=1).execute()
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_unknown_response_code(ctx):
    api = ctx.openapi.apps.teapot()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, checks=(status_code_conformance,), max_examples=1).execute()

    assert stream.failures_count == 1
    check = _last_scenario_checks(stream)[0]
    assert check.name == "status_code_conformance"
    assert check.status == Status.FAILURE
    assert check.failure_info.failure.status_code == 418
    assert check.failure_info.failure.allowed_status_codes == [200]
    assert check.failure_info.failure.defined_status_codes == ["200"]


def test_unknown_response_code_with_default(ctx):
    api = ctx.openapi.apps.failure()
    # The app's 500 falls under its `default` response.
    stream = EventStream(
        schemathesis.openapi.from_url(api.schema_url), checks=(status_code_conformance,), max_examples=1
    ).execute()
    stream.assert_no_failures()
    check = _last_scenario_checks(stream)[0]
    assert check.name == "status_code_conformance"
    assert check.status == Status.SUCCESS


def test_unknown_content_type(ctx):
    api = ctx.openapi.apps.text()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, checks=(content_type_conformance,), max_examples=1).execute()
    assert stream.failures_count == 1
    check = _last_scenario_checks(stream)[0]
    assert check.name == "content_type_conformance"
    assert check.status == Status.FAILURE
    assert check.failure_info.failure.content_type == "text/plain"
    assert check.failure_info.failure.defined_content_types == ["application/json"]


def test_known_content_type(ctx):
    api = ctx.openapi.apps.success()
    stream = EventStream(
        schemathesis.openapi.from_url(api.schema_url),
        checks=(content_type_conformance,),
        max_examples=1,
    ).execute()
    stream.assert_no_failures()


def test_response_conformance_invalid(ctx):
    schema = ctx.openapi.load_app_schema(basic.invalid_response())
    stream = EventStream(
        schema, checks=(response_schema_conformance,), max_examples=1, phases=[PhaseName.FUZZING]
    ).execute()
    assert stream.failures_count == 1
    check = _last_scenario_checks(stream)[-1]
    assert check.failure_info.failure.title == "Response violates schema", check
    assert (
        check.failure_info.failure.message
        == """"success" is a required property

Validated against the response schema for status code 200.

Schema:

    {
        "required": [
            "success"
        ],
        "properties": {
            "success": {
                "type": "boolean"
            }
        },
        "type": "object"
    }

Value:

    {
        "random": "key"
    }"""
    )
    assert check.failure_info.failure.instance == {"random": "key"}
    assert check.failure_info.failure.instance_path == []
    assert check.failure_info.failure.schema == {
        "required": ["success"],
        "properties": {"success": {"type": "boolean"}},
        "type": "object",
    }
    assert check.failure_info.failure.schema_path == ["required"]
    assert check.failure_info.failure.validation_message == '"success" is a required property'


def test_response_conformance_valid(ctx):
    api = ctx.openapi.apps.success()
    stream = EventStream(
        schemathesis.openapi.from_url(api.schema_url), checks=(response_schema_conformance,), max_examples=1
    ).execute()
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_response_conformance_recursive_valid(ctx):
    schema = ctx.openapi.load_app_schema(basic.recursive())
    stream = EventStream(
        schema,
        checks=(response_schema_conformance,),
        max_examples=1,
    ).execute()
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_response_conformance_text(ctx):
    api = ctx.openapi.apps.text()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema,
        checks=(response_schema_conformance,),
        max_examples=1,
    ).execute()
    # The check skips responses that are not `application/json`.
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_response_conformance_malformed_json(ctx):
    api = ctx.openapi.apps.malformed_json()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # The body is malformed JSON under a valid JSON content type.
    stream = EventStream(
        schema,
        checks=(response_schema_conformance,),
        max_examples=1,
    ).execute()
    assert stream.failures_count == 1
    stream.assert_no_errors()

    check = _last_scenario_checks(stream)[-1]
    assert check.failure_info.failure.title == "JSON deserialization error"
    assert check.failure_info.failure.validation_message == "Unterminated string starting at"
    assert check.failure_info.failure.position == 1


@pytest.fixture
def filter_path_parameters():
    # ".." and "." resolve specially, outside this test's scope; "" is no valid path parameter.

    def before_generate_path_parameters(ctx, strategy):
        return strategy.filter(
            lambda x: x["key"] not in ("..", ".", "", "/") and not (isinstance(x["key"], str) and "/" in x["key"])
        )

    schemathesis.hook(before_generate_path_parameters)


@pytest.mark.usefixtures("filter_path_parameters")
def test_path_parameters_encoding(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # WSGI and ASGI apps decode %2F as / and return 404.
    stream = EventStream(
        schema,
        checks=(status_code_conformance,),
        deterministic=True,
    ).execute()
    # Every path parameter is sent quoted.
    stream.assert_no_errors()
    stream.assert_no_failures()


def test_path_enum_value_with_slash_is_sent_encoded(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item", {"type": "string", "enum": ["a/b"]})],
                }
            }
        }
    )
    raw_paths = []

    @app.before_request
    def capture():
        raw_paths.append(flask.request.environ["RAW_URI"])

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(schema, phases=[PhaseName.FUZZING], max_examples=1, modes=[GenerationMode.POSITIVE]).execute()
    stream.assert_no_errors()
    assert {path for path in raw_paths if path.startswith("/items/")} == {"/items/a%2Fb"}


def test_connection_error_is_reported(ctx, app_runner):
    api = ctx.openapi.apps.slow()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=f"http://127.0.0.1:{app_runner.run_resetting_server()}/")
    stream = EventStream(schema).execute()
    assert any(event.status == Status.ERROR for event in stream.find_all(events.ScenarioFinished))


def test_internal_exceptions(ctx):
    # GH: #236
    # An exception during the test, which Hypothesis considers flaky.
    api = ctx.openapi.apps.multipart()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.hook
    def before_call(context, case, kwargs):
        raise ValueError

    stream = EventStream(schema, max_examples=3).execute()
    stream.assert_errors()
    assert [(type(error.value), type(error.value.__cause__)) for error in stream.find_all(events.NonFatalError)] == [
        (HookExecutionError, ValueError)
    ]


def test_behavior_source_added_again_on_the_next_run(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.hook
    def setup(context, schema):
        context.add_behavior_source("branch", limit=8, features=lambda case, response: ["seen"])

    for _ in range(2):
        stream = EventStream(schema, max_examples=1).execute()
        stream.assert_no_errors()
        summary = stream.find(events.EngineFinished).payload
        assert summary.behaviors["GET /api/success"].sources["hooks:branch"].distinct == 1


def test_positive_data_acceptance_multipart_binary(ctx):
    # `format: binary` fields hold raw bytes the JSON Schema validator cannot accept.
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "put": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "immagineFile": {"type": "string", "format": "binary"},
                                "librettoFile": {"type": "string", "format": "binary"},
                            },
                            "required": ["immagineFile"],
                        },
                        media_type="multipart/form-data",
                        required=None,
                    ),
                    "responses": {
                        "200": {"description": "OK"},
                        "422": {"description": "Unprocessable Entity"},
                    },
                }
            }
        }
    )

    @app.route("/upload", methods=["PUT"])
    def upload():
        allowed = {"immagineFile", "librettoFile"}
        if (set(flask.request.form.keys()) | set(flask.request.files.keys())) - allowed:
            return flask.jsonify({"error": "Unexpected fields"}), 422
        return flask.jsonify({"ok": True}), 200

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema,
        checks=[positive_data_acceptance],
        phases=[PhaseName.FUZZING],
        max_examples=50,
        deterministic=True,
        seed=1,
    ).execute()
    stream.assert_no_errors()


@pytest.mark.parametrize(
    ("make_api", "phase"),
    [
        (lambda ctx: ctx.openapi.apps.payload(), PhaseName.FUZZING),
        (lambda ctx: ctx.openapi.apps.stateful_users(), PhaseName.STATEFUL_TESTING),
    ],
    ids=["fuzzing", "stateful"],
)
def test_deterministic_mode_sends_identical_requests_across_runs(ctx, make_api, phase):
    runs = []
    for _ in range(2):
        api = make_api(ctx)
        schema = schemathesis.openapi.from_url(api.schema_url)
        EventStream(schema, phases=[phase], max_examples=10, max_steps=10, deterministic=True).execute()
        runs.append([(request.method, request.path, request.body) for request in api.requests])
    assert runs[0] == runs[1]


def test_fuzzing_phase_failure_requires_a_surfaced_failure(ctx):
    # DELETE mutates state that later generation reads, so Hypothesis reports inconsistent data generation.
    api = ctx.openapi.apps.stateful_users()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_examples=15, phases=[PhaseName.FUZZING], seed=0, deterministic=True).execute()
    phase = stream.find(events.PhaseFinished, phase=lambda value: value.name == PhaseName.FUZZING)
    if phase.status == Status.FAILURE:
        scenarios = stream.find_all(events.ScenarioFinished)
        has_failed_check = any(check.status == Status.FAILURE for s in scenarios for check in _scenario_checks(s))
        has_error = bool(stream.find_all(events.NonFatalError))
        assert has_failed_check or has_error, "Fuzzing failed with no surfaced failure"


def test_payload_explicit_example(ctx):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema).execute()
    stream.assert_no_errors()
    stream.assert_no_failures()

    payload_requests = api.calls_to("/api/payload", method="POST")
    assert payload_requests[0].json() == {"name": "John"}


def test_explicit_examples_from_response(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/items/{itemId}/": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "string"})],
                    "responses": {
                        "200": {
                            "description": "",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Item"},
                                    "examples": {
                                        "Example1": {"value": {"id": "123456"}},
                                        "Example2": {"value": {"itemId": "456789"}},
                                    },
                                }
                            },
                        }
                    },
                }
            }
        },
        components={"schemas": {"Item": {"properties": {"id": {"type": "string"}}}}},
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(schema, max_examples=1, phases=[PhaseName.EXAMPLES]).execute()
    assert [case.value.path_parameters for case in _scenario_cases(stream)] == [
        {"itemId": "123456"},
        {"itemId": "456789"},
    ]


def test_explicit_example_disable(ctx):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema,
        max_examples=1,
        phases=[PhaseName.FUZZING],
    ).execute()
    stream.assert_no_errors()
    stream.assert_no_failures()
    payload_requests = api.calls_to("/api/payload", method="POST")
    assert len(payload_requests) == 1

    assert payload_requests[0].json() != {"name": "John"}


def test_plain_text_body(ctx):
    api = ctx.openapi.apps.plain_text_body()
    schema = schemathesis.openapi.from_url(api.schema_url)

    # A text/plain body is sent verbatim.
    @schemathesis.check
    def check_content(ctx, response, case):
        data = response.content
        assert case.body.encode("utf8") == data

    stream = EventStream(schema, checks=(check_content,), max_examples=3, modes=[GenerationMode.POSITIVE]).execute()
    stream.assert_no_errors()
    stream.assert_no_failures()


def test_invalid_path_parameter(ctx):
    # The schema marks a path parameter as optional; Schemathesis treats it as required.
    schema = ctx.openapi.load_app_schema(basic.invalid_path_parameter())
    stream = EventStream(schema, max_examples=3).execute()
    stream.assert_no_errors()


def test_missing_path_parameter(ctx):
    api = ctx.openapi.apps.missing_path_parameter()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_examples=3).execute()
    stream.assert_errors()
    assert "Path parameter 'id' is not defined" in str(stream.find(events.NonFatalError).info)
    event = _last_scenario(stream)
    assert len(event.recorder.cases) > 0


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://x.test/{unclosed", "'servers[0].url' is not a valid URL template"),
        ("http://[::1/", "'servers[0].url' is not a valid URL: Invalid IPv6 URL"),
    ],
    ids=["template", "url"],
)
def test_malformed_server_url(ctx, url, message):
    # A malformed `servers` entry surfaces as a schema error.
    schema = ctx.openapi.from_full_schema(
        {
            "openapi": "3.0.0",
            "info": {"title": "T", "version": "1"},
            "servers": [{"url": url}],
            "paths": {"/p": {"get": {"responses": {"200": {"description": "OK"}}}}},
        }
    )

    stream = EventStream(schema, max_examples=1).execute()

    stream.assert_errors()
    assert message in str(stream.find(events.NonFatalError).info)


def test_identical_schema_errors_across_generation_modes_reported_once(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer", "maximum": "x"})],
                }
            }
        }
    )

    stream = EventStream(schema, max_examples=1, phases=[PhaseName.FUZZING]).execute()

    assert [(event.info.title, event.label, str(event.value)) for event in stream.find_all(events.NonFatalError)] == [
        (
            "Schema Error",
            "GET /items",
            "Invalid `maximum` definition\n\nLocation:\n    properties -> q -> maximum\n\nProblematic definition:\n"
            '    "x"\n\nError details:\n    "x" is not of type "number"\n\nEnsure that the definition complies '
            "with the OpenAPI specification",
        )
    ]


def test_max_failures(ctx):
    api = ctx.openapi.apps.failure_multiple_failures_unsatisfiable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_failures=2, phases=[PhaseName.FUZZING]).execute()
    assert stream.failures_count <= 2
    errors = stream.find_all(events.NonFatalError)
    assert stream.failures_count + len(errors) == 2
    assert stream.finished.stop_reason == StopReason.FAILURE_LIMIT


def test_first_rate_limited_response_that_fails_a_check_is_reported(ctx):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})
    attempts = []

    @app.route("/items")
    def items():
        attempts.append(1)
        status = 429 if len(attempts) < 3 else 200
        return flask.jsonify({"attempt": len(attempts)}), status, {"Retry-After": "0"}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.rate_limit = "auto"
    stream = EventStream(
        schema, max_examples=1, phases=[PhaseName.FUZZING], checks=[schemathesis.checks.status_code_conformance]
    ).execute()
    recorder = stream.find(events.ScenarioFinished).recorder
    [failed] = [
        case_id for case_id, checks in recorder.checks.items() if any(c.status == Status.FAILURE for c in checks)
    ]
    assert recorder.interactions[failed].response.json() == {"attempt": 1}


def test_max_time(ctx):
    # A path parameter keeps generation from exhausting early, so the clock ends the phase.
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=1, max_examples=2000, phases=[PhaseName.FUZZING]).execute()
    assert stream.finished.stop_reason == StopReason.MAX_TIME


@pytest.mark.parametrize(
    ("unique_inputs", "stop_reason"),
    [(False, StopReason.MAX_TIME), (True, StopReason.COMPLETED)],
    ids=["repeated-inputs", "unique-inputs"],
)
def test_max_time_ends_once_unique_inputs_run_out(ctx, run_clock, unique_inputs, stop_reason):
    # An operation without parameters has one input; once sent, unique inputs leave later cycles nothing to send.
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(unique_inputs=unique_inputs)
    run_clock.advance_on_responses(seconds=1)
    stream = EventStream(schema, max_time=60, max_examples=10, phases=[PhaseName.FUZZING]).execute()

    assert stream.finished.stop_reason == stop_reason


@pytest.mark.parametrize("workers", [1, 2])
def test_max_time_reaches_every_operation(ctx, workers):
    # Without a per-operation share the first operation takes the whole budget, and schema order decides what runs.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # Work before an operation's first case cannot be interrupted, so scale the budget to the runner's speed.
    started = time.monotonic()
    EventStream(schema, max_examples=1, workers=workers, phases=[PhaseName.FUZZING]).execute()
    max_time = max(3, math.ceil(3 * (time.monotonic() - started)))
    stream = EventStream(
        schema, max_time=max_time, max_examples=2000, workers=workers, phases=[PhaseName.FUZZING]
    ).execute()
    tested = {event.label for event in stream.find_all(events.ScenarioFinished)}
    assert tested == {"POST /users/", "GET /users/{user_id}", "PATCH /users/{user_id}"}


def test_max_time_repeats_stateful_phase_where_no_checks_ran(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    runner = EventStream(schema, max_time=60, max_examples=5, phases=[PhaseName.STATEFUL_TESTING])
    schema.config.checks = ChecksConfig.from_dict({"enabled": False})
    stream = runner.schema.execute()
    started = []
    for event in stream:
        if isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.STATEFUL_TESTING:
            started.append(event.phase.skip_reason)
            if len(started) == 2:
                stream.stop()
                break
    stream.generator.close()
    assert started == [None, None]


def _authorization_header_schema(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "parameters": [ctx.openapi.parameter("header", "authorization", {"type": "string"}, required=None)],
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        return flask.jsonify({})

    return ctx.openapi.load_app_schema(app)


def _fuzzing_cycles(schema, run_clock, **options):
    run_clock.advance_on_responses(seconds=1)
    stream = EventStream(
        schema, max_examples=10, max_time=60, modes=[GenerationMode.POSITIVE], phases=[PhaseName.FUZZING], **options
    ).execute()
    # A cycle that holds the operation back sends nothing by design.
    cycles = [
        len(event.recorder.interactions)
        for event in stream.find_all(events.ScenarioFinished)
        if event.skip_reason is None
    ]
    assert len(cycles) > 2
    # The last cycle may be cut by the time limit before sending anything.
    return cycles[1:-1]


@pytest.mark.parametrize("auth_kind", ["basic", "hook"])
def test_header_set_by_auth_is_not_generated_in_later_cycles(ctx, run_clock, auth_kind):
    # Configured auth replaces the generated value, so drawing it repeats one request until max examples.
    schema = _authorization_header_schema(ctx)
    if auth_kind == "hook":

        @schema.auth()
        class TokenAuth:
            def get(self, case, context):
                return "token"

            def set(self, case, data, context):
                case.headers = case.headers or {}
                case.headers["Authorization"] = f"Bearer {data}"

    assert set(_fuzzing_cycles(schema, run_clock, auth=("user", "pass") if auth_kind == "basic" else None)) == {1}


def test_header_auth_sets_only_sometimes_is_still_generated(ctx, run_clock):
    schema = _authorization_header_schema(ctx)

    @schema.auth()
    class FallbackAuth:
        def get(self, case, context):
            return "token"

        def set(self, case, data, context):
            case.headers = case.headers or {}
            case.headers.setdefault("Authorization", f"Bearer {data}")

    assert max(_fuzzing_cycles(schema, run_clock)) > 1


def test_max_time_in_unit_phase_is_not_an_interrupt(ctx):
    # Hitting the time limit is not the user pressing Ctrl-C.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=1, max_examples=2000, phases=[PhaseName.FUZZING]).execute()
    assert stream.finished.stop_reason == StopReason.MAX_TIME
    assert stream.find_all(events.Interrupted) == []
    fuzzing = stream.find(events.PhaseFinished, phase=lambda phase: phase.name == PhaseName.FUZZING)
    assert fuzzing.status != Status.INTERRUPTED


def test_max_time_in_stateful_phase_is_not_an_interrupt(ctx):
    # Reaching the limit is a planned stop; reporting it as Ctrl-C would misattribute it to the user.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=1, max_examples=2000, phases=[PhaseName.STATEFUL_TESTING]).execute()
    assert stream.finished.stop_reason == StopReason.MAX_TIME
    assert stream.find_all(events.Interrupted) == []
    stateful = stream.find(events.PhaseFinished, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)
    assert stateful.status != Status.INTERRUPTED


def test_stateful_cycles_release_their_state_machines(ctx):
    # Hypothesis caches every state machine class it runs, and each cycle builds one, so finished ones must be released.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    statuses = []
    retained = []
    for _ in range(3):
        stream = EventStream(schema, max_examples=1, phases=[PhaseName.STATEFUL_TESTING]).execute()
        statuses.append(
            stream.find(events.PhaseFinished, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING).status
        )
        gc.collect()
        # `isinstance` reads `__class__`, which lazy proxies such as Django's unconfigured settings resolve and fail on.
        retained.append(
            sum(
                1
                for obj in gc.get_objects()
                if issubclass(type(obj), type)
                and issubclass(obj, APIStateMachine)
                and getattr(obj, "schema", None) is schema
            )
        )
    # PyPy keeps the latest cycle's machines alive, so only growth across cycles is a leak.
    assert (statuses, retained) == ([Status.SUCCESS] * 3, [retained[0]] * 3)


def test_max_time_keeps_operation_errors_visible(ctx):
    # Running out of the operation's share does not undo the errors it already produced.
    @schemathesis.check
    def boom(ctx, response, case):
        raise ValueError("boom")

    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # More examples than fit in the time limit, so the clock ends the run.
    stream = EventStream(schema, checks=[boom], max_time=1, max_examples=2000, phases=[PhaseName.FUZZING]).execute()
    errored = {event.label for event in stream.find_all(events.NonFatalError)}
    passed = {event.label for event in stream.find_all(events.ScenarioFinished) if event.status == Status.SUCCESS}
    assert not errored & passed, errored & passed


@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows due to recursion")
def test_skip_operations_with_recursive_references(ctx, schema_with_recursive_references):
    schema = ctx.openapi.from_full_schema(schema_with_recursive_references)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    stream = EventStream(schema).execute()
    stream.assert_after_execution_status(Status.ERROR)
    assert "Cannot generate test data for request body" in str(stream.find(events.NonFatalError).info)


@pytest.mark.parametrize(
    ("phases", "expected", "total_errors"),
    [
        ([PhaseName.EXAMPLES, PhaseName.FUZZING], "Cannot generate test data for query parameter 'key'", 2),
        ([PhaseName.EXAMPLES], "Failed to generate test cases from examples for this API operation", 1),
    ],
)
def test_unsatisfiable_example(ctx, phases, expected, total_errors):
    # See GH-904
    # Filling in missing properties during examples generation hits an unsatisfiable schema.
    schema = ctx.openapi.load_schema(
        {
            "/success": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("query", "key", {"type": "integer", "minimum": 5, "maximum": 4})
                    ],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "foo": {"type": "string", "example": "foo example string"},
                            },
                        },
                        required=None,
                    ),
                }
            }
        }
    )
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    stream = EventStream(schema, max_examples=1, phases=phases).execute()
    stream.assert_errors()
    errors = stream.find_all(events.NonFatalError)
    assert expected in [str(err.value).splitlines()[0] for err in errors]
    assert len(errors) == total_errors


@pytest.mark.parametrize(
    ("phases", "expected"),
    [
        (
            [PhaseName.FUZZING],
            "No supported serializers for media types",
        ),
        (
            [PhaseName.EXAMPLES],
            (
                "Failed to generate test cases from examples for this API operation because of "
                "unsupported payload media types"
            ),
        ),
    ],
)
def test_non_serializable_example(ctx, phases, expected):
    # Filling in a missing request body during examples generation hits a serialization error.
    schema = ctx.openapi.load_schema(
        {
            "/success": {
                "post": {
                    "parameters": [
                        {"name": "key", "in": "query", "required": True, "schema": {"type": "integer"}, "example": 42}
                    ],
                    "requestBody": ctx.openapi.request_body(
                        {"format": "base64", "type": "string"}, media_type="video/mp4", required=None
                    ),
                }
            }
        }
    )
    stream = EventStream(schema, phases=phases, max_examples=1).execute()
    stream.assert_errors()
    errors = stream.find_all(events.NonFatalError)
    assert len(errors) == len(phases)
    assert expected in str(errors[0].info)


def test_invalid_header_in_example(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/success": {
                "post": {
                    "parameters": [
                        {
                            "name": "SESSION",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                            "example": "test\ntest",
                        }
                    ],
                }
            }
        }
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(schema, max_examples=1).execute()
    stream.assert_errors()
    expected = (
        "Failed to generate test cases from examples for this API operation because of some header examples are invalid"
    )
    errors = stream.find_all(events.NonFatalError)
    assert len(errors) == 1
    assert expected in str(errors[0].info)


def test_connection_error(ctx):
    schema = ctx.openapi.load_schema({"/success": {"post": {}}})
    schema.config.update(base_url="http://127.0.0.1:1")
    stream = EventStream(schema, max_examples=1).execute()
    stream.assert_errors()
    expected = "Max retries exceeded with url"
    errors = stream.find_all(events.NonFatalError)
    assert len(errors) == 1
    assert expected in str(errors[0].info)


@pytest.mark.parametrize(
    "phase",
    [PhaseName.FUZZING, PhaseName.STATEFUL_TESTING, PhaseName.CONTINUOUS_FUZZING],
    ids=["fuzzing", "stateful", "st-fuzz"],
)
def test_notes_present_before_the_run_are_not_deleted(ctx, phase):
    note = {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
        "required": ["id", "text"],
    }
    note_id = ctx.openapi.parameter("path", "id", {"type": "integer"})
    app = ctx.openapi.make_flask_app(
        {
            "/notes": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response({"type": "array", "items": {"$ref": "#/components/schemas/Note"}})
                    }
                },
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                            "required": ["text"],
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response({"$ref": "#/components/schemas/Note"}, description="Created")
                    },
                },
            },
            "/notes/{id}": {
                "get": {
                    "parameters": [note_id],
                    "responses": {
                        "200": ctx.openapi.response({"$ref": "#/components/schemas/Note"}),
                        "404": {"description": "Not found"},
                    },
                },
                "delete": {
                    "parameters": [note_id],
                    "responses": {"204": {"description": "Deleted"}, "404": {"description": "Not found"}},
                },
            },
        },
        components={"schemas": {"Note": note}},
    )
    present = {1, 2, 3}
    notes = {number: {"id": number, "text": "kept"} for number in present}
    deleted = []

    @app.route("/notes", methods=["GET"])
    def list_notes():
        return flask.jsonify(list(notes.values()))

    @app.route("/notes", methods=["POST"])
    def create_note():
        body = flask.request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            return flask.jsonify({"error": "invalid"}), 400
        number = body.get("id")
        if number not in notes:
            number = 100 + len(notes) + len(deleted)
        notes[number] = {"id": number, "text": body["text"]}
        return flask.jsonify(notes[number]), 201

    @app.route("/notes/<int:number>", methods=["GET"])
    def get_note(number):
        if number not in notes:
            return flask.jsonify({"error": "missing"}), 404
        return flask.jsonify(notes[number])

    @app.route("/notes/<int:number>", methods=["DELETE"])
    def delete_note(number):
        if notes.pop(number, None) is None:
            return flask.jsonify({"error": "missing"}), 404
        deleted.append(number)
        return "", 204

    # Small ids are reached by guessing only after a few dozen cases.
    stream = EventStream(
        ctx.openapi.load_app_schema(app),
        phases=None if phase is PhaseName.CONTINUOUS_FUZZING else [phase],
        modes=[GenerationMode.POSITIVE],
        max_examples=60,
        seed=2,
    )
    if phase is PhaseName.CONTINUOUS_FUZZING:
        # The time limit only guards against a run that never ends on its own.
        fuzzing = stream.schema.fuzz(FuzzConfig(max_time=30))
        scenarios = 0
        for event in fuzzing:
            scenarios += isinstance(event, events.FuzzScenarioFinished)
            if scenarios == 60:
                fuzzing.stop()
    else:
        stream.execute()

    assert (present & set(deleted), bool(deleted)) == (set(), True)


@pytest.mark.parametrize("phase", [PhaseName.FUZZING, PhaseName.STATEFUL_TESTING], ids=["fuzzing", "stateful"])
@pytest.mark.parametrize(
    ("send", "method"),
    [
        (lambda ctx, case, headers: ctx.send(case, headers=headers), "GET"),
        (lambda ctx, case, headers: ctx.send(case.operation.schema["/users"]["POST"].Case(), headers=headers), "POST"),
        (lambda ctx, case, headers: case.call(headers=headers), "GET"),
    ],
    ids=["same-operation", "other-operation", "direct-call"],
)
def test_case_keeps_its_response_when_a_request_of_a_check_gets_none(ctx, send, method, phase):
    app = ctx.openapi.make_flask_app(linked_users())
    handlers.register_linked_users_create(app)

    @app.before_request
    def drop_connection():
        if "X-Check" in flask.request.headers:
            flask.request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)

    @app.route("/users/<user_id>")
    def get_user(user_id):
        return flask.jsonify({"id": user_id})

    @schemathesis.check
    def sends_request(ctx, response, case):
        if case.operation.method == "get":
            send(ctx, case, {"X-Check": "1"})

    stream = EventStream(
        ctx.openapi.load_app_schema(app), checks=[sends_request], phases=[phase], max_examples=3
    ).execute()

    assert {
        (
            interaction.request.method,
            "X-Check" in interaction.request.headers,
            interaction.response and interaction.response.status_code,
        )
        for interaction in stream.find_all_interactions()
    } == {("POST", False, 201), ("GET", False, 200), (method, True, None)}
    dropped = [
        case_id for event in stream.find_all(events.ScenarioFinished) for case_id in event.recorder.dropped_case_ids()
    ]
    assert stream.find(events.NonFatalError).case_id in dropped


def test_reserved_characters_in_operation_name(ctx):
    # See GH-992
    schema = ctx.openapi.load_app_schema(basic.reserved())

    @schemathesis.check
    def check(ctx, response, case):
        assert response.status_code == 200

    # The operation path contains `:`.
    stream = EventStream(schema, checks=(check,)).execute()
    stream.assert_no_errors()
    stream.assert_no_failures()


def test_hypothesis_errors_propagation(ctx):
    # See: GH-1046
    # Schemathesis can't serialize the `application/xml` body here, while `application/json` still works.
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/data": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                },
                            },
                            "application/xml": {
                                "schema": {
                                    "type": "array",
                                }
                            },
                        },
                    },
                }
            }
        }
    )

    max_examples = 10
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(
        schema,
        max_examples=max_examples,
        checks=[not_a_server_error],
    ).execute()
    after = _last_scenario(stream)
    assert after.status == Status.SUCCESS
    assert len(_scenario_checks(after)) == max_examples
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_encoding_octet_stream(ctx):
    # See: GH-1134
    # An `application/octet-stream` body without `format: binary`.
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/data": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "string",
                        },
                        media_type="application/octet-stream",
                    ),
                }
            }
        }
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(
        schema,
        checks=[not_a_server_error],
    ).execute()
    stream.assert_after_execution_status(Status.SUCCESS)
    stream.assert_no_failures()
    stream.assert_no_errors()


def test_graphql(ctx):
    schema = schemathesis.graphql.from_url(ctx.graphql.apps.books().schema_url)
    stream = EventStream(schema, max_examples=5).execute()
    expected_order = [
        "Mutation.addAuthor",
        "Mutation.addBook",
        "Query.getAuthors",
        "Query.getBooks",
    ]
    for event, expected in zip(stream.find_all(events.ScenarioFinished), expected_order, strict=False):
        assert event.recorder.label == expected
        for case in event.recorder.cases.values():
            assert case.value.operation.label == expected


def test_interrupted_in_test(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    # Checks run within the test body.
    @schemathesis.check
    def interrupt_check(ctx, response, case):
        raise KeyboardInterrupt

    stream = EventStream(schema, checks=(interrupt_check,)).execute()
    interrupted = stream.find(events.Interrupted)
    assert interrupted is not None
    scenario_finished = _last_scenario(stream)
    assert scenario_finished is not None
    assert scenario_finished.recorder.cases
    assert scenario_finished.recorder.interactions


def _press_ctrl_c(stream):
    signal.raise_signal(signal.SIGINT)


def _stop_stream(stream):
    stream.stop()


# The run stops while the server handles a request, so its result arrives after the stop.
@pytest.mark.parametrize("stop", [_press_ctrl_c, _stop_stream], ids=["ctrl-c", "stop"])
@pytest.mark.parametrize("phase", [PhaseName.COVERAGE, PhaseName.FUZZING, PhaseName.STATEFUL_TESTING])
def test_interrupted_run_reports_every_received_request(ctx, phase, stop):
    app = ctx.openapi.make_flask_app(linked_users())
    received = []
    is_received = threading.Event()
    is_stopped = threading.Event()

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=None):
        received.append(flask.request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        is_received.set()
        is_stopped.wait(timeout=30)
        return "", 500

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(workers=2)
    schema.config.phases.update(phases=[phase.value])
    stream = from_schema(schema).execute()
    reported = []
    for event in stream:
        if isinstance(event, events.ScenarioStarted) and not is_stopped.is_set():
            assert is_received.wait(timeout=30)
            stop(stream)
            is_stopped.set()
        elif isinstance(event, events.ScenarioFinished):
            reported.extend(event.recorder.checks)
    assert event.stop_reason == StopReason.INTERRUPTED
    assert sorted(reported) == sorted(received)


# The stream is held until the worker exits, so nothing but the worker itself can end its work.
@pytest.mark.parametrize("phase", [PhaseName.COVERAGE, PhaseName.FUZZING])
def test_interrupt_in_hook_starts_no_more_operations(ctx, phase):
    api = ctx.openapi.apps.success_and_failure()

    @schemathesis.hook
    def before_call(context, case, kwargs):
        raise KeyboardInterrupt

    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=[phase.value])
    started = []
    for event in from_schema(schema).execute():
        if isinstance(event, events.ScenarioStarted):
            started.append(event.label)
            for thread in threading.enumerate():
                if thread.name.startswith("schemathesis_unit_tests"):
                    thread.join(timeout=30)
    assert event.stop_reason == StopReason.INTERRUPTED
    assert started == ["GET /api/failure"]


def test_interrupted_outside_test(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    # See GH-1325
    # Case generation hooks run outside the test body.
    @schemathesis.hook
    def before_generate_case(context, strategy):
        raise KeyboardInterrupt

    stream = EventStream(schema, phases=[PhaseName.FUZZING]).execute()
    try:
        interrupted = stream.find(events.Interrupted)
        assert interrupted is not None
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt should be handled")


def _raise_in_engine(stream):
    return [stream.generator.throw(KeyboardInterrupt), *stream]


# Python drops exceptions raised in `__del__` and in garbage collection callbacks.
def _raise_where_python_drops_it(stream):
    interrupt_during_finalization()
    return list(stream)


# Ctrl-C can land between phase events, outside the phase's own handling.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("interrupt", [_raise_in_engine, _raise_where_python_drops_it], ids=["raised", "dropped"])
@pytest.mark.parametrize(
    "phase",
    [PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.STATEFUL_TESTING],
    ids=["examples", "skipped", "stateful"],
)
@pytest.mark.parametrize(
    ("boundary", "expected"),
    [
        (events.PhaseStarted, [events.Interrupted, events.PhaseFinished, events.EngineFinished]),
        (events.PhaseFinished, [events.Interrupted, events.EngineFinished]),
    ],
    ids=["after-start", "after-finish"],
)
def test_interrupt_at_phase_boundary(ctx, phase, boundary, expected, interrupt):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=[PhaseName.EXAMPLES.value, PhaseName.STATEFUL_TESTING.value])
    stream = from_schema(schema).execute()
    for event in stream:
        if isinstance(event, boundary) and event.phase.name == phase:
            break
    remaining = interrupt(stream)
    assert [type(event) for event in remaining] == expected
    closing = [(event.phase.name, event.status) for event in remaining if isinstance(event, events.PhaseFinished)]
    assert closing == [(phase, Status.INTERRUPTED)] * expected.count(events.PhaseFinished)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("phase", [PhaseName.COVERAGE, PhaseName.STATEFUL_TESTING])
def test_interrupt_dropped_before_workers_start(ctx, phase):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=[phase.value])
    started = set()

    # Runs again when the stateful phase collects operations.
    @schema.hook
    def before_init_operation(context, operation):
        if phase in started:
            interrupt_during_finalization()

    remaining = []
    for event in from_schema(schema).execute():
        if isinstance(event, events.PhaseStarted):
            started.add(event.phase.name)
        elif isinstance(event, events.SuiteStarted) and phase == PhaseName.COVERAGE:
            interrupt_during_finalization()
        elif phase in started:
            remaining.append(event)
    assert len([event for event in remaining if isinstance(event, events.Interrupted)]) == 1
    assert remaining[-1].stop_reason == StopReason.INTERRUPTED
    assert [request for request in api.requests if request.path.startswith("/users")] == []


# Only the main thread may set signal handlers, so a run elsewhere leaves Ctrl-C handling alone.
def test_run_from_a_background_thread(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    finished = []
    thread = threading.Thread(
        target=lambda: finished.append(EventStream(schema, max_examples=1).execute().find(events.EngineFinished))
    )
    thread.start()
    thread.join(timeout=30)
    assert [event.stop_reason for event in finished] == [StopReason.COMPLETED]


@pytest.fixture(params=[1, 2], ids=["single-worker", "multi-worker"])
def worker_count(request):
    return request.param


@pytest.fixture
def engine(worker_count, swagger_20):
    swagger_20.config.update(workers=worker_count)
    return from_schema(swagger_20)


@pytest.fixture
def event_stream(engine):
    return engine.execute()


def test_stop_event_stream(event_stream):
    assert isinstance(next(event_stream), events.EngineStarted)
    event_stream.stop()
    assert isinstance(next(event_stream), events.EngineFinished)
    assert next(event_stream, None) is None


def test_stop_event_stream_immediately(event_stream):
    event_stream.stop()
    assert isinstance(next(event_stream), events.EngineStarted)
    assert isinstance(next(event_stream), events.EngineFinished)
    assert next(event_stream, None) is None


def test_stop_event_stream_has_stop_reason_interrupted(event_stream):
    assert isinstance(next(event_stream), events.EngineStarted)
    event_stream.stop()
    finished = next(event_stream)
    assert isinstance(finished, events.EngineFinished)
    assert finished.stop_reason == StopReason.INTERRUPTED


def test_stop_event_stream_after_setup(event_stream):
    for event in event_stream:
        if isinstance(event, events.PhaseFinished) and event.phase.name is PhaseName.SETUP:
            break
    event_stream.stop()
    remaining = list(event_stream)

    assert isinstance(remaining[-1], events.EngineFinished)
    assert [event for event in remaining if isinstance(event, events.ScenarioStarted)] == []


def test_finish_stops_the_event_stream(event_stream):
    assert isinstance(next(event_stream), events.EngineStarted)
    event = event_stream.finish()
    assert isinstance(event, events.EngineFinished)
    assert next(event_stream, None) is None


def _stream_until_scenario_started(schema):
    stream = from_schema(schema).execute()
    for event in stream:
        if isinstance(event, events.ScenarioStarted):
            return stream
    raise AssertionError("No scenario was started")


def test_abandoned_event_stream_stops_workers(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=["fuzzing"])
    stream = _stream_until_scenario_started(schema)

    stream.generator.close()

    assert stream.stop_event.is_set()


def test_interrupt_during_shutdown_of_abandoned_event_stream_is_ignored(ctx):
    # Ctrl-C arriving while abandoned workers wind down must not resume the closed generator.
    api = ctx.openapi.apps.slow()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=["fuzzing"])
    stream = _stream_until_scenario_started(schema)
    # Wait for a request to be in flight - the 0.5s the app sleeps is the window the interrupt has to land in.
    deadline = time.monotonic() + 10
    while not any(request.path == "/api/slow" for request in api.requests):
        assert time.monotonic() < deadline, "The app received no requests"
        time.sleep(0.001)

    interrupt = threading.Timer(0.1, _thread.interrupt_main)
    interrupt.start()
    try:
        stream.generator.close()
    except KeyboardInterrupt:
        pass
    finally:
        interrupt.cancel()

    assert stream.stop_event.is_set()


@pytest.mark.parametrize(
    ("start", "scenario_started"),
    [
        (lambda engine: engine.execute(), events.ScenarioStarted),
        (lambda engine: engine.fuzz(), events.FuzzScenarioStarted),
    ],
    ids=["fuzzing-phase", "continuous-fuzzing"],
)
def test_event_stream_closed_on_its_own_worker(ctx, start, scenario_started):
    # A dropped stream may be finalized on one of its worker threads, which cannot wait for itself to exit.
    abandoned = threading.Event()
    closed = threading.Event()
    errors = []

    @schemathesis.check
    def close_stream(ctx, response, case):
        if closed.is_set():
            return
        abandoned.wait(timeout=30)
        try:
            stream.generator.close()
        except Exception as exc:
            errors.append(exc)
        closed.set()

    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.update(phases=["fuzzing"])
    schema.config.checks.update(included_check_names=["close_stream"])
    stream = start(from_schema(schema))
    for event in stream:
        if isinstance(event, scenario_started):
            break
    abandoned.set()

    assert closed.wait(timeout=30)
    assert errors == []
    assert stream.stop_event.is_set()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/foo}/", "Malformed path template: `/foo}/`"),
        ("/{.format}/", "Path parameter '.format' is not defined"),
    ],
)
def test_malformed_path_template(ctx, path, expected):
    schema = ctx.openapi.load_schema({path: {"get": {}}})
    stream = EventStream(schema).execute()
    stream.assert_after_execution_status(Status.ERROR)
    assert str(stream.find(events.NonFatalError).value) == expected


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ([{"name": "key", "in": "query", "required": True, "schema": {"type": "integer"}}], Status.SUCCESS),
        ([], Status.SKIP),
    ],
)
def test_explicit_header_negative(ctx, parameters, expected):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "get": {
                    "parameters": parameters,
                    "security": [{"basicAuth": []}],
                    "responses": {"200": {"description": ""}},
                }
            }
        },
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )
    schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(schema, headers={"Authorization": "TEST"}, max_examples=1).execute()

    stream.assert_no_errors()
    stream.assert_after_execution_status(expected)


def test_skip_non_negated_headers(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("header", "If-Modified-Since", {"type": "string"}, required=None)
                    ],
                    "responses": {"200": {"description": ""}},
                }
            }
        }
    )
    schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    stream = EventStream(schema, max_examples=1).execute()
    stream.assert_no_errors()
    stream.assert_after_execution_status(Status.SKIP)


STATEFUL_KWARGS = {
    "max_examples": 1,
    "max_steps": 2,
}


def test_stateful_all_generation_modes(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    mode = GenerationMode.NEGATIVE
    schema.config.generation.update(modes=[mode])
    stream = EventStream(schema, phases=[PhaseName.STATEFUL_TESTING], **STATEFUL_KWARGS).execute()
    cases = _all_scenario_cases(stream)
    assert len(cases) > 0
    for case in cases:
        assert case.value.meta.generation.mode == mode


def test_stateful_seed(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    requests = []
    for _ in range(3):
        stream = EventStream(
            schema,
            phases=[PhaseName.STATEFUL_TESTING],
            seed=42,
            modes=[GenerationMode.POSITIVE],
            **STATEFUL_KWARGS,
        ).execute()
        current = []
        for interaction in stream.find_all_interactions():
            if interaction.request.method != "POST":
                continue
            data = {key: getattr(interaction.request, key) for key in Request.__slots__}
            del data["headers"][SCHEMATHESIS_TEST_CASE_HEADER]
            current.append(data)
            break
        requests.append(current)
    assert requests[0][0] == requests[1][0] == requests[2][0]


def _fuzzed_queries_per_path(ctx, seed):
    api = ctx.openapi.apps.identical_query_parameters()
    schema = schemathesis.openapi.from_url(api.schema_url)
    EventStream(schema, phases=[PhaseName.FUZZING], seed=seed, max_examples=10).execute()
    queries = {}
    for request in _api_requests(api):
        queries.setdefault(request.path, []).append(request.query)
    return queries


def test_fuzzing_seeds_operations_with_identical_parameters_differently(ctx):
    queries = _fuzzed_queries_per_path(ctx, seed=42)
    assert queries["/api/twin_a"] != queries["/api/twin_b"]


def test_fuzzing_seed_reproduces_per_operation_inputs(ctx):
    assert _fuzzed_queries_per_path(ctx, seed=42) == _fuzzed_queries_per_path(ctx, seed=42)


def test_stateful_auth_and_override(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema,
        phases=[PhaseName.STATEFUL_TESTING],
        auth=("admin", "password"),
        parameters={"user_id": "42"},
        max_examples=10,
        max_steps=2,
        seed=1,
    ).execute()
    interactions = stream.find_all_interactions()
    assert len(interactions) > 0
    assert {tuple(i.request.headers["Authorization"]) for i in interactions} == {("Basic YWRtaW46cGFzc3dvcmQ=",)}
    user_requests = [
        i.request for i in interactions if "/users/" in i.request.uri and i.request.method in ("GET", "PATCH")
    ]
    assert len(user_requests) > 0
    for request in user_requests:
        assert "/users/42" in request.uri


def test_generation_config_in_explicit_examples(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/what": {
                "post": {
                    "parameters": [
                        {
                            "name": "X-VO-Api-Id",
                            "in": "header",
                            "required": True,
                            "type": "string",
                            # An empty value would satisfy any character set.
                            "minLength": 1,
                        },
                        ctx.openapi.parameter(
                            "body",
                            "body",
                            {
                                "properties": {
                                    "type": {
                                        "example": "email",
                                        "type": "string",
                                    },
                                },
                                "type": "object",
                            },
                        ),
                    ],
                    "responses": {"200": {"description": "Ok"}},
                }
            },
        },
        version="2.0",
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    schema.config.generation.update(
        with_security_parameters=False,
        exclude_header_characters="".join({chr(i) for i in range(256)} - {"a"}),
    )
    stream = EventStream(schema, max_examples=10).execute()
    assert [dict(case.value.headers) for case in _scenario_cases(stream)] == [{"X-VO-Api-Id": "a"}]


def test_missing_deserializer_warnings_collected(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "integer"}}},
                            description="Success",
                            media_type="application/msgpack",
                        )
                    }
                }
            }
        }
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(schema, max_examples=1).execute()

    warning_event = stream.find(events.SetupWarnings)
    assert warning_event is not None
    assert len(warning_event.warnings) == 1
    warning = warning_event.warnings[0]
    assert warning.kind == SchemathesisWarning.MISSING_DESERIALIZER
    assert warning.operation_label == "GET /users"
    assert warning.status_code == "200"
    assert warning.content_type == "application/msgpack"


def test_no_warnings_for_json(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "integer"}}}, description="Success"
                        )
                    }
                }
            }
        }
    )
    schema.config.update(base_url=f"{api.base_url}/api")
    stream = EventStream(schema, max_examples=1).execute()

    warning_event = stream.find(events.SetupWarnings)
    assert warning_event is None


def test_stateful_phase_missing_deserializer_warnings(ctx):
    api = ctx.openapi.apps.success()
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}, required=None
                    ),
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/msgpack": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "integer"}}}
                                }
                            },
                            "links": {
                                "GetUser": {
                                    "operationId": "getUser",
                                    "parameters": {"userId": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/users/{userId}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                            },
                            description="Success",
                            media_type="application/msgpack",
                        )
                    },
                }
            },
        }
    )

    schema.config.update(base_url=f"{api.base_url}/api")

    stream = EventStream(schema, phases=[PhaseName.STATEFUL_TESTING], **STATEFUL_KWARGS).execute()

    warning_event = stream.find(events.SetupWarnings)
    assert warning_event is not None

    warning_messages = {(w.operation_label, w.status_code, w.content_type) for w in warning_event.warnings}
    assert ("POST /users", "201", "application/msgpack") in warning_messages
    assert ("GET /users/{userId}", "200", "application/msgpack") in warning_messages


def _coverage_passes(stream) -> list[set[str]]:
    """Operations tested in each coverage pass."""
    # Passes that generate nothing do not count: sending the held back oversized strings, or one the deadline cut short.
    passes: list[set[str]] = []
    for event in stream.events:
        if isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.COVERAGE:
            passes.append(set())
        elif isinstance(event, events.ScenarioFinished) and event.phase == PhaseName.COVERAGE:
            scenarios = {coverage_scenario(node.value) for node in event.recorder.cases.values()}
            if scenarios - {CoverageScenario.OVERSIZED_STRING}:
                passes[-1].add(event.label)
    return [labels for labels in passes if labels]


def test_max_time_keeps_coverage_single_pass_when_the_pass_used_its_own_feedback(ctx):
    api = ctx.openapi.apps.planted_bug()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=5, max_examples=100_000, phases=[PhaseName.COVERAGE]).execute()

    assert len(_coverage_passes(stream)) == 1


def test_max_time_keeps_coverage_single_pass_without_feedback(ctx):
    # Nothing was learned, so the pass is not repeated within the cycle.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=5, max_examples=100_000, phases=[PhaseName.COVERAGE]).execute()

    assert len(_coverage_passes(stream)) == 1


def test_max_time_coverage_rerun_is_bounded_and_scoped_to_taught_operations(ctx):
    # `POST /users` never stops teaching; an operation that taught nothing would regenerate identical cases.
    schema = ctx.openapi.load_app_schema(error_feedback.endlessly_novel_feedback())
    stream = EventStream(schema, max_time=60, max_examples=1, phases=[PhaseName.COVERAGE]).execute()

    assert _coverage_passes(stream) == [{"POST /users", "GET /health"}, *[{"POST /users"}] * 3]


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        ((not_a_server_error,), {"Server error"}),
        # The rejections that reveal the constraints are failures too.
        ((not_a_server_error, positive_data_acceptance), {"Schema-valid request rejected", "Server error"}),
    ],
    ids=["passing-rejections", "failing-rejections"],
)
@pytest.mark.parametrize("factory", [error_feedback.planted_bug, error_feedback.two_stage_planted_bug])
def test_coverage_reaches_what_its_own_responses_unlocked(ctx, factory, checks, expected):
    # The planted 500 sits behind constraints that only the parsed 400 bodies reveal.
    schema = ctx.openapi.load_app_schema(factory())
    stream = EventStream(schema, checks=checks, phases=[PhaseName.COVERAGE]).execute()

    scenario = stream.find(events.ScenarioFinished, status=Status.FAILURE)
    checks_ran = itertools.chain.from_iterable(scenario.recorder.checks.values())
    assert {check.failure_info.failure.title for check in checks_ran if check.failure_info} == expected


def test_coverage_reports_a_rejection_that_later_cases_recovered_from(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}
                    ),
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        body = flask.request.get_json(silent=True)
        if isinstance(body, dict) and not body.get("name"):
            return flask.jsonify({"messages": ["name - must not be blank"]}), 400
        return "", 200

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(schema, checks=(positive_data_acceptance,), phases=[PhaseName.COVERAGE]).execute()

    scenario = stream.find(events.ScenarioFinished)
    assert scenario.status == Status.FAILURE
    statuses = [interaction.response.status_code for interaction in scenario.recorder.interactions.values()]
    assert statuses[:2] == [400, 200]


def test_coverage_stops_at_a_failure_when_feedback_cannot_change_generation(ctx):
    # The first response shows that the operation needs auth, which changes no generated value.
    @schemathesis.check
    def failing_check(ctx, response, case):
        raise AssertionError("Failed")

    api = ctx.openapi.apps.under_declared_security()
    config = SchemathesisConfig.from_dict({"auth": {"openapi": {"BearerAuth": {"bearer": "real-token"}}}})
    schema = schemathesis.openapi.from_url(api.schema_url, config=config)
    stream = EventStream(schema, checks=(failing_check,), phases=[PhaseName.COVERAGE]).execute()

    scenario = stream.find(events.ScenarioFinished)
    assert schema["/protected"]["GET"].label in schema._inferred_security
    assert len(scenario.recorder.checks) == 1


def test_coverage_neither_repeats_nor_loses_requests_when_feedback_changes_nothing(ctx):
    def sent_requests(messages):
        item = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
        app = ctx.openapi.make_flask_app(
            {
                "/items": {
                    "post": {
                        "requestBody": ctx.openapi.request_body({"type": "boolean"}),
                        "responses": {"201": ctx.openapi.response(item)},
                    }
                },
                "/items/{item_id}": {
                    "put": {
                        "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                        "requestBody": ctx.openapi.request_body({"type": "integer", "minimum": -1, "maximum": 3}),
                        "responses": {"200": {"description": "OK"}},
                    }
                },
            }
        )
        ids = itertools.count(100)

        @app.route("/items", methods=["POST"])
        def create():
            return flask.jsonify({"id": next(ids)}), 201

        @app.route("/items/<item_id>", methods=["PUT"])
        def update(item_id):
            return flask.jsonify({"messages": messages}), 400

        stream = EventStream(ctx.openapi.load_app_schema(app), phases=[PhaseName.COVERAGE]).execute()
        scenario = stream.find(events.ScenarioFinished, label="PUT /items/{item_id}")
        return [
            (request.method, urlsplit(request.uri).path, request.body, request.headers.get("Content-Type"))
            for request in (interaction.request for interaction in scenario.recorder.interactions.values())
        ]

    sent = sent_requests(["absent - must not be blank"])
    assert sent == sent_requests([])
    # `-1` and `-2` have the same hash.
    assert {b"-1", b"-2"} <= {body for _, _, body, _ in sent}


def test_max_time_runs_coverage_cases_generated_before_the_slice_ran_out(ctx):
    # Generating one slow case uses up the operation's share; the cases before it are already sent.
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    generated = []

    def map_case(context, case):
        if case.meta.phase.name == TestPhase.COVERAGE:
            generated.append(case.id)
            if len(generated) == 5:
                # Fuzzing holds back half the run, so this outlasts the share and leaves the rest for the requests.
                time.sleep(3.2)
        return case

    schema.hook("map_case")(map_case)
    stream = EventStream(
        schema, max_time=6, max_examples=100_000, phases=[PhaseName.COVERAGE, PhaseName.FUZZING]
    ).execute()
    finished = stream.find(events.ScenarioFinished, phase=PhaseName.COVERAGE)

    # On a slow machine the share runs out before the slow case, so compare against what was generated.
    assert list(finished.recorder.cases) == generated[:-1]


def test_max_time_skips_coverage_rerun_for_feedback_that_cannot_change_generation(ctx):
    # Learning that an operation needs auth teaches generation nothing, so no scoped repeat follows.
    api = ctx.openapi.apps.under_declared_security()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=5, max_examples=100_000, phases=[PhaseName.COVERAGE]).execute()

    assert len(_coverage_passes(stream)) == 1


def test_max_time_skips_coverage_rerun_when_feedback_predates_the_pass(ctx):
    # The examples phase already taught the parsers, so no scoped repeat follows the two full passes.
    schema = ctx.openapi.load_app_schema(error_feedback.planted_bug_taught_by_examples())
    stream = EventStream(
        schema,
        max_time=5,
        max_examples=100_000,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE],
    ).execute()

    assert len(_coverage_passes(stream)) == 1


def test_max_time_skips_coverage_rerun_for_operations_that_coverage_leaves_out(ctx):
    config = SchemathesisConfig.from_dict(
        {"operations": [{"include-name": "POST /users", "phases": {"coverage": {"enabled": False}}}]}
    )
    schema = ctx.openapi.load_app_schema(error_feedback.planted_bug_taught_by_examples(), config=config)
    stream = EventStream(schema, max_time=60, max_examples=1, phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE]).execute()

    assert len(stream.find_all(events.SuiteStarted, phase=PhaseName.COVERAGE)) == 1


def _fuzzing_cycle_cases(stream) -> list[set[str]]:
    cycles: list[set[str]] = []
    for event in stream.events:
        if isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.FUZZING:
            cycles.append(set())
        elif isinstance(event, events.ScenarioFinished) and event.phase == PhaseName.FUZZING:
            cycles[-1].update(
                str((case.value.path_parameters, case.value.query, case.value.body))
                for case in event.recorder.cases.values()
            )
    assert len(cycles) > 1, len(cycles)
    return cycles


def _cases_per_fuzzing_cycle(api, seed):
    schema = schemathesis.openapi.from_url(api.schema_url)
    return _fuzzing_cycle_cases(
        EventStream(schema, max_time=60, max_examples=20, seed=seed, phases=[PhaseName.FUZZING]).execute()
    )


def test_max_time_cycles_do_not_repeat_the_same_cases(ctx, run_clock):
    # Repeating a phase is only worth the time if each cycle explores somewhere the last one did not.
    run_clock.advance_on_responses(seconds=1)
    cycles = _cases_per_fuzzing_cycle(ctx.openapi.apps.path_variable(), seed=1)

    assert cycles[1] - cycles[0], "cycle 2 generated nothing cycle 1 had not"


def test_max_time_cycles_differ_between_consecutive_seeds(ctx, run_clock):
    api = ctx.openapi.apps.path_variable()
    run_clock.advance_on_responses(seconds=1)

    assert _cases_per_fuzzing_cycle(api, seed=1)[1] != _cases_per_fuzzing_cycle(api, seed=2)[0]


def _keyed_items_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{key}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "key", {"type": "string", "minLength": 1})],
                }
            }
        }
    )
    return app


@pytest.mark.parametrize(
    ("database", "unique_inputs"),
    [(False, False), (True, False), (False, True)],
    ids=["database-off", "database-on", "unique-inputs"],
)
def test_max_time_cycles_keep_exploring_an_operation_that_failed(ctx, run_clock, tmp_path, database, unique_inputs):
    # Each cycle restarts generation, which begins with the input that already failed.
    app = _keyed_items_app(ctx)

    @app.route("/items/<key>")
    def items(key):
        return "", 500

    schema = ctx.openapi.load_app_schema(app)
    # A derandomized run, as under the CI profile, ignores the database.
    schema.config.generation.update(
        database=str(tmp_path) if database else "none", deterministic=False, unique_inputs=unique_inputs
    )
    run_clock.advance_on_responses(seconds=1)
    cycles = _fuzzing_cycle_cases(
        EventStream(schema, max_time=60, max_examples=20, seed=1, phases=[PhaseName.FUZZING]).execute()
    )

    assert cycles[1] - cycles[0], f"cycle 2 sent nothing new: {cycles[1]}"


def _keyed_items_app_recording_runs(ctx):
    # Fails on keys longer than one character; `X-Run` tells which of the two runs sent the request.
    app = _keyed_items_app(ctx)
    runs: list[list[str]] = [[], []]

    @app.route("/items/<key>")
    def items(key):
        # A run ends at its deadline without waiting for its last response, which may land after the next run starts.
        runs[int(flask.request.headers["X-Run"])].append(key)
        return "", 500 if len(key) > 1 else 200

    return app, runs


def test_explicit_seed_repeats_requests_after_a_failure(ctx, app_runner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app, runs = _keyed_items_app_recording_runs(ctx)

    url = app_runner.openapi_url(app)
    for index in range(2):
        schema = schemathesis.openapi.from_url(url)
        runner = EventStream(
            schema,
            max_examples=20,
            seed=1,
            deterministic=False,
            phases=[PhaseName.FUZZING],
            headers={"X-Run": str(index)},
        )
        # The default example database, as in a plain run
        schema.config.generation.database = None
        runner.execute()

    assert runs[0] == runs[1]


def test_max_time_cycles_keep_the_stored_failure_for_the_next_run(ctx, app_runner, run_clock, tmp_path):
    # Later cycles move past a known failure; replaying it there without failing would delete it from the database.
    app, runs = _keyed_items_app_recording_runs(ctx)
    run_clock.advance_on_responses(seconds=1)

    url = app_runner.openapi_url(app)
    for index in range(2):
        schema = schemathesis.openapi.from_url(url)
        # A derandomized run, as under the CI profile, ignores the database.
        schema.config.generation.update(database=str(tmp_path), deterministic=False)
        EventStream(
            schema,
            max_time=60,
            max_examples=20,
            seed=1,
            phases=[PhaseName.FUZZING],
            headers={"X-Run": str(index)},
        ).execute()

    # A slow run 1 may reach its deadline before shrinking the failure to the minimal key.
    assert runs[1][0] in {key for key in runs[0] if len(key) > 1}


def test_max_time_stops_cycling_when_a_cycle_runs_nothing(ctx):
    # Repeating a cycle that executes no scenario burns the budget emitting skips.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=2, max_examples=5, phases=[PhaseName.EXAMPLES]).execute()
    starts = stream.find_all(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.COVERAGE)

    assert len(starts) <= 1, len(starts)


def test_max_time_stops_reserving_for_a_phase_that_only_skips(ctx):
    # Holding budget back for a phase that never runs halves what fuzzing gets on every cycle.
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema, max_time=2, max_examples=100_000, phases=[PhaseName.FUZZING, PhaseName.STATEFUL_TESTING]
    ).execute()
    stateful = [
        event for event in stream.find_all(events.PhaseFinished) if event.phase.name == PhaseName.STATEFUL_TESTING
    ]

    assert [event.status for event in stateful].count(Status.SKIP) <= 1, len(stateful)


def test_max_time_keeps_results_that_landed_as_the_budget_ran_out(ctx, run_clock):
    # Workers finish moments apart; the one that lands after the deadline is still work that happened.
    app = ctx.openapi.make_flask_app(
        {
            "/first": {"get": {}},
            "/second": {"get": {}},
        }
    )

    @app.route("/first")
    def first():
        return "", 200

    @app.route("/second")
    def second():
        return "", 500

    both_arrived = threading.Barrier(2)

    @schemathesis.check
    def slow_check(ctx, response, case):
        # The clock moves only once both responses arrived.
        both_arrived.wait(timeout=30)
        run_clock.advance(30)
        assert response.status_code < 500

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema, checks=(slow_check,), max_time=30, max_examples=1, workers=2, phases=[PhaseName.FUZZING]
    ).execute()

    assert {(event.label, event.status) for event in stream.find_all(events.ScenarioFinished)} == {
        ("GET /first", Status.SUCCESS),
        ("GET /second", Status.FAILURE),
    }


def test_max_time_stops_generating_once_the_budget_is_gone(ctx):
    # Enumerating an operation the run can no longer test costs the same time as testing it.
    app = ctx.openapi.make_flask_app(
        {
            "/wide": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "kind", {"enum": [f"v{index}" for index in range(12000)]})
                    ],
                }
            }
        }
    )

    @app.route("/wide")
    def wide():
        return "", 200

    schema = ctx.openapi.load_app_schema(app)
    started = time.monotonic()
    EventStream(schema, max_time=1, max_examples=1, phases=[PhaseName.COVERAGE]).execute()

    assert time.monotonic() - started < 5.0


def test_max_failures_counts_a_repeated_failure_once(ctx):
    # Every cycle re-finds the same failure; only new ones may spend the limit.
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(schema, max_time=2, max_examples=5, max_failures=3, phases=[PhaseName.FUZZING]).execute()

    assert stream.finished.stop_reason == StopReason.MAX_TIME


def test_user_interrupt_after_the_deadline_is_not_a_clean_finish(ctx, run_clock):
    # Ctrl-C and a spent budget both stop the run; only the budget is a planned finish.
    @schemathesis.check
    def interrupt_after_the_deadline(ctx, response, case):
        run_clock.advance(30)
        raise KeyboardInterrupt

    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema,
        checks=[interrupt_after_the_deadline],
        max_time=30,
        max_examples=5,
        phases=[PhaseName.FUZZING],
    ).execute()

    assert stream.finished.stop_reason == StopReason.INTERRUPTED


INFERRABLE_LINK_PATHS = {
    "/users": {
        "post": {
            "responses": {
                "201": {
                    "description": "OK",
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"id": {"type": "integer"}}}}
                    },
                }
            }
        }
    },
    "/users/{userId}": {
        "get": {
            "parameters": [
                {"name": "userId", "in": "path", "required": True, "schema": {"type": "integer"}},
                {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}},
            ],
            "responses": {"200": {"description": "OK"}},
        }
    },
}


def _fuzz_and_run_stateful(schema, **kwargs):
    return EventStream(
        schema,
        modes=[GenerationMode.POSITIVE],
        phases=[PhaseName.FUZZING, PhaseName.STATEFUL_TESTING],
        **kwargs,
    ).execute()


def test_max_time_reserves_for_stateful_when_links_are_only_inferred(ctx):
    # Inference runs when the phase starts, too late for the phases ahead of it to hold time back.
    app = ctx.openapi.make_flask_app(INFERRABLE_LINK_PATHS)

    @app.route("/users", methods=["POST"])
    def create_user():
        return flask.jsonify({"id": 1}), 201

    @app.route("/users/<user_id>")
    def get_user(user_id):
        return flask.jsonify({"id": user_id})

    schema = ctx.openapi.load_app_schema(app)
    stream = _fuzz_and_run_stateful(schema, max_time=3, max_examples=100_000)

    assert [event for event in stream.find_all(events.ScenarioFinished) if event.phase == PhaseName.STATEFUL_TESTING]


@pytest.mark.parametrize(
    ("algorithms", "expected"),
    [(["location-headers", "dependency-analysis"], 1), (["location-headers"], 1), (["dependency-analysis"], 0)],
    ids=["default", "location-headers", "dependency-analysis"],
)
def test_links_inferred_from_location_headers(ctx, algorithms, expected):
    # The `Location` header of a created resource is the only hint that these two operations chain.
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/users/{userId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                }
            },
        }
    )

    @app.route("/users", methods=["POST"])
    def create_user():
        return "", 201, {"Location": "/users/1"}

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return flask.jsonify({"id": user_id})

    config = SchemathesisConfig.from_dict({"phases": {"stateful": {"inference": {"algorithms": algorithms}}}})
    schema = ctx.openapi.load_app_schema(app, config=config)
    stream = _fuzz_and_run_stateful(schema, max_examples=5)
    started = stream.find(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)

    assert started.payload.inferred_transitions == expected


def test_stateful_learns_links_from_its_own_location_headers(ctx):
    # Only a stateful step reaches an existing user, so only stateful responses contain the child `Location`.
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "integer"}},
                                "required": ["id"],
                            },
                            description="Created",
                        )
                    }
                }
            },
            "/users/{userId}/children": {
                "post": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"201": {"description": "Created"}, "404": {"description": "Not found"}},
                }
            },
            "/children/{child_ref}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "child_ref", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    users = []
    children = []
    served = []

    @app.route("/users", methods=["POST"])
    def create_user():
        users.append(len(users) + 1000)
        return flask.jsonify({"id": users[-1]}), 201

    @app.route("/users/<int:user_id>/children", methods=["POST"])
    def create_child(user_id):
        if user_id not in users:
            return flask.jsonify({}), 404
        children.append(f"c{len(children)}")
        return "", 201, {"Location": f"/children/{children[-1]}"}

    @app.route("/children/<child_ref>")
    def get_child(child_ref):
        if child_ref not in children:
            return flask.jsonify({}), 404
        served.append(child_ref)
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    # Links appear only in a later pass; a generous budget fits slow runners and the run stops once they are used.
    stream = EventStream(
        schema, max_time=60, max_examples=10, modes=[GenerationMode.POSITIVE], phases=[PhaseName.STATEFUL_TESTING]
    ).schema.execute()
    learned = False
    for event in stream:
        if isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.STATEFUL_TESTING:
            learned = learned or event.payload.inferred_transitions > 0
        if learned and served:
            stream.stop()

    assert (learned, bool(served)) == (True, True)


TEAM_ID = 982451653


@pytest.mark.parametrize(
    ("body", "status_code", "content_type", "expected"),
    [
        ('{"results": [{"url": "{host}teams/982451653"}]}', 200, "application/json", True),
        ('{"url": "/teams/982451653"}', 200, "application/json", True),
        (json.dumps({f"field{i}": f"/teams/{TEAM_ID}" for i in range(25)}), 200, "application/json", True),
        ('{"url": "http://example.com/teams/982451653"}', 200, "application/json", False),
        ('{"a}b": "/teams/982451653"}', 200, "application/json", False),
        ('{"url": "/teams/982451653"}', 404, "application/json", False),
        ('{"url": "/teams/982451653"', 200, "application/json", False),
        ('{"url": "/teams/982451653"}', 200, "application.json", False),
        ('{"next": "http://[", "url": "/teams/982451653"}', 200, "application/json", True),
    ],
    ids=[
        "absolute-same-origin",
        "root-relative",
        "many-urls",
        "other-origin",
        "key-closes-expression",
        "error-status",
        "invalid-json",
        "malformed-content-type",
        "invalid-url-next-to-link",
    ],
)
def test_links_inferred_from_urls_in_response_bodies(ctx, body, status_code, content_type, expected):
    # Hyperlinked APIs (e.g. DRF) expose identifiers only inside URLs in the body.
    app = ctx.openapi.make_flask_app(
        {
            "/teams": {"get": {"responses": {"default": {"description": "OK"}}}},
            "/teams/{pk}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "pk", {"type": "integer"})],
                }
            },
        }
    )
    fetched = []

    @app.route("/teams")
    def list_teams():
        content = body.replace("{host}", flask.request.host_url)
        return flask.Response(content, status=status_code, headers={"Content-Type": content_type})

    @app.route("/teams/<int:pk>")
    def get_team(pk):
        fetched.append(pk)
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    stream = _fuzz_and_run_stateful(schema, max_examples=5)
    started = stream.find(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)

    assert (started.payload.inferred_transitions > 0, TEAM_ID in fetched, stream.find_all(events.NonFatalError)) == (
        expected,
        expected,
        [],
    )


def test_links_inferred_from_urls_in_response_bodies_after_empty_pages(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/teams": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "page", {"type": "integer"})],
                }
            },
            "/teams/{pk}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "pk", {"type": "integer"})],
                }
            },
        }
    )
    calls = []
    fetched = []

    @app.route("/teams")
    def list_teams():
        calls.append(flask.request.args.get("page"))
        if len(calls) <= 20:
            return flask.jsonify({"results": []})
        return flask.jsonify({"results": [{"url": f"/teams/{TEAM_ID}"}]})

    @app.route("/teams/<int:pk>")
    def get_team(pk):
        fetched.append(pk)
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    # More than 10 examples because the operation must respond more than 20 times.
    stream = _fuzz_and_run_stateful(schema, max_examples=25)
    started = stream.find(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)

    assert (started.payload.inferred_transitions > 0, TEAM_ID in fetched) == (True, True)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Location": f"/teams/{TEAM_ID}"}, {}),
        ({}, {"url": f"/teams/{TEAM_ID}"}),
    ],
    ids=["location-header", "body-url"],
)
def test_links_inferred_for_path_parameters_with_non_identifier_names(ctx, headers, body):
    app = ctx.openapi.make_flask_app(
        {
            "/teams": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/teams/{team-id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "team-id", {"type": "integer"})],
                }
            },
        }
    )
    fetched = []

    @app.route("/teams", methods=["POST"])
    def create_team():
        return flask.jsonify(body), 201, headers

    @app.route("/teams/<int:team_id>")
    def get_team(team_id):
        fetched.append(team_id)
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    stream = _fuzz_and_run_stateful(schema, max_examples=5)
    started = stream.find(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)

    assert (started.payload.inferred_transitions > 0, TEAM_ID in fetched, stream.find_all(events.FatalError)) == (
        True,
        True,
        [],
    )


def test_inferred_link_is_followed_when_path_parameter_name_contains_dots(ctx):
    user = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": ctx.openapi.response({"$ref": "#/components/schemas/User"})}}},
            "/users/{user.user_id}": {
                "get": {"parameters": [ctx.openapi.parameter("path", "user.user_id", {"type": "string"})]}
            },
        },
        components={"schemas": {"User": user}},
    )
    fetched = []

    @app.route("/users", methods=["POST"])
    def create_user():
        return flask.jsonify({"id": "created-user"}), 201

    @app.route("/users/<user_id>")
    def get_user(user_id):
        fetched.append(user_id)
        return flask.jsonify({})

    stream = EventStream(
        ctx.openapi.load_app_schema(app),
        max_examples=5,
        modes=[GenerationMode.POSITIVE],
        phases=[PhaseName.STATEFUL_TESTING],
    ).execute()

    assert (stream.find_all(events.NonFatalError), "created-user" in fetched) == ([], True)


def _users_app_without_links(ctx, created_headers):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/users/{userId}": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("path", "userId", {"type": "integer"}),
                        ctx.openapi.parameter("query", "q", {"type": "string"}),
                    ],
                }
            },
        }
    )

    @app.route("/users", methods=["POST"])
    def create_user():
        return "", 201, created_headers

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return flask.jsonify({"id": user_id})

    return app


def test_max_time_reserves_for_stateful_while_links_may_still_appear(ctx):
    # Runtime-inferred links only show up once fuzzing has run, so the share has to be held before that.
    app = _users_app_without_links(ctx, {"Location": "/users/1"})

    schema = ctx.openapi.load_app_schema(app)
    stream = _fuzz_and_run_stateful(schema, max_time=3, max_examples=100_000)

    assert [event for event in stream.find_all(events.ScenarioFinished) if event.phase == PhaseName.STATEFUL_TESTING]


def test_max_time_stops_reserving_once_stateful_proves_idle(ctx):
    # No link ever surfaces, so after one pass the share held for stateful is dead weight.
    app = _users_app_without_links(ctx, {})

    schema = ctx.openapi.load_app_schema(app)
    stream = _fuzz_and_run_stateful(
        schema,
        max_time=3,
        # More examples than fit in the time limit, so the clock ends the run.
        max_examples=100_000,
    )
    stateful = stream.find_all(events.PhaseStarted, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING)

    assert len(stateful) == 1, len(stateful)


def test_max_time_stateful_suite_with_no_time_left_is_not_a_pass(ctx, run_clock):
    # A retry that starts with the budget already gone issues no request, so it proves nothing.
    app = ctx.openapi.make_flask_app(linked_users())
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return "", 500

    @schemathesis.check
    def slow_check(ctx, response, case):
        if response.status_code == 500:
            # Outlasts the budget, so the retry the failure schedules starts with nothing left to spend.
            run_clock.advance(30)
            raise AssertionError("Server error")

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema,
        checks=(slow_check,),
        max_time=30,
        max_examples=100_000,
        modes=[GenerationMode.POSITIVE],
        phases=[PhaseName.STATEFUL_TESTING],
    ).execute()

    assert [event.status for event in stream.find_all(events.SuiteFinished)] == [Status.FAILURE, Status.SKIP]


def test_stateful_does_not_restart_suites_on_failures_from_earlier_turns(ctx, run_clock):
    app = ctx.openapi.make_flask_app(linked_users())
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return "", 500

    schema = ctx.openapi.load_app_schema(app)
    run_clock.advance_on_responses(seconds=1)
    stream = EventStream(
        schema,
        checks=(not_a_server_error,),
        max_time=60,
        max_examples=10,
        modes=[GenerationMode.POSITIVE],
        phases=[PhaseName.STATEFUL_TESTING],
    ).execute()
    statuses = [event.status for event in stream.find_all(events.SuiteFinished, phase=PhaseName.STATEFUL_TESTING)]

    assert statuses[0] == Status.FAILURE
    assert len(statuses) > 2, statuses
    assert Status.FAILURE not in statuses[1:], statuses


# Each planted 500 sits behind a value only a listing response contains, so generation cannot invent it.
@pytest.mark.parametrize(
    "factory",
    [
        basic.collection_with_planted_bug,
        basic.undocumented_collection_with_planted_bug,
        basic.vocabulary_path_with_planted_bug,
    ],
    ids=["id-only-the-listing-returns", "undocumented-collection", "vocabulary-path-parameter"],
)
def test_planted_bug_behind_a_value_only_the_listing_returns(ctx, factory):
    schema = ctx.openapi.load_app_schema(factory())
    stream = EventStream(
        schema,
        max_time=6,
        # More examples than fit in the time limit, so only the planted failure or the clock ends the run.
        max_examples=100_000,
        max_failures=1,
        checks=(not_a_server_error,),
        phases=[PhaseName.FUZZING],
    ).execute()

    assert stream.find(events.ScenarioFinished, status=Status.FAILURE) is not None


def test_operation_that_hung_in_earlier_phases_gets_a_shorter_timeout(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/hang": {
                "get": {
                    "parameters": [
                        {"name": "q", "in": "query", "required": True, "schema": {"type": "integer"}, "example": 1}
                    ],
                }
            }
        }
    )

    @app.route("/hang")
    def hang():
        time.sleep(2)
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema,
        max_examples=1,
        request_timeout=1.4,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.FUZZING],
    ).execute()

    assert [(event.phase, str(event.value)) for event in stream.find_all(events.NonFatalError)] == [
        (PhaseName.EXAMPLES, ANY),
        (PhaseName.COVERAGE, ANY),
        (PhaseName.FUZZING, ANY),
    ]
    assert [event.info.message for event in stream.find_all(events.NonFatalError)] == [
        "Read timed out after 1.4 seconds",
        "Read timed out after 1.4 seconds",
        "Read timed out after 1.0 seconds",
    ]


def test_fuzzing_does_not_copy_values_between_fields(ctx):
    field = {"type": "string", "minLength": 6}
    app = ctx.openapi.make_flask_app(
        {
            "/notes": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"title": field, "text": field},
                            "required": ["title", "text"],
                            "additionalProperties": False,
                        }
                    ),
                }
            }
        }
    )

    @app.route("/notes", methods=["POST"])
    def notes():
        return flask.jsonify({})

    api = ctx.openapi.serve(app)
    # Copies show up only after the first few dozen cases.
    EventStream(
        schemathesis.openapi.from_url(api.schema_url),
        phases=[PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=100,
        seed=1,
    ).execute()

    bodies = [request.json() for request in api.requests if request.path == "/notes"]
    assert [body for body in bodies if body["title"] == body["text"] and len(set(body["title"])) > 1] == []


def serve_items(ctx, make_response=lambda index: flask.jsonify({})):
    counter = itertools.count()
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return make_response(next(counter))

    return ctx.openapi.serve(app)


def fuzz_items(api, *, max_time=None, deterministic=False):
    return EventStream(
        schemathesis.openapi.from_url(api.schema_url),
        phases=[PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=100,
        max_time=max_time,
        seed=None if deterministic else 1,
        deterministic=deterministic,
    )


def fuzzing_turns(api, count, *, deterministic=False):
    # Turns that sent requests; the run stops after `count` of them, and the time limit only bounds a regression.
    stream = fuzz_items(api, max_time=60, deterministic=deterministic).schema.execute()
    turns = []
    for event in stream:
        if isinstance(event, events.ScenarioFinished) and event.recorder.interactions and len(turns) < count:
            turns.append(event)
            if len(turns) == count:
                stream.stop()
    return turns


def test_fuzzing_stops_once_responses_repeat(ctx):
    api = serve_items(ctx)
    fuzz_items(api).execute()
    assert len([request for request in api.requests if request.path == "/items"]) == 31


@pytest.mark.parametrize(
    ("make_body", "requests"),
    [
        (lambda index: f"<items><item><field{index}/></item></items>", 100),
        (lambda index: f"<items><item id='{index}'>{index}</item>{'<item/>' * index}</items>", 31),
    ],
    ids=["new-structure", "same-structure"],
)
def test_fuzzing_length_follows_structure_of_xml_responses(ctx, make_body, requests):
    api = serve_items(ctx, lambda index: flask.Response(make_body(index), content_type="application/xml"))
    fuzz_items(api).execute()
    assert len([request for request in api.requests if request.path == "/items"]) == requests


def test_fuzzing_stopped_once_responses_repeat_runs_again_in_the_next_turn(ctx):
    api = serve_items(ctx)
    assert len(fuzzing_turns(api, 2)) == 2


def test_deterministic_fuzzing_sends_new_inputs_in_every_turn(ctx):
    api = serve_items(ctx)
    turns = [
        frozenset(node.value.query["key"] for node in event.recorder.cases.values())
        for event in fuzzing_turns(api, 3, deterministic=True)
    ]
    assert len(set(turns)) == 3


def test_fuzzing_sends_values_suggested_after_responses_started_to_repeat(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        if flask.request.args.get("key") == "987654":
            return flask.jsonify({"detail": "planted"}), 500
        return flask.jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    calls = []

    # Like an application reporting what it compared the input with, just before responses count as repeating.
    @schema.hook
    def after_call(context, case, response):
        calls.append(case)
        if len(calls) == 30:
            context.suggest({"const": 987654}, parameter="query.key")

    stream = EventStream(
        schema, phases=[PhaseName.FUZZING], modes=[GenerationMode.POSITIVE], max_examples=100, seed=1
    ).execute()
    assert [event.status for event in stream.find_all(events.ScenarioFinished)] == [Status.FAILURE]
