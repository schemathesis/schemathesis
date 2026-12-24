from __future__ import annotations

import datetime
from collections.abc import Callable

import hypothesis
import hypothesis.errors
import jsonschema_rs
from flask import jsonify, request
from hypothesis import strategies as st

import schemathesis
from schemathesis.core.errors import InvalidRegexPattern, InvalidRegexType, InvalidSchema
from schemathesis.engine import Status, events
from schemathesis.engine.run import PhaseName
from schemathesis.specs.openapi.checks import negative_data_rejection
from test.apps.catalog.openapi import basic
from test.engine.helpers import (
    raise_invalid_argument,
    raise_keyboard_interrupt,
    raise_non_regex_validation_error,
    raise_regex_validation_error,
    raise_unsatisfiable,
    raise_yaml_pattern_as_float_typeerror,
)
from test.utils import EventStream


def _coverage_only(schema) -> EventStream:
    return EventStream(schema, phases=[PhaseName.COVERAGE]).execute()


def _hooked_coverage_stream(ctx, raise_naturally: Callable[[], None]) -> EventStream:
    # `raise_naturally` must throw through real execution, not `raise SomeException(...)`.
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schema.hook
    def map_case(context, case):
        raise_naturally()
        return case

    return _coverage_only(schema)


def test_coverage_phase_skip_when_filter_drops_all_cases(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schema.hook
    def filter_case(context, case):
        return False

    stream = _coverage_only(schema)

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert finished
    assert all(event.status == Status.SKIP for event in finished)
    assert all(event.skip_reason == "No coverage cases could be generated" for event in finished)


def test_coverage_phase_failure_status_for_check_failure(ctx):
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)

    stream = _coverage_only(schema)

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.FAILURE for event in finished)


def test_coverage_phase_authentication_error_emits_non_fatal_error(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.auth()
    class _BrokenAuth:
        def get(self, case, context):
            raise RuntimeError("provider blew up")

        def set(self, case, data, context):
            pass

    stream = _coverage_only(schema)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert errors, "expected at least one non-fatal error from auth failure"
    assert any("provider blew up" in str(event.value) for event in errors)
    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.ERROR for event in finished)


def test_coverage_phase_translates_generation_exception(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schema.hook
    def map_case(context, case):
        raise RuntimeError("boom during generation")

    stream = _coverage_only(schema)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any("boom during generation" in str(event.value) for event in errors), [str(e.value) for e in errors]
    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.ERROR for event in finished)


def test_coverage_phase_drains_deduplicated_errors(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.hook
    def before_call(context, case, **kwargs):
        raise RuntimeError("kaboom")

    stream = _coverage_only(schema)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any("kaboom" in str(event.value) for event in errors), [str(e.value) for e in errors]


def test_coverage_phase_emits_missing_path_parameters_error(ctx):
    api = ctx.openapi.apps.missing_path_parameter()
    schema = schemathesis.openapi.from_url(api.schema_url)

    stream = _coverage_only(schema)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(
        isinstance(event.value, InvalidSchema) and "Path parameter 'id' is not defined" in str(event.value)
        for event in errors
    ), [str(e.value) for e in errors]
    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.ERROR for event in finished)


def test_coverage_phase_stops_iteration_when_max_failures_reached(ctx):
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.max_failures = 1

    stream = EventStream(schema, phases=[PhaseName.COVERAGE], max_failures=1).execute()

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    failures = [event for event in finished if event.status == Status.FAILURE]
    assert len(failures) == 1
    assert len(failures[0].recorder.cases) >= 1


def test_coverage_phase_promotes_success_to_failure_on_continue_on_failure(ctx):
    # `continue_on_failure` records failed checks without raising; the final status must still be FAILURE.
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.continue_on_failure = True

    stream = _coverage_only(schema)

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.FAILURE for event in finished), [event.status for event in finished]


def test_coverage_phase_runs_when_error_feedback_disabled(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.phases.fuzzing.error_feedback.is_enabled = False

    stream = _coverage_only(schema)

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert [event.status for event in finished] == [Status.SUCCESS]


def test_examples_and_coverage_phases_apply_parameter_and_header_overrides(ctx):
    paths = {
        "/items/{key}": {
            "get": {
                "parameters": [
                    {
                        "name": "key",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string", "minLength": 1},
                        "example": "alpha",
                    },
                    {
                        "name": "id",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "beta",
                    },
                    {
                        "name": "session",
                        "in": "cookie",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "gamma",
                    },
                ],
                "responses": {"200": {"description": "OK"}},
            }
        }
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/items/<key>", methods=["GET"])
    def items(key):
        return "", 200

    schema = ctx.openapi.load_app_schema(app)

    EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE],
        parameters={"key": "fixed", "id": "123", "session": "abc"},
        headers={"X-Test": "yes"},
    ).execute()

    calls = [request for request in app.config["captured_requests"] if request.path.startswith("/items/")]
    assert calls
    assert all(request.headers.get("X-Test") == "yes" for request in calls)
    assert all(request.path == "/items/fixed" for request in calls)
    assert all(request.query.get("id") == "123" for request in calls)
    assert all("session=abc" in (request.headers.get("Cookie") or "") for request in calls)


