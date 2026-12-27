from __future__ import annotations

import json
import queue
import signal
import threading
import time
import uuid
from queue import Queue

import flask
import pytest
import requests
from flask import jsonify, request
from hypothesis import assume, reject
from hypothesis import strategies as st
from hypothesis.errors import Flaky, Unsatisfiable
from werkzeug.exceptions import InternalServerError

import schemathesis
import schemathesis.auths
from schemathesis.config import FuzzConfig, HealthCheck, OperationConfig, OperationsConfig, SchemathesisConfig
from schemathesis.core import INTERNAL_BUFFER_SIZE, SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.errors import SerializationNotPossible
from schemathesis.core.rate_limit import RATE_LIMIT_AUTO_MAX_RETRIES, RATE_LIMIT_AUTO_REPORT_THRESHOLD
from schemathesis.core.result import Ok
from schemathesis.core.transport import Response
from schemathesis.engine import Status, StopReason, events, from_schema
from schemathesis.engine.control import ExecutionControl
from schemathesis.engine.run import PhaseName, relay_events
from schemathesis.generation import GenerationMode
from schemathesis.specs.openapi.stateful._link_candidates import collect_link_candidates
from test.apps.catalog.openapi import basic
from test.apps.fragments import handlers
from test.apps.fragments.schemas import linked_users, success
from test.utils import interrupt_during_finalization, run_given


def _make_flaky_repro_schema(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/failure": {"get": {}},
            "/csv": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "first_name": {"type": "string"},
                                    "last_name": {"type": "string"},
                                },
                                "required": ["first_name", "last_name"],
                            },
                        },
                        media_type="application/x-csv",
                    ),
                }
            },
        }
    )

    @app.route("/failure", methods=["GET"])
    def failure():
        raise InternalServerError

    @app.route("/csv", methods=["POST"])
    def csv():
        return {"ok": True}

    return app


def _fuzz_events(schema, config=None):
    stream = from_schema(schema).fuzz(config) if config is not None else from_schema(schema).fuzz()
    return list(stream)


def _collect_until_finished(schema, *, count=1, config=None):
    collected: list[events.EngineEvent] = []
    stream = from_schema(schema).fuzz(config) if config is not None else from_schema(schema).fuzz()
    for event in stream:
        collected.append(event)
        if isinstance(event, events.FuzzScenarioFinished) and len(_finished_scenarios(collected)) >= count:
            stream.stop()
            break
    stream.generator.close()
    return collected


def _fuzz_scenarios(schema, *, count):
    collected = []
    # The time limit only guards against a run that never ends on its own.
    stream = from_schema(schema).fuzz(FuzzConfig(max_time=30))
    # Read the stream to its end, as the scenario running at the stop is reported too.
    for event in stream:
        collected.append(event)
        if len(_finished_scenarios(collected)) == count:
            stream.stop()
    return collected


def _assert_engine_started_and_finished(collected):
    assert isinstance(collected[0], events.EngineStarted)
    assert isinstance(collected[-1], events.EngineFinished)


def _finished_scenarios(collected, *, status=None):
    finished = [event for event in collected if isinstance(event, events.FuzzScenarioFinished)]
    if status is not None:
        return [event for event in finished if event.status == status]
    return finished


def _assert_scenario_pairs(collected):
    started_ids: set[uuid.UUID] = set()
    finished_ids: list[uuid.UUID] = []
    for event in collected:
        if isinstance(event, events.FuzzScenarioStarted):
            started_ids.add(event.id)
        elif isinstance(event, events.FuzzScenarioFinished):
            assert event.id in started_ids
            finished_ids.append(event.id)
    assert started_ids
    assert finished_ids
    return finished_ids


def _non_fatal_errors(collected):
    return [event for event in collected if isinstance(event, events.NonFatalError)]


def test_fuzz_entry_point_emits_engine_started_and_finished(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    _assert_engine_started_and_finished(_fuzz_events(schema))


def test_fuzz_signs_up_in_setup_before_fuzzing(ctx):
    api = ctx.openapi.apps.sign_up_and_login()
    schema = schemathesis.openapi.from_url(api.schema_url)
    collected = _collect_until_finished(schema)
    assert {
        "phases": [event.phase.name for event in collected if isinstance(event, events.PhaseStarted)],
        "sign_up": [
            event.payload.auth.status
            for event in collected
            if isinstance(event, events.PhaseFinished) and event.phase.name is PhaseName.SETUP
        ],
    } == {
        "phases": [PhaseName.SETUP, PhaseName.CONTINUOUS_FUZZING],
        "sign_up": [Status.SUCCESS],
    }


# Only waits at or above the reporting threshold are announced, so the test sleeps that long once.
def test_fuzz_emits_rate_limit_retry(ctx):
    calls = []
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})

    @app.route("/users")
    def users():
        calls.append(None)
        if len(calls) == 1:
            return "", 429, {"Retry-After": str(RATE_LIMIT_AUTO_REPORT_THRESHOLD)}
        return {"ok": True}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(rate_limit="auto")
    assert [
        (event.operation, event.delay, event.retries_left)
        for event in _collect_until_finished(schema)
        if isinstance(event, events.RateLimitRetry)
    ] == [("GET /users", RATE_LIMIT_AUTO_REPORT_THRESHOLD, RATE_LIMIT_AUTO_MAX_RETRIES - 1)]


def test_fuzz_no_operations_emits_no_scenarios(ctx):
    schema = ctx.openapi.load_schema({})
    collected = _fuzz_events(schema)
    _assert_engine_started_and_finished(collected)
    assert not any(isinstance(e, events.FuzzScenarioStarted) for e in collected)


