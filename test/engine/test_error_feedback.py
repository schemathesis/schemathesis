from __future__ import annotations

from flask import jsonify, request

from schemathesis.engine import events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from test.apps.catalog.openapi import error_feedback as error_feedback_apps
from test.utils import EventStream


def _collect_body_dates(stream, *, phase) -> list[str]:
    values: list[str] = []
    for event in stream.events:
        if isinstance(event, events.ScenarioFinished) and event.phase == phase:
            for case_node in event.recorder.cases.values():
                body = case_node.value.body
                if isinstance(body, dict) and isinstance(body.get("commitDate"), str):
                    values.append(body["commitDate"])
    return values


def _collect_query_tokens(stream, *, phase) -> list[str]:
    values: list[str] = []
    for event in stream.events:
        if isinstance(event, events.ScenarioFinished) and event.phase == phase:
            for case_node in event.recorder.cases.values():
                query = case_node.value.query
                if isinstance(query, dict) and isinstance(query.get("token"), str):
                    values.append(query["token"])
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

    fuzzing_commit_dates = _collect_body_dates(stream, phase=PhaseName.FUZZING)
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

    fuzzing_token_values = _collect_query_tokens(stream, phase=PhaseName.FUZZING)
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


def test_stale_body_example_evicted_in_coverage_after_examples_observations(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.commit_date_with_examples())
    stream = EventStream(
        schema, phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE], modes=[GenerationMode.POSITIVE], max_examples=20
    ).execute()

    coverage_commit_dates = _collect_body_dates(stream, phase=PhaseName.COVERAGE)
    assert coverage_commit_dates, "No coverage body draws collected"
    stale = [v for v in coverage_commit_dates if v in error_feedback_apps.STALE_DATES]
    assert not stale, f"Stale `commitDate`: {len(stale)}/{len(coverage_commit_dates)} coverage draws"


def test_stale_property_example_evicted_in_coverage_after_examples_observations(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.commit_date_with_property_example())
    stream = EventStream(
        schema, phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE], modes=[GenerationMode.POSITIVE], max_examples=20
    ).execute()

    coverage_commit_dates = _collect_body_dates(stream, phase=PhaseName.COVERAGE)
    assert coverage_commit_dates, "No coverage body draws collected"
    stale = [v for v in coverage_commit_dates if v == "dd-MM-yyyy"]
    assert not stale, f"Stale `commitDate`: {len(stale)}/{len(coverage_commit_dates)} coverage draws"


def test_stale_query_example_evicted_in_coverage_after_examples_observations(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.token_with_examples())
    stream = EventStream(
        schema, phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE], modes=[GenerationMode.POSITIVE], max_examples=20
    ).execute()

    coverage_token_values = _collect_query_tokens(stream, phase=PhaseName.COVERAGE)
    assert coverage_token_values, "No coverage query draws collected"
    stale = [v for v in coverage_token_values if v in error_feedback_apps.STALE_TOKENS]
    assert not stale, f"Stale `token`: {len(stale)}/{len(coverage_token_values)} coverage draws"


def test_stateful_body_generation_consumes_format_inferred_during_fuzzing(ctx):
    schema = ctx.openapi.load_app_schema(error_feedback_apps.commit_date_with_link())
    stream = EventStream(
        schema, phases=[PhaseName.FUZZING, PhaseName.STATEFUL_TESTING], modes=[GenerationMode.POSITIVE], max_examples=50
    ).execute()

    stateful_commit_dates = _collect_body_dates(stream, phase=PhaseName.STATEFUL_TESTING)
    assert stateful_commit_dates, "No stateful POST body draws collected"
    iso_matches = [v for v in stateful_commit_dates if error_feedback_apps.ISO_DATETIME.match(v)]
    assert iso_matches, (
        f"None of {len(stateful_commit_dates)} stateful `commitDate` draws match the inferred date-time format; "
        f"first few: {stateful_commit_dates[:5]}"
    )