def test_coverage_phase_applies_override_when_container_is_absent(ctx):
    @schemathesis.auth()
    class _ClearingAuth:
        def get(self, case, context):
            return "token"

        def set(self, case, data, context):
            case.query = None

    paths = {
        "/items": {
            "get": {
                "security": [{"bearer": []}],
                "parameters": [
                    ctx.openapi.parameter("query", "tag", {"type": "string"}, required=False),
                ],
                "responses": {"200": {"description": "OK"}},
            }
        }
    }
    app = ctx.openapi.make_flask_app(
        paths,
        components={"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
    )

    @app.route("/items", methods=["GET"])
    def items():
        return "", 200

    schema = ctx.openapi.load_app_schema(app)

    EventStream(schema, phases=[PhaseName.COVERAGE], parameters={"tag": "fixed"}).execute()

    calls = [request for request in app.config["captured_requests"] if request.path == "/items"]
    assert calls
    assert all(request.query.get("tag") == "fixed" for request in calls)


def test_coverage_phase_filter_case_hook_respects_filters(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    calls = []

    @schema.hook.apply_to(path_regex=r"/does-not-match")
    def filter_case(context, case):
        calls.append(case)
        return False

    stream = _coverage_only(schema)

    assert calls == []
    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert not errors, [str(event.value) for event in errors]


def test_coverage_phase_map_case_hook_applies(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    calls = []

    @schema.hook
    def map_case(context, case):
        calls.append(case)
        return case

    stream = _coverage_only(schema)

    assert calls
    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert not errors, [str(event.value) for event in errors]


def test_coverage_phase_map_case_hook_respects_filters(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    calls = []

    @schema.hook.apply_to(path_regex=r"/does-not-match")
    def map_case(context, case):
        calls.append(case)
        return case

    stream = _coverage_only(schema)

    assert calls == []
    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert not errors, [str(event.value) for event in errors]


def test_unique_inputs_dedupes_repeated_explicit_examples(ctx, app_runner):
    # Three named examples with the same payload hit the server once with `unique_inputs=True`.
    paths = {
        "/items": {
            "get": {
                "parameters": [
                    {
                        "name": "kind",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                        "examples": {
                            "first": {"value": "alpha"},
                            "second": {"value": "alpha"},
                            "third": {"value": "alpha"},
                        },
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            }
        }
    }
    captured: list[str] = []
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/items", methods=["GET"])
    def items():
        captured.append(request.query_string.decode())
        return ("", 200)

    url = app_runner.openapi_url(app)

    def run(unique: bool) -> list[str]:
        captured.clear()
        schema = schemathesis.openapi.from_url(url)
        schema.config.phases.update(phases=["examples"])
        schema.config.generation.update(modes=[schemathesis.GenerationMode.POSITIVE], unique_inputs=unique)
        list(schemathesis.engine.from_schema(schema).execute())
        return list(captured)

    without_dedupe = run(unique=False)
    with_dedupe = run(unique=True)
    assert without_dedupe.count("kind=alpha") >= 3, without_dedupe
    assert with_dedupe.count("kind=alpha") == 1, with_dedupe


def test_coverage_phase_translates_unsatisfiable(ctx):
    stream = _hooked_coverage_stream(ctx, raise_unsatisfiable)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(isinstance(event.value, hypothesis.errors.Unsatisfiable) for event in errors), [
        type(e.value).__name__ for e in errors
    ]


def test_coverage_phase_translates_invalid_argument(ctx):
    stream = _hooked_coverage_stream(ctx, raise_invalid_argument)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(isinstance(event.value, hypothesis.errors.InvalidArgument) for event in errors), [
        type(e.value).__name__ for e in errors
    ]


def test_coverage_phase_translates_regex_validation_error(ctx):
    stream = _hooked_coverage_stream(ctx, raise_regex_validation_error)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(isinstance(event.value, InvalidRegexPattern) for event in errors), [
        type(e.value).__name__ for e in errors
    ]


def test_coverage_phase_translates_non_regex_validation_error(ctx):
    stream = _hooked_coverage_stream(ctx, raise_non_regex_validation_error)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(
        isinstance(event.value, jsonschema_rs.ValidationError) and not isinstance(event.value, InvalidRegexPattern)
        for event in errors
    ), [type(e.value).__name__ for e in errors]


def test_coverage_phase_translates_yaml_pattern_as_float(ctx):
    stream = _hooked_coverage_stream(ctx, raise_yaml_pattern_as_float_typeerror)

    errors = stream.find_all(events.NonFatalError, phase=PhaseName.COVERAGE)
    assert any(isinstance(event.value, InvalidRegexType) for event in errors), [type(e.value).__name__ for e in errors]


def test_coverage_phase_reports_non_json_example_and_tests_other_operations(ctx, app_runner):
    responses = {"200": {"description": "OK"}}
    paths = {
        "/dates": {
            "get": {
                "parameters": [
                    {
                        "name": "day",
                        "in": "query",
                        "schema": {"type": "string", "format": "date"},
                        "example": datetime.date(2020, 1, 1),
                    }
                ],
                "responses": responses,
            }
        },
        "/other": {"get": {"responses": responses}},
    }
    app = ctx.openapi.make_flask_app(paths)
    app.add_url_rule("/<path:anything>", "any", lambda anything: ("", 200))
    schema = ctx.openapi.load_schema(paths)
    schema.config.update(base_url=app_runner.openapi_url(app, path=""))

    stream = _coverage_only(schema)

    assert [event.info.format() for event in stream.find_all(events.NonFatalError)] == [
        "Schema Error\n\nFailed to generate test cases for this API operation: Unsupported type: 'date'"
    ]
    assert {
        event.label: event.status for event in stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    } == {"GET /dates": Status.ERROR, "GET /other": Status.SUCCESS}


def test_coverage_phase_keeps_custom_format_error(ctx):
    def next_account(value):
        raise ValueError("No accounts left")

    schemathesis.openapi.format("account", st.integers().map(next_account))
    schema = ctx.openapi.load_app_schema(
        ctx.openapi.make_flask_app(
            {
                "/accounts": {
                    "get": {
                        "parameters": [
                            ctx.openapi.parameter("query", "account", {"type": "string", "format": "account"})
                        ]
                    }
                }
            }
        )
    )

    [error] = _coverage_only(schema).find_all(events.NonFatalError)

    assert (type(error.value), str(error.value)) == (ValueError, "No accounts left")


def test_coverage_phase_handles_keyboard_interrupt_during_iteration(ctx):
    stream = _hooked_coverage_stream(ctx, raise_keyboard_interrupt)

    finished = stream.find_all(events.ScenarioFinished, phase=PhaseName.COVERAGE)
    assert any(event.status == Status.INTERRUPTED for event in finished), [event.status for event in finished]
    assert stream.find_all(events.Interrupted, phase=PhaseName.COVERAGE)


def test_coverage_phase_negative_multiple_of_with_float_bounds(ctx):
    # Negating `multipleOf` next to float bounds must not duplicate the `type` list.
    app = ctx.openapi.make_flask_app(
        {
            "/data": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "number", "multipleOf": 0.1, "minimum": 0.1, "maximum": 1}
                    ),
                }
            }
        }
    )
    schema = ctx.openapi.load_app_schema(app)

    stream = EventStream(schema, phases=[PhaseName.COVERAGE], modes=[schemathesis.GenerationMode.NEGATIVE]).execute()

    assert stream.find_all(events.NonFatalError) == []


def test_coverage_phase_negative_empty_array_path_parameter(ctx):
    schema = ctx.openapi.load_app_schema(basic.array_path_variable())

    stream = EventStream(
        schema,
        checks=[negative_data_rejection],
        phases=[PhaseName.COVERAGE],
        modes=[schemathesis.GenerationMode.NEGATIVE],
    ).execute()

    assert stream.find_all(events.NonFatalError) == []


def test_coverage_phase_sends_oversized_strings_after_every_other_case(ctx):
    # A very long string may break a server for good, so it must not cut off the operations tested after it.
    app = ctx.openapi.make_flask_app(
        {
            "/notes": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"text": {"type": "string"}}}
                    ),
                }
            },
            "/tags": {"get": {}},
        }
    )

    @app.route("/notes", methods=["POST"])
    def notes():
        return jsonify({})

    @app.route("/tags", methods=["GET"])
    def tags():
        return jsonify([])

    api = ctx.openapi.serve(app)
    _coverage_only(schemathesis.openapi.from_url(api.schema_url))

    sent = ["oversized" if len(item.body) > 65536 else f"{item.method} {item.path}" for item in api.requests]
    assert sent[sent.index("oversized") :] == ["oversized"]