def test_fuzz_skips_operation_with_unresolvable_required_body(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Missing"}),
                }
            }
        }
    )
    collected = _fuzz_events(schema)
    assert [type(event) for event in collected] == [
        events.EngineStarted,
        events.PhaseStarted,
        events.SetupWarnings,
        events.PhaseFinished,
        events.PhaseStarted,
        events.PhaseFinished,
        events.EngineFinished,
    ]


def test_fuzz_wsgi_app_without_error_feedback_and_response_data(ctx):
    # A WSGI app provides source constants; the fuzz run draws them alongside disabled feedback sources.
    api = ctx.openapi.apps.success()
    config = SchemathesisConfig.from_dict(
        {"phases": {"fuzzing": {"error-feedback": {"enabled": False}, "extra-data-sources": {"responses": False}}}}
    )
    schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app, config=config)
    collected = _collect_until_finished(schema)
    assert _finished_scenarios(collected) == _finished_scenarios(collected, status=Status.SUCCESS)


def test_fuzz_single_unsatisfiable_operation_emits_non_fatal_error(ctx):
    api = ctx.openapi.apps.unsatisfiable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # Positive mode only: negative mode satisfies the contradictory constraints.
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    collected = _fuzz_events(schema, FuzzConfig())
    assert _non_fatal_errors(collected)


def test_fuzz_finds_failure_without_continue_on_failure(ctx):
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    collected = _fuzz_events(schema, FuzzConfig())
    assert _finished_scenarios(collected, status=Status.FAILURE)
    _assert_engine_started_and_finished(collected)


def test_fuzz_excludes_non_generatable_operation_before_hypothesis(ctx):
    app = _make_flaky_repro_schema(ctx)
    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1

    collected = _fuzz_events(schema, FuzzConfig())
    errors = _non_fatal_errors(collected)
    finished = _finished_scenarios(collected)

    assert any(isinstance(event.value, SerializationNotPossible) and event.label == "POST /csv" for event in errors)
    assert not any(isinstance(event.value, Flaky) for event in errors)
    assert any(event.status == Status.FAILURE for event in finished)


def test_fuzz_reports_once_when_generation_fails_after_first_draw(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/search": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                }
            }
        }
    )

    @app.route("/search")
    def search():
        return {}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    # A check failure would end the run, possibly before any non-ASCII value is drawn.
    schema.config.checks.update(included_check_names=["not_a_server_error"])

    # The minimal empty string passes the first draw; later non-ASCII values break the hook.
    @schema.hook
    def map_query(ctx, query):
        value = query.get("q")
        if isinstance(value, str):
            value.encode("ascii")
        return query

    # Keep fuzzing for several scenarios after the first error to see that it is not reported again.
    collected = []
    finished_after_error = 0
    stream = from_schema(schema).fuzz()
    for event in stream:
        collected.append(event)
        if isinstance(event, events.FuzzScenarioFinished):
            finished_after_error += bool(_non_fatal_errors(collected))
            if finished_after_error >= 5 or len(_finished_scenarios(collected)) >= 100:
                stream.stop()
                break
    stream.generator.close()
    errors = _non_fatal_errors(collected)
    assert [(type(event.value), event.label) for event in errors] == [(UnicodeEncodeError, "GET /search")]


def _reject(case):
    assume(False)


def _fail_generation(case):
    raise RuntimeError("generation error")


@pytest.mark.parametrize(
    ("factory", "transform", "expected"),
    [
        (
            basic.success_and_failure,
            _reject,
            [
                events.NonFatalError(error=Unsatisfiable(), phase=None, label=label, related_to_operation=True)
                for label in ("GET /api/failure", "GET /api/success")
            ],
        ),
        (
            basic.path_variable,
            _fail_generation,
            [
                events.NonFatalError(
                    error=RuntimeError("generation error"),
                    phase=None,
                    label="GET /api/path_variable/{key}",
                    related_to_operation=True,
                )
            ],
        ),
    ],
    ids=["unsatisfiable", "generation-error"],
)
def test_fuzz_excludes_all_operations(ctx, factory, transform, expected):
    schema = ctx.openapi.load_app_schema(factory())

    @schema.hook
    def before_generate_case(context, strategy):
        return strategy.map(transform)

    collected = _fuzz_events(schema, FuzzConfig())

    _assert_engine_started_and_finished(collected)
    assert not any(isinstance(event, events.FuzzScenarioStarted) for event in collected)
    assert not _finished_scenarios(collected)
    assert _non_fatal_errors(collected) == expected
    assert collected[-1].stop_reason == StopReason.COMPLETED


def test_fuzz_finds_failure_with_continue_on_failure(ctx):
    api = ctx.openapi.apps.multiple_failures()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # `multiple_failures` has an integer query parameter, so Hypothesis generates many examples.
    schema.config.continue_on_failure = True
    collected = _collect_until_finished(schema, count=3, config=FuzzConfig())
    finished = _finished_scenarios(collected)
    assert len(finished) >= 3
    assert _finished_scenarios(collected, status=Status.FAILURE)


# The ways Hypothesis ends a scenario in the middle: a rejected value, an exhausted filter, too much data.
ENDS_SCENARIO = pytest.mark.parametrize(
    "ending",
    [st.builds(reject), st.none().filter(lambda _: False), st.binary(min_size=INTERNAL_BUFFER_SIZE + 1)],
    ids=["rejected", "exhausted-filter", "oversized"],
)


def _fuzz_until_second_step(ctx, ending):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})
    received = app.config["captured_requests"]

    @app.route("/items")
    def items():
        return {}, 500

    schema = ctx.openapi.load_app_schema(app)
    schema.config.generation.update(database="none")

    @schema.hook
    def before_generate_case(context, strategy):
        return strategy.flatmap(lambda case: ending if received else st.just(case))

    # The time limit only guards against a run that never ends on its own.
    collected = _fuzz_events(schema, FuzzConfig(max_time=30))
    return {
        "received": len(received),
        "started": len([event for event in collected if isinstance(event, events.FuzzScenarioStarted)]),
        "finished": [(event.status, len(event.recorder.cases)) for event in _finished_scenarios(collected)],
        "errors": [str(event.value) for event in _non_fatal_errors(collected)],
        "stop_reason": collected[-1].stop_reason,
    }


