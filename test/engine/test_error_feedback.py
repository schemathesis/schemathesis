from __future__ import annotations

import pytest
from flask import jsonify, request

from schemathesis.engine import events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from test.apps.catalog.openapi import error_feedback as error_feedback_apps
from test.utils import EventStream


def _collect_sent(stream, *, phase, container, name) -> list[str]:
    values: list[str] = []
    for event in stream.events:
        if isinstance(event, events.ScenarioFinished) and event.phase == phase:
            for case_node in event.recorder.cases.values():
                sent = getattr(case_node.value, container)
                if isinstance(sent, dict) and isinstance(sent.get(name), str):
                    values.append(sent[name])
    return values


def test_drf_detail_envelope_does_not_add_detail_query_parameter(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/api/audio": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "tags", {"type": "string"}, required=None)],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )

    @app.route("/api/audio")
    def audio():
        if request.args.get("tags") == "":
            return jsonify({"detail": {"tags": ["This field may not be blank."]}}), 400
        return jsonify([])

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema,
        phases=[PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
        max_examples=30,
    ).execute()

    query_keys = set()
    for event in stream.events:
        if isinstance(event, events.ScenarioFinished) and event.phase == PhaseName.FUZZING:
            for case_node in event.recorder.cases.values():
                query_keys.update(case_node.value.query or {})
    assert "detail" not in query_keys


def test_stale_example_evicted_after_format_inference(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.commit_date_with_example())
    # A stale example that survives feedback shows up only across many draws.
    stream = EventStream(
        schema, phases=[PhaseName.COVERAGE, PhaseName.FUZZING], modes=[GenerationMode.POSITIVE], max_examples=100
    ).execute()

    fuzzing_commit_dates = _collect_sent(stream, phase=PhaseName.FUZZING, container="body", name="commitDate")
    assert fuzzing_commit_dates, "No fuzzing body draws collected"
    stale = [v for v in fuzzing_commit_dates if v == "dd-MM-yyyy"]
    assert not stale, f"Stale `commitDate`: {len(stale)}/{len(fuzzing_commit_dates)} fuzzing draws"


def test_stale_example_evicted_after_format_inference_on_query_param(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.token_with_example())
    # A stale example that survives feedback shows up only across many draws.
    stream = EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=100,
    ).execute()

    fuzzing_token_values = _collect_sent(stream, phase=PhaseName.FUZZING, container="query", name="token")
    assert fuzzing_token_values, "No fuzzing query draws collected"
    stale = [v for v in fuzzing_token_values if v == "NOT_A_UUID"]
    assert not stale, f"Stale `token`: {len(stale)}/{len(fuzzing_token_values)} fuzzing draws"


def test_example_of_rejected_query_parameter_not_sent(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/api/items": {
                "get": {
                    "parameters": [{"name": "legacy", "in": "query", "schema": {"type": "string"}, "example": "STALE"}],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )

    @app.route("/api/items")
    def items():
        if "legacy" in request.args:
            return jsonify({"message": 'parameter name "legacy" is not allowed', "fieldErrors": []}), 400
        return jsonify([])

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=30,
    ).execute()

    fuzzing_queries = []
    for event in stream.events:
        if isinstance(event, events.ScenarioFinished) and event.phase == PhaseName.FUZZING:
            fuzzing_queries.extend(case_node.value.query for case_node in event.recorder.cases.values())
    assert fuzzing_queries, "No fuzzing draws collected"
    assert [query for query in fuzzing_queries if query and "legacy" in query] == []


@pytest.mark.parametrize(
    ("factory", "container", "name", "stale_values"),
    [
        (error_feedback_apps.commit_date_with_examples, "body", "commitDate", error_feedback_apps.STALE_DATES),
        (error_feedback_apps.commit_date_with_property_example, "body", "commitDate", ("dd-MM-yyyy",)),
        (error_feedback_apps.token_with_examples, "query", "token", error_feedback_apps.STALE_TOKENS),
    ],
    ids=["body", "body-property", "query"],
)
def test_stale_example_evicted_in_coverage_after_examples_observations(ctx, factory, container, name, stale_values):
    schema = ctx.openapi.load_app_schema(factory())
    stream = EventStream(
        schema, phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE], modes=[GenerationMode.POSITIVE], max_examples=20
    ).execute()

    sent = _collect_sent(stream, phase=PhaseName.COVERAGE, container=container, name=name)
    assert sent, "No coverage draws collected"
    stale = [value for value in sent if value in stale_values]
    assert not stale, f"Stale `{name}`: {len(stale)}/{len(sent)} coverage draws"


def test_stateful_body_generation_consumes_format_inferred_during_fuzzing(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.commit_date_with_link())
    stream = EventStream(
        schema, phases=[PhaseName.FUZZING, PhaseName.STATEFUL_TESTING], modes=[GenerationMode.POSITIVE], max_examples=50
    ).execute()

    stateful_commit_dates = _collect_sent(stream, phase=PhaseName.STATEFUL_TESTING, container="body", name="commitDate")
    assert stateful_commit_dates, "No stateful POST body draws collected"
    iso_matches = [v for v in stateful_commit_dates if error_feedback_apps.ISO_DATETIME.match(v)]
    assert iso_matches, (
        f"None of {len(stateful_commit_dates)} stateful `commitDate` draws match the inferred date-time format; "
        f"first few: {stateful_commit_dates[:5]}"
    )


def test_fuzzing_continues_when_enum_error_names_enclosing_object(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/api/rules": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"rule": {"allOf": [{"$ref": "#/components/schemas/Rule"}]}},
                                    "required": ["rule"],
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "OK"}, "422": {"description": "Invalid"}},
                }
            }
        },
        components={
            "schemas": {
                "Rule": {
                    "type": "object",
                    "properties": {"operator": {"type": "string", "enum": ["=", "contains"]}},
                    "required": ["operator"],
                }
            }
        },
    )

    @app.route("/api/rules", methods=["POST"])
    def rules():
        operator = request.get_json()["rule"]["operator"]
        if operator == "=":
            return jsonify({})
        message = (
            f"Failed to deserialize the JSON body into the target type: rule: unknown variant `{operator}`, "
            "expected `=` or `Contains` at line 1 column 31"
        )
        return message, 422, {"Content-Type": "text/plain; charset=utf-8"}

    stream = EventStream(
        ctx.openapi.load_app_schema(app),
        phases=[PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=5,
    ).execute()

    assert [str(event.value) for event in stream.find_all(events.NonFatalError)] == []