@ENDS_SCENARIO
def test_fuzz_failure_in_scenario_that_ends_early_stops_the_run(ctx, ending):
    assert _fuzz_until_second_step(ctx, ending) == {
        "received": 1,
        "started": 1,
        "finished": [(Status.FAILURE, 1)],
        "errors": [],
        "stop_reason": StopReason.FAILURE_LIMIT,
    }


@ENDS_SCENARIO
def test_fuzz_check_error_in_scenario_that_ends_early_stops_the_run(ctx, ending):
    @schemathesis.check
    def always_errors(ctx, response, case):
        raise RuntimeError("deliberate error")

    assert _fuzz_until_second_step(ctx, ending) == {
        "received": 1,
        "started": 1,
        "finished": [(Status.ERROR, 1)],
        "errors": ["deliberate error"],
        "stop_reason": StopReason.COMPLETED,
    }


@ENDS_SCENARIO
def test_fuzz_reports_every_received_request_once(ctx, ending):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("query", "id", {"enum": list(range(10))})]}}}
    )

    received = []

    @app.route("/items")
    def items():
        received.append(request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        return {}, 500

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    schema.config.continue_on_failure = True
    schema.config.generation.update(modes=[GenerationMode.POSITIVE], database="none")
    schema.config.checks.update(included_check_names=["not_a_server_error"])

    @schema.hook
    def before_generate_case(context, strategy):
        return strategy.flatmap(lambda case: ending if case.query.get("id") == 9 else st.just(case))

    collected = _fuzz_scenarios(schema, count=20)
    finished = _finished_scenarios(collected)
    assert _non_fatal_errors(collected) == []
    # The scenario running at the stop is short anyway.
    assert min(len(event.recorder.cases) for event in finished[:20]) < 6
    assert {event.status for event in finished} == {Status.FAILURE}
    assert [
        (case_id, [check.name for check in event.recorder.checks[case_id]])
        for event in finished
        for case_id in event.recorder.cases
    ] == [(case_id, ["not_a_server_error"]) for case_id in received]


def test_fuzz_checks_see_full_body_when_recorded_copy_is_truncated(ctx):
    body = json.dumps({"padding": "x" * 2000, "marker": "tail"}).encode()
    definition = {
        "type": "object",
        "required": ["marker"],
        "properties": {"marker": {"enum": ["tail"]}},
    }
    app = ctx.openapi.make_flask_app({"/large": {"get": {"responses": {"200": ctx.openapi.response(definition)}}}})

    @app.route("/large")
    def large():
        return flask.Response(body, content_type="application/json")

    schema = ctx.openapi.load_app_schema(app)
    schema.config.output.truncation.max_recorded_payload_size = 64
    schema.config.checks.update(included_check_names=["response_schema_conformance"])

    finished = _finished_scenarios(_fuzz_scenarios(schema, count=1))

    assert {event.status for event in finished} == {Status.SUCCESS}
    assert {
        (interaction.response.content, interaction.response.body_size)
        for event in finished
        for interaction in event.recorder.interactions.values()
    } == {(body[:64], len(body))}


def test_fuzz_max_time_stop_reason(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    collected = _fuzz_events(schema, FuzzConfig(max_time=1))
    _assert_engine_started_and_finished(collected)
    assert collected[-1].stop_reason == StopReason.MAX_TIME


def test_fuzz_max_failures_stop_reason(ctx):
    api = ctx.openapi.apps.failure()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.max_failures = 1
    collected = _fuzz_events(schema, FuzzConfig())
    assert collected[-1].stop_reason == StopReason.FAILURE_LIMIT


def test_fuzz_stopped_as_testing_starts_sends_nothing(ctx):
    api = ctx.openapi.apps.success()
    stream = from_schema(schemathesis.openapi.from_url(api.schema_url)).fuzz(FuzzConfig(max_time=30))
    for event in stream:
        if isinstance(event, events.PhaseStarted) and event.phase.name is PhaseName.CONTINUOUS_FUZZING:
            stream.stop()
    assert event.stop_reason == StopReason.INTERRUPTED
    assert [request for request in api.requests if request.path == "/api/success"] == []


def test_failure_limit_wins_over_deadline_crossed_while_winding_down():
    # Workers stopping after a failure can outlive the deadline; the failure is still what stopped the run.
    control = ExecutionControl(
        stop_event=threading.Event(), max_failures=None, max_time=5, start_time=time.monotonic() - 10
    )
    control.reach_failure_limit()
    assert control.stop_reason == StopReason.FAILURE_LIMIT


def test_fuzz_max_failures_multi_worker(ctx):
    api = ctx.openapi.apps.multiple_failures()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.max_failures = 3
    schema.config.continue_on_failure = True
    schema.config.update(workers=2)
    collected = _fuzz_events(schema, FuzzConfig())
    assert collected[-1].stop_reason == StopReason.FAILURE_LIMIT


def test_fuzz_scenario_id_pairs_correlate(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    collected = _collect_until_finished(schema, count=3, config=FuzzConfig())
    finished_ids = _assert_scenario_pairs(collected)
    assert len(finished_ids) == 3


def test_fuzz_operation_weights_producer_higher_than_consumer(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "integer"}},
                                "required": ["id"],
                            },
                            description="Created",
                        )
                    },
                }
            },
            "/users/{user_id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "integer"})],
                }
            },
        }
    )
    operations = [result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)]
    weights = schema.compute_fuzz_operation_weights(operations)

    # The producer (layer 0, with outputs) outweighs its consumer at a deeper layer.
    assert weights["POST /users"] > weights["GET /users/{user_id}"]


def test_fuzz_per_operation_continue_on_failure(ctx):
    api = ctx.openapi.apps.multiple_failures()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.operations = OperationsConfig(
        operations=[OperationConfig.from_dict({"include-path": "/api/multiple_failures", "continue-on-failure": True})]
    )
    collected = _collect_until_finished(schema, count=3, config=FuzzConfig())
    finished = _finished_scenarios(collected)
    assert len(finished) >= 3
    assert _finished_scenarios(collected, status=Status.FAILURE)


def test_fuzz_generation_parameter_overrides_are_applied(ctx):
    api = ctx.openapi.apps.multiple_failures()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.parameters = {"query.id": -1}
    stream = from_schema(schema).fuzz(FuzzConfig())
    query_values: list[dict] = []
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            for node in event.recorder.cases.values():
                query_values.append(node.value.query or {})
            if len(query_values) >= 3:
                stream.stop()
                break
    stream.generator.close()
    assert query_values == [{"id": -1}] * len(query_values)


def test_fuzz_parameter_overrides_apply_to_linked_steps(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # The link fills other query parameters of the same operation
    schema.config.parameters = {"query.code": 7}
    schema.config.continue_on_failure = True
    stream = from_schema(schema).fuzz(FuzzConfig(max_time=30))
    linked_codes = []
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            linked_codes.extend(
                node.value.query["code"]
                for node in event.recorder.cases.values()
                if node.value.operation.label == "GET /users/{user_id}"
                and node.value.query.get("user_id") == node.value.path_parameters["user_id"]
            )
            if len(linked_codes) >= 3:
                stream.stop()
                break
    stream.generator.close()
    assert set(linked_codes) == {7}


ORDER_SCHEMA = {
    "type": "object",
    "properties": {"itemId": {"type": "integer"}},
    "required": ["itemId"],
    "additionalProperties": False,
}
GET_ITEM_LINK = {"operationId": "getItem", "parameters": {"itemId": "$response.body#/id"}}
CREATE_ORDER_LINK = {
    "operationId": "createOrder",
    "requestBody": {"itemId": "$response.body#/id"},
    "x-schemathesis": {"merge_body": False},
}


def _fuzz_linked_steps(ctx, *, link, is_linked, item_id=1.5, hook=None, checks=("positive_data_acceptance",)):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "number"}}}
                                }
                            },
                            "links": {"Next": link},
                        }
                    }
                }
            },
            "/items/{itemId}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad request"}},
                }
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(ORDER_SCHEMA),
                    "responses": {"201": {"description": "Created"}, "400": {"description": "Bad request"}},
                }
            },
        }
    )

    @app.route("/items", methods=["GET"])
    def list_items():
        return jsonify({"id": item_id})

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        if not item_id.lstrip("-").isdigit():
            return jsonify({"detail": "Bad request"}), 400
        return jsonify({})

    @app.route("/orders", methods=["POST"])
    def create_order():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"itemId"} or type(body["itemId"]) is not int:
            return jsonify({"detail": "Bad request"}), 400
        return jsonify({}), 201

    schema = ctx.openapi.load_app_schema(app)
    if hook is not None:
        schema.hook(hook)
    schema.config.continue_on_failure = True
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    schema.config.checks.update(included_check_names=list(checks))
    stream = from_schema(schema).fuzz(FuzzConfig(max_time=30))
    linked_cases = 0
    linked_checks = set()
    errors = []
    for event in stream:
        if isinstance(event, events.NonFatalError):
            errors.append(f"{event.label}: {str(event.value).splitlines()[0]}")
        if isinstance(event, events.FuzzScenarioFinished):
            for case_id, node in event.recorder.cases.items():
                if is_linked(node.value):
                    linked_cases += 1
                    linked_checks.update((check.name, check.status) for check in event.recorder.checks.get(case_id, []))
            if linked_cases >= 3:
                stream.stop()
                break
    stream.generator.close()
    return linked_cases >= 3, linked_checks, errors


def _sends_item_id(case):
    return case.path_parameters.get("itemId") == 1.5


def _sends_order_body(case):
    return case.body == {"itemId": 1.5}


@pytest.mark.parametrize(
    ("link", "is_linked"),
    [(GET_ITEM_LINK, _sends_item_id), (CREATE_ORDER_LINK, _sends_order_body)],
    ids=["path-parameter", "whole-body"],
)
def test_fuzz_link_value_violating_schema_is_not_positive_data(ctx, link, is_linked):
    assert _fuzz_linked_steps(ctx, link=link, is_linked=is_linked) == (
        True,
        {("positive_data_acceptance", Status.SUCCESS)},
        [],
    )


def test_fuzz_link_body_matching_schema_stays_positive_data(ctx):
    # The server accepts the linked body, which `negative_data_rejection` reports only for a negative case.
    assert _fuzz_linked_steps(
        ctx,
        link=CREATE_ORDER_LINK,
        is_linked=lambda case: case.body == {"itemId": 1},
        item_id=1,
        checks=("negative_data_rejection",),
    ) == (True, {("negative_data_rejection", Status.SUCCESS)}, [])


def test_fuzz_link_body_sent_with_undeclared_media_type(ctx):
    def before_generate_case(context, strategy):
        def to_text(case):
            case.media_type = "text/plain"
            return case

        return strategy.map(to_text)

    # The server rejects a text body, and a body the schema cannot validate keeps the case positive.
    assert _fuzz_linked_steps(ctx, link=CREATE_ORDER_LINK, is_linked=_sends_order_body, hook=before_generate_case) == (
        True,
        {("positive_data_acceptance", Status.FAILURE)},
        [],
    )


def test_fuzz_link_body_on_case_without_metadata(ctx):
    def before_generate_case(context, strategy):
        return strategy.map(
            lambda case: case.operation.Case(
                path_parameters=case.path_parameters, body=case.body, media_type=case.media_type
            )
        )

    # Checks need case metadata, so the linked steps go out unchecked.
    assert _fuzz_linked_steps(ctx, link=CREATE_ORDER_LINK, is_linked=_sends_order_body, hook=before_generate_case) == (
        True,
        set(),
        [],
    )


@pytest.mark.parametrize("workers", [1, 3], ids=["single-worker", "multiple-workers"])
def test_fuzz_unique_inputs_sends_each_input_once(ctx, workers):
    # Following a link or not is a separate choice in every step, so scenarios vastly outnumber the two inputs.
    paths = linked_users()
    paths["/users/{userId}"]["get"]["parameters"][0]["schema"]["enum"] = [1]
    app = ctx.openapi.make_flask_app(paths)
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return {}, 500

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(workers=workers)
    schema.config.continue_on_failure = True
    schema.config.checks.update(included_check_names=["not_a_server_error"])
    schema.config.generation.update(modes=[GenerationMode.POSITIVE], unique_inputs=True)
    # The time limit only guards against a run that never ends on its own.
    collected = _fuzz_events(schema, FuzzConfig(max_time=120))

    assert sorted(f"{request.method} {request.path}" for request in app.config["captured_requests"]) == [
        "GET /users/1",
        "POST /users",
    ]
    assert [event for event in _finished_scenarios(collected) if not event.recorder.cases] == []
    assert [event.value for event in _non_fatal_errors(collected)] == []
    assert collected[-1].stop_reason == StopReason.COMPLETED


def test_fuzz_multiple_workers_emit_distinct_worker_ids(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(workers=2)
    worker_ids: set[int] = set()
    stream = from_schema(schema).fuzz(FuzzConfig())
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            worker_ids.add(event.worker_id)
            if worker_ids == {0, 1}:
                stream.stop()
                break
    stream.generator.close()
    assert worker_ids == {0, 1}


@pytest.mark.parametrize("derandomize", [False, True], ids=["seeded", "deterministic"])
def test_fuzz_workers_draw_different_scenarios(ctx, derandomize):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(workers=2)
    if derandomize:
        schema.config.generation.update(deterministic=True)
    else:
        schema.config.seed = 42
    keys_by_worker: dict[int, list[list[str]]] = {0: [], 1: []}
    stream = from_schema(schema).fuzz(FuzzConfig())
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            keys_by_worker[event.worker_id].append(
                [node.value.path_parameters["key"] for node in event.recorder.cases.values()]
            )
            if min(len(keys) for keys in keys_by_worker.values()) >= 5:
                stream.stop()
                break
    stream.generator.close()
    assert keys_by_worker[0][:5] != keys_by_worker[1][:5]


def test_fuzz_scenario_interrupted_status(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.check
    def always_interrupts(ctx, response, case):
        raise KeyboardInterrupt

    collected = _fuzz_events(schema, FuzzConfig())
    assert _finished_scenarios(collected, status=Status.INTERRUPTED)


def test_fuzz_scenario_error_status(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.check
    def always_errors(ctx, response, case):
        raise RuntimeError("deliberate error")

    collected = _fuzz_events(schema, FuzzConfig())
    assert _finished_scenarios(collected, status=Status.ERROR)


def test_fuzz_graphql_schema(ctx):
    schema = schemathesis.graphql.from_url(ctx.graphql.apps.books().schema_url)
    collected = _collect_until_finished(schema, count=3, config=FuzzConfig())
    finished_ids = _assert_scenario_pairs(collected)
    assert isinstance(collected[0], events.EngineStarted)
    assert len(finished_ids) >= 3


def test_fuzz_clears_global_auth_when_config_auth_is_defined(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schemathesis.auth()
    class _TestAuth:
        def get(self, case, context):
            return "token"

        def set(self, case, data, context):
            pass

    assert schemathesis.auths.GLOBAL_AUTH_STORAGE.is_defined
    schema.config.auth.update(basic=("user", "pass"))
    stream = from_schema(schema).fuzz(FuzzConfig())
    next(stream)
    stream.generator.close()
    assert not schemathesis.auths.GLOBAL_AUTH_STORAGE.is_defined


def test_fuzz_excludes_hook_broken_operation_but_keeps_survivors(ctx):
    api = ctx.openapi.apps.success_and_failure()
    schema = schemathesis.openapi.from_url(api.schema_url)

    @schema.hook
    def before_generate_case(context, strategy):
        def fail_generation(case):
            if case.operation.label == "GET /api/failure":
                raise RuntimeError("generation error")
            return case

        return strategy.map(fail_generation)

    collected = _collect_until_finished(schema, config=FuzzConfig())

    errors = _non_fatal_errors(collected)
    assert any(
        event
        == events.NonFatalError(
            error=RuntimeError("generation error"),
            phase=None,
            label="GET /api/failure",
            related_to_operation=True,
        )
        for event in errors
    )
    assert _finished_scenarios(collected)


def test_fuzz_reports_exclusion_once_across_workers(ctx):
    app = _make_flaky_repro_schema(ctx)
    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    schema.config.update(workers=2)

    collected = _fuzz_events(schema, FuzzConfig())
    errors = _non_fatal_errors(collected)
    csv_errors = [
        event for event in errors if event.label == "POST /csv" and isinstance(event.value, SerializationNotPossible)
    ]

    assert len(csv_errors) == 1
    assert not any(isinstance(event.value, Flaky) for event in errors)
    assert _finished_scenarios(collected, status=Status.FAILURE)


def test_fuzz_network_error_emits_non_fatal_error(ctx):
    api = ctx.openapi.apps.slow()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.request_timeout = 0.001
    collected = _fuzz_events(schema, FuzzConfig())
    errors = _non_fatal_errors(collected)
    assert errors == [
        events.NonFatalError(
            error=requests.exceptions.ReadTimeout(),
            phase=None,
            label="GET /api/slow",
            related_to_operation=True,
        )
    ]
    assert errors[0].info.code_sample == f"curl -X GET {api.base_url}/api/slow"
    interactions = [
        interaction for event in _finished_scenarios(collected) for interaction in event.recorder.interactions.values()
    ]
    assert interactions
    assert all(
        interaction.request.uri == f"{api.base_url}/api/slow" and interaction.response is None
        for interaction in interactions
    )
    _assert_engine_started_and_finished(collected)


def test_fuzz_interrupted_by_keyboard_interrupt(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    # Throwing into the generator avoids OS signals, which are unsafe under xdist.
    stream = from_schema(schema).fuzz(FuzzConfig())
    assert isinstance(next(stream), events.EngineStarted)
    # Advance so the generator is suspended at a yield inside the run loop.
    next(stream)
    interrupted = stream.generator.throw(KeyboardInterrupt)
    assert isinstance(interrupted, events.Interrupted)
    for _ in stream:
        pass


# Python drops exceptions raised in `__del__` and in garbage collection callbacks.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("paths", [success(), linked_users()], ids=["last-operation", "first-operation"])
def test_fuzz_stops_on_ctrl_c_dropped_while_preparing(ctx, paths):
    schema = ctx.openapi.load_app_schema(ctx.openapi.make_flask_app(paths))
    prepared = set()

    @schema.hook
    def before_generate_case(context, strategy):
        prepared.add(context.operation.label)
        interrupt_during_finalization()
        return strategy

    collected = _fuzz_events(schema, FuzzConfig(max_time=5))
    assert [type(event) for event in collected[-3:]] == [
        events.Interrupted,
        events.PhaseFinished,
        events.EngineFinished,
    ]
    assert collected[-1].stop_reason == StopReason.INTERRUPTED
    assert _finished_scenarios(collected) == []
    assert len(prepared) == 1


# Ctrl-C lands while the first scenario is reported; its results and those of the other worker are not read yet.
def test_fuzz_interrupted_reports_every_received_request(ctx):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})
    received = []

    @app.route("/items")
    def items():
        received.append(request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        raise InternalServerError

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(workers=2)
    collected = []
    is_interrupted = False
    for event in from_schema(schema).fuzz(FuzzConfig(max_time=30)):
        collected.append(event)
        if isinstance(event, events.FuzzScenarioStarted) and not is_interrupted:
            is_interrupted = True
            signal.raise_signal(signal.SIGINT)
    assert collected[-1].stop_reason == StopReason.INTERRUPTED
    reported = [case_id for event in _finished_scenarios(collected) for case_id in event.recorder.checks]
    assert sorted(reported) == sorted(received)


def test_fuzz_exception_thrown_into_stream_stops_workers(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = from_schema(schema).fuzz(FuzzConfig())
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            break
    error = RuntimeError("Timeout")
    raised = []

    def throw():
        try:
            stream.generator.throw(error)
        except RuntimeError as exc:
            raised.append(exc)

    thrower = threading.Thread(target=throw, daemon=True)
    thrower.start()
    thrower.join(timeout=30)
    assert not thrower.is_alive(), "Fuzz workers kept running after the exception"
    assert raised == [error]
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("schemathesis_fuzz")]


def test_fuzz_runs_class_based_checks(ctx):
    seen = []

    @schemathesis.check
    class Recorder:
        def after_response(self, ctx, response, case):
            seen.append(case.operation.label)

        def after_run(self, ctx):
            raise AssertionError("after_run fired")

    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.checks.update(included_check_names=["Recorder"])

    stream = from_schema(schema).fuzz(FuzzConfig())
    collected: list[events.EngineEvent] = []
    stopped = False
    for event in stream:
        collected.append(event)
        if isinstance(event, events.FuzzScenarioFinished) and not stopped:
            stream.stop()
            stopped = True

    finished = collected[-1]
    assert isinstance(finished, events.EngineFinished)
    assert seen, "after_response did not run during fuzzing"
    assert [f.message for f in finished.failures] == ["after_run fired"]


def _build_schema_with_link(ctx):
    return ctx.openapi.load_schema(
        {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "responses": {
                        "201": {
                            "description": "C",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"productId": {"type": "string"}},
                                    }
                                }
                            },
                            "links": {
                                "GetProduct": {
                                    "operationId": "getProduct",
                                    "parameters": {"productId": "$response.body#/productId"},
                                }
                            },
                        }
                    },
                }
            },
            "/products/{productId}": {
                "get": {
                    "operationId": "getProduct",
                    "parameters": [ctx.openapi.parameter("path", "productId", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )


@pytest.mark.parametrize(
    ("active", "exclude_get", "body", "expected_overrides"),
    [
        pytest.param(
            ("post", "get"),
            False,
            {"productId": "abc-123"},
            {"path_parameters": {"productId": "abc-123"}},
            id="resolved-target",
        ),
        pytest.param(
            ("post", "get"),
            False,
            {"productId": "a%41b"},
            {"path_parameters": {"productId": "a%2541b"}},
            id="percent-escape-in-value",
        ),
        pytest.param(
            ("post", "get"),
            False,
            {"productId": "a\ud800"},
            {"path_parameters": {"productId": "a\ud800"}},
            id="lone-surrogate-in-value",
        ),
        pytest.param(("post", "get"), True, {"productId": "abc-123"}, None, id="target-excluded"),
        pytest.param(("post",), False, {"productId": "abc-123"}, None, id="target-not-in-active-set"),
        pytest.param(("post", "get"), False, {"otherField": "x"}, None, id="expression-unresolvable"),
    ],
)
def test_collect_link_candidates(ctx, active, exclude_get, body, expected_overrides, case_factory, response_factory):
    schema = _build_schema_with_link(ctx)
    post_operation = schema["/products"]["POST"]
    get_operation = schema["/products/{productId}"]["GET"]
    by_alias = {"post": post_operation, "get": get_operation}
    operations_by_label = {by_alias[a].label: by_alias[a] for a in active}
    excluded_labels = {get_operation.label} if exclude_get else set()
    case = case_factory(operation=post_operation)
    response = Response.from_requests(
        response_factory.requests(status_code=201, content=json.dumps(body).encode()),
        verify=True,
    )
    candidates = collect_link_candidates(
        operation=post_operation,
        case=case,
        response=response,
        operations_by_label=operations_by_label,
        excluded_labels=excluded_labels,
    )
    if expected_overrides is None:
        assert candidates == []
    else:
        [candidate] = candidates
        assert candidate.target.label == get_operation.label
        assert candidate.overrides == expected_overrides


@pytest.mark.parametrize("other", ["default", "2XX"], ids=["default", "range"])
def test_collect_link_candidates_from_most_specific_response(ctx, case_factory, response_factory, other):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        other: {
                            "description": "Other",
                            "links": {
                                "GetAudit": {"operationId": "getAudit", "parameters": {"code": "$response.body#/id"}}
                            },
                        },
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}}
                            },
                        },
                    }
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
            "/audit/{code}": {
                "get": {
                    "operationId": "getAudit",
                    "parameters": [ctx.openapi.parameter("path", "code", {"type": "string"})],
                }
            },
        }
    )
    source = schema["/items"]["POST"]
    get_item = schema["/items/{id}"]["GET"]
    operations = [source, get_item, schema["/audit/{code}"]["GET"]]
    candidates = collect_link_candidates(
        operation=source,
        case=case_factory(operation=source),
        response=response_factory.core(status_code=201, content=b'{"id": "x1"}'),
        operations_by_label={operation.label: operation for operation in operations},
        excluded_labels=set(),
    )
    assert [(candidate.target, candidate.overrides) for candidate in candidates] == [
        (get_item, {"path_parameters": {"id": "x1"}})
    ]


@pytest.mark.parametrize(
    "links",
    [
        pytest.param(
            {"X": {"operationId": "nope", "parameters": {"productId": "$response.body#/productId"}}},
            id="unknown-target",
        ),
        pytest.param(
            {"X": {"operationId": "createItem", "requestBody": "$response.body#/missing"}}, id="unresolvable-body"
        ),
        pytest.param(
            {"X": {"operationId": "getProduct", "parameters": {"productId": "$url.x"}}}, id="invalid-expression"
        ),
    ],
)
def test_iter_link_candidates_edge_links(ctx, case_factory, response_factory, links):
    schema = ctx.openapi.load_schema(
        {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "responses": {
                        "201": {
                            "description": "C",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"productId": {"type": "string"}}}
                                }
                            },
                            "links": links,
                        }
                    },
                }
            },
            "/products/{productId}": {
                "get": {
                    "operationId": "getProduct",
                    "parameters": [ctx.openapi.parameter("path", "productId", {"type": "string"})],
                }
            },
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                }
            },
        }
    )
    post_operation = schema["/products"]["POST"]
    operations = [post_operation, schema["/products/{productId}"]["GET"], schema["/items"]["POST"]]
    response = Response.from_requests(
        response_factory.requests(status_code=201, content=json.dumps({"productId": "abc"}).encode()),
        verify=True,
    )
    candidates = schema.iter_link_candidates(
        operation=post_operation,
        case=case_factory(operation=post_operation),
        response=response,
        operations_by_label={operation.label: operation for operation in operations},
        excluded_labels=set(),
    )
    assert candidates == []


@pytest.mark.parametrize(
    ("link_values", "extension", "expected"),
    [
        ({"requestBody": {"productId": "$response.body#/productId"}}, None, {"productId": "abc", "quantity": 1}),
        ({"requestBody": {"productId": "$response.body#/productId"}}, {"merge_body": False}, {"productId": "abc"}),
        ({"parameters": {"body.productId": "$response.body#/productId"}}, None, {"productId": "abc", "quantity": 1}),
        (
            {"parameters": {"body.productId": "$response.body#/productId"}},
            {"merge_body": False},
            {"productId": "abc", "quantity": 1},
        ),
        (
            {"parameters": {"body.productId": "$response.body#/productId"}, "requestBody": {"quantity": 1}},
            None,
            {"productId": "abc", "quantity": 1},
        ),
        (
            {"parameters": {"body.productId": "$response.body#/productId"}, "requestBody": {"quantity": 1}},
            {"merge_body": False},
            {"productId": "abc", "quantity": 1},
        ),
    ],
    ids=["merge", "replace", "merge-field", "replace-field", "merge-field-and-body", "replace-field-and-body"],
)
def test_link_candidate_body_merging(ctx, case_factory, response_factory, link_values, extension, expected):
    link = {"operationId": "createOrder", **link_values}
    if extension is not None:
        link["x-schemathesis"] = extension
    schema = ctx.openapi.load_schema(
        {
            "/products": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"productId": {"type": "string"}}}
                                }
                            },
                            "links": {"CreateOrder": link},
                        }
                    }
                }
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["productId", "quantity"],
                            "additionalProperties": False,
                            "properties": {
                                "productId": {"type": "string"},
                                "quantity": {"type": "integer", "enum": [1]},
                            },
                        }
                    ),
                    "responses": {"201": {"description": "Created"}},
                }
            },
        }
    )
    source = schema["/products"]["POST"]
    target = schema["/orders"]["POST"]
    response = Response.from_requests(
        response_factory.requests(status_code=201, content=json.dumps({"productId": "abc"}).encode()),
        verify=True,
    )
    [candidate] = schema.iter_link_candidates(
        operation=source,
        case=case_factory(operation=source),
        response=response,
        operations_by_label={source.label: source, target.label: target},
        excluded_labels=set(),
    )
    bodies = []

    @run_given(candidate.target.as_strategy(**candidate.overrides), max_examples=5)
    def collect(case):
        bodies.append(case.body)

    assert bodies
    assert [body for body in bodies if body != expected] == []


def test_fuzz_follows_wildcard_link_with_one_listed_identifier(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response({"type": "array", "items": {"$ref": "#/components/schemas/User"}})
                    }
                }
            },
            "/users/{user_id}": {
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "integer"})],
                    "responses": {"204": {"description": "Deleted"}, "404": {"description": "Not found"}},
                }
            },
        },
        components={
            "schemas": {
                "User": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
            }
        },
    )
    deleted = []

    @app.route("/users", methods=["GET"])
    def list_users():
        return [{"id": 1}, {"id": 2}]

    @app.route("/users/<user_id>", methods=["DELETE"])
    def delete_user(user_id):
        deleted.append(user_id)
        return "", 204 if user_id in ("1", "2") else 404

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    collected = _collect_until_finished(schema, count=20, config=FuzzConfig())
    assert not _non_fatal_errors(collected)
    assert [user_id for user_id in deleted if "MultiMatch" in user_id] == []
    assert {"1", "2"} <= set(deleted)


# A consumer that raises mid-run closes the stream; workers must stop instead of fuzzing forever.
def test_fuzz_closing_stream_mid_run_stops_workers(ctx):
    api = ctx.openapi.apps.path_variable()
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = from_schema(schema).fuzz(FuzzConfig())
    for event in stream:
        if isinstance(event, events.FuzzScenarioFinished):
            break
    closer = threading.Thread(target=stream.generator.close, daemon=True)
    closer.start()
    closer.join(timeout=10)
    assert not closer.is_alive()
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("schemathesis_fuzz")]


def test_relay_events_drains_event_put_right_before_worker_exit():
    exited = threading.Thread(target=lambda: None)
    exited.start()
    exited.join()
    event_queue: Queue = Queue()
    late_event = events.EngineStarted()
    original_get = event_queue.get
    planted = []

    # The worker's final put lands right after `get(timeout=...)` gave up with Empty.
    def get(block: bool = True, timeout: float | None = None) -> events.EngineEvent:
        try:
            return original_get(block, timeout)
        except queue.Empty:
            if not planted:
                planted.append(late_event)
                event_queue.put(late_event)
            raise

    # Replacing a bound method on one instance is the only way to hook into this exact moment.
    event_queue.get = get  # type: ignore[method-assign]

    assert list(relay_events(event_queue, [exited], timeout=0.01)) == [late_event]


def test_fuzz_keeps_running_when_server_state_changes_which_links_apply(ctx):
    # The same generated scenario gets a link to follow on one run and none on the next.
    app = ctx.openapi.make_flask_app(
        {
            "/toggle": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"item_id": "$response.body#/id"}}
                            },
                        },
                        "404": {"description": "Not found"},
                    }
                }
            },
            "/items/{item_id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                }
            },
        }
    )
    calls = [0]
    received = []

    @app.route("/toggle")
    def toggle():
        received.append(request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        calls[0] += 1
        if calls[0] % 2:
            return {"id": 1}
        return {}, 404

    @app.route("/items/<item_id>")
    def get_item(item_id):
        received.append(request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        return {}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    schema.config.checks.update(included_check_names=["not_a_server_error"])
    collected = _fuzz_events(schema, FuzzConfig(max_time=3))
    assert [event.value for event in _non_fatal_errors(collected)] == []
    assert collected[-1].stop_reason == StopReason.MAX_TIME
    reported = {case_id for event in _finished_scenarios(collected) for case_id in event.recorder.checks}
    # The time limit may cut off the last request.
    assert set(received[:-1]) - reported == set()


def test_fuzz_keeps_running_when_hook_suggests_values(ctx):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("query", "key", {"type": "boolean"})]}}}
    )
    received = []

    @app.route("/items")
    def items():
        received.append(request.headers[SCHEMATHESIS_TEST_CASE_HEADER])
        return {}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    schema.config.generation.update(database="none")
    schema.config.checks.update(included_check_names=["not_a_server_error"])

    @schema.hook
    def after_call(context, case, response):
        context.suggest({"const": f"value-{len(received)}"}, parameter="query.key")

    collected = _fuzz_scenarios(schema, count=50)
    assert _non_fatal_errors(collected) == []
    assert [case_id for event in _finished_scenarios(collected) for case_id in event.recorder.cases] == received


def test_fuzz_keeps_running_when_oversized_scenario_is_drawn_differently_again(ctx):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})

    @app.route("/items")
    def items():
        return {}

    schema = ctx.openapi.load_app_schema(app)
    schema.config.seed = 1
    schema.config.generation.update(modes=[GenerationMode.POSITIVE], database="none")
    schema.config.suppress_health_check = [HealthCheck.all]
    draws = []

    # Selecting operations takes the first draw; the second one opens the run and is too large to finish.
    @schema.hook
    def before_generate_case(context, strategy):
        def pick(case):
            draws.append(case)
            ending = st.binary(min_size=INTERNAL_BUFFER_SIZE + 1) if len(draws) == 2 else st.none()
            return st.tuples(st.integers(0, min(len(draws), 3)), ending).map(lambda _: case)

        return strategy.flatmap(pick)

    collected = _fuzz_scenarios(schema, count=5)
    assert _non_fatal_errors(collected) == []
    assert len(_finished_scenarios(collected)) >= 5
