from __future__ import annotations

import pytest
from flask import jsonify

import schemathesis
from schemathesis.core.warnings import SchemathesisWarning
from schemathesis.engine import Status, events
from schemathesis.engine.run import PhaseName
from schemathesis.engine.supervisor import (
    SKIP_AFTER_UNSERVED_RESPONSES,
    SchedulingDirective,
    Supervisor,
)
from schemathesis.generation import GenerationMode
from schemathesis.generation.stateful.control import TransitionController
from schemathesis.specs.openapi.stateful import ApiTransitions
from test.apps.catalog.grpc.descriptors import load
from test.apps.catalog.openapi import supervisor
from test.utils import EventStream


@pytest.mark.parametrize(
    ("recorded", "expected_directive", "expected_warning"),
    [
        ((), SchedulingDirective.RUN, None),
        (
            tuple((405, False) for _ in range(SKIP_AFTER_UNSERVED_RESPONSES)),
            SchedulingDirective.SKIP,
            SchemathesisWarning.METHOD_NOT_ALLOWED,
        ),
        (
            tuple((405, False) for _ in range(SKIP_AFTER_UNSERVED_RESPONSES - 1)),
            SchedulingDirective.RUN,
            None,
        ),
        # One non-405 response cancels the streak for good, so operations returning 400 on some inputs stay queued.
        (
            ((200, False), *((405, False) for _ in range(SKIP_AFTER_UNSERVED_RESPONSES * 5))),
            SchedulingDirective.RUN,
            None,
        ),
        (
            ((400, False), *((405, False) for _ in range(SKIP_AFTER_UNSERVED_RESPONSES * 5))),
            SchedulingDirective.RUN,
            None,
        ),
        (tuple((200, False) for _ in range(10)), SchedulingDirective.RUN, None),
        (
            tuple((405, True) for _ in range(SKIP_AFTER_UNSERVED_RESPONSES * 5)),
            SchedulingDirective.RUN,
            None,
        ),
    ],
    ids=[
        "unknown-op-defaults-to-run",
        "consecutive-405s-flip-to-skip",
        "below-threshold-stays-run",
        "any-200-permanently-cancels-streak",
        "any-400-permanently-cancels-streak",
        "all-non-405-stays-run",
        "documented-405-is-not-evidence",
    ],
)
def test_verdict(recorded, expected_directive, expected_warning):
    supervisor = Supervisor()
    label = "POST /target"
    for status_code, is_documented_status in recorded:
        supervisor.record_response(
            operation_label=label,
            status_code=status_code,
            is_documented_status=is_documented_status,
        )
    verdict = supervisor.verdict(label)
    assert verdict.directive is expected_directive
    assert verdict.warning is expected_warning


def test_verdict_keeps_the_count_it_was_issued_at():
    supervisor = Supervisor()
    for _ in range(SKIP_AFTER_UNSERVED_RESPONSES + 2):
        supervisor.record_response(operation_label="POST /missing", status_code=405)
    assert supervisor.verdict("POST /missing").reason == (
        f"Skipped after {SKIP_AFTER_UNSERVED_RESPONSES} consecutive `405 Method Not Allowed` responses"
    )


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        (1, "+ consecutive `405 Method Not Allowed` responses (restored from cache)"),
        (SKIP_AFTER_UNSERVED_RESPONSES, " consecutive `405 Method Not Allowed` responses"),
    ],
    ids=["below-threshold", "already-skipped"],
)
def test_cached_skip_applies_unless_the_run_already_decided(recorded, expected):
    supervisor = Supervisor()
    for _ in range(recorded):
        supervisor.record_response(operation_label="POST /missing", status_code=405)
    supervisor.restore_method_not_allowed_skip("POST /missing")
    assert supervisor.verdict("POST /missing").reason == f"Skipped after {SKIP_AFTER_UNSERVED_RESPONSES}{expected}"


def test_each_operation_tracked_independently():
    supervisor = Supervisor()
    for _ in range(SKIP_AFTER_UNSERVED_RESPONSES):
        supervisor.record_response(operation_label="POST /missing", status_code=405)
    supervisor.record_response(operation_label="GET /items", status_code=200)
    assert supervisor.verdict("POST /missing").directive is SchedulingDirective.SKIP
    assert supervisor.verdict("GET /items").directive is SchedulingDirective.RUN


def _supervisor_with_skipped(label: str) -> Supervisor:
    supervisor = Supervisor()
    for _ in range(SKIP_AFTER_UNSERVED_RESPONSES):
        supervisor.record_response(operation_label=label, status_code=405)
    assert supervisor.verdict(label).directive is SchedulingDirective.SKIP
    return supervisor


def test_controller_allow_transition_rejects_supervisor_skip_target():
    controller = TransitionController(ApiTransitions(), roots=frozenset())
    controller.supervisor = _supervisor_with_skipped("POST /skipped")
    assert controller.allow_transition("POST /alive", "POST /skipped") is False
    assert controller.allow_transition("POST /alive", "POST /other") is True


def test_controller_allow_root_transition_rejects_supervisor_skip_source():
    controller = TransitionController(ApiTransitions(), roots=frozenset())
    controller.supervisor = _supervisor_with_skipped("POST /skipped")
    assert controller.allow_root_transition("POST /skipped", bundles={}, has_dependent_step=lambda: False) is False
    assert controller.allow_root_transition("POST /alive", bundles={}, has_dependent_step=lambda: False) is True


def test_controller_without_supervisor_allows_everything():
    controller = TransitionController(ApiTransitions(), roots=frozenset())
    assert controller.supervisor is None
    assert controller.allow_transition("POST /a", "POST /b") is True
    assert controller.allow_root_transition("POST /a", bundles={}, has_dependent_step=lambda: False) is True


def test_controller_supervisor_does_not_block_run_verdicts():
    controller = TransitionController(ApiTransitions(), roots=frozenset())
    supervisor = Supervisor()
    for _ in range(SKIP_AFTER_UNSERVED_RESPONSES - 1):
        supervisor.record_response(operation_label="POST /seen", status_code=405)
    assert supervisor.verdict("POST /seen").directive is SchedulingDirective.RUN
    controller.supervisor = supervisor
    assert controller.allow_transition("POST /alive", "POST /seen") is True
    assert controller.allow_root_transition("POST /seen", bundles={}, has_dependent_step=lambda: False) is True


def method_not_allowed_schema(ctx):
    return schemathesis.openapi.from_url(ctx.openapi.apps.unimplemented_method().schema_url)


def unimplemented_schema(ctx):
    # The server leaves `Scalars` unimplemented, so it returns UNIMPLEMENTED.
    return load(ctx.grpc.apps.envelope()).include(name=["types.Types/Scalars", "types.Types/Envelope"])


@pytest.mark.parametrize(
    ("load_schema", "missing", "served", "warning", "status"),
    [
        (
            method_not_allowed_schema,
            "POST /missing",
            "GET /items",
            SchemathesisWarning.METHOD_NOT_ALLOWED,
            "405 Method Not Allowed",
        ),
        (
            unimplemented_schema,
            "types.Types/Scalars",
            "types.Types/Envelope",
            SchemathesisWarning.NOT_SERVED,
            "UNIMPLEMENTED",
        ),
    ],
    ids=["method-not-allowed", "unimplemented"],
)
def test_unserved_operation_skipped_in_later_phases(ctx, load_schema, missing, served, warning, status):
    schema = load_schema(ctx)
    stream = EventStream(
        schema,
        phases=[PhaseName.EXAMPLES, PhaseName.COVERAGE, PhaseName.FUZZING],
        modes=[GenerationMode.POSITIVE],
        max_examples=10,
    ).execute()

    fuzzing_missing_skipped = 0
    fuzzing_missing_ran = 0
    fuzzing_served_ran = 0
    missing_outcomes = []
    skip_reasons: dict[str, str | None] = {}
    for event in stream.events:
        if not isinstance(event, events.ScenarioFinished):
            continue
        if event.label == missing and event.recorder.has_responses():
            missing_outcomes.append((event.status, event.skip_warning))
        if event.skip_warning is warning and event.label is not None:
            skip_reasons[event.label] = event.skip_reason
        if event.phase is not PhaseName.FUZZING:
            continue
        if event.label == missing:
            if event.status is Status.SKIP:
                fuzzing_missing_skipped += 1
            else:
                fuzzing_missing_ran += 1
        elif event.label == served and event.status is not Status.SKIP:
            fuzzing_served_ran += 1

    assert fuzzing_missing_ran == 0, f"Expected {missing} fuzzing to be entirely skipped, but {fuzzing_missing_ran} ran"
    assert fuzzing_missing_skipped >= 1, f"Expected at least one synthetic SKIP event for {missing} in fuzzing"
    assert fuzzing_served_ran > 0, f"Expected {served} fuzzing to run normally, got {fuzzing_served_ran}"
    assert missing_outcomes[-1] == (Status.SKIP, warning)
    assert skip_reasons == {missing: f"Skipped after {SKIP_AFTER_UNSERVED_RESPONSES} consecutive `{status}` responses"}


def test_baked_cases_short_circuit_after_supervisor_fires(ctx):
    # Pre-built coverage cases past the supervisor's fire point must skip the server call.
    api = ctx.openapi.apps.unimplemented_method()
    store = api.wsgi_app.config["store"]
    schema = schemathesis.openapi.from_url(api.schema_url)
    EventStream(
        schema, phases=[PhaseName.COVERAGE, PhaseName.FUZZING], modes=[GenerationMode.POSITIVE], max_examples=50
    ).execute()

    assert store.hits["missing"] >= SKIP_AFTER_UNSERVED_RESPONSES, (
        f"streak threshold should have been reached; got {store.hits['missing']} hits"
    )
    # Without the short-circuit: 50 Fuzzing examples + Coverage mutations would all run.
    assert store.hits["missing"] <= SKIP_AFTER_UNSERVED_RESPONSES + 5, (
        f"Expected server calls bounded after supervisor fires; got {store.hits['missing']} hits"
    )
    assert store.hits["items"] > 0, "GET /items should still be exercised"


def test_stateful_skips_supervisor_blocked_operations(ctx):
    # Stateful testing must never pick an operation with a SKIP verdict as a transition target.
    api = ctx.openapi.serve(supervisor.linked_with_unimplemented_method())
    store = api.wsgi_app.config["store"]
    schema = schemathesis.openapi.from_url(api.schema_url)
    stream = EventStream(
        schema,
        phases=[PhaseName.COVERAGE, PhaseName.STATEFUL_TESTING],
        modes=[GenerationMode.POSITIVE],
        max_examples=20,
    ).execute()

    missing_hits_pre_stateful = 0
    saw_stateful_finish = False
    for event in stream.events:
        if isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.STATEFUL_TESTING:
            missing_hits_pre_stateful = store.hits["missing"]
        if isinstance(event, events.PhaseFinished) and event.phase.name == PhaseName.STATEFUL_TESTING:
            saw_stateful_finish = True

    assert saw_stateful_finish, "Stateful phase did not run"
    assert missing_hits_pre_stateful >= SKIP_AFTER_UNSERVED_RESPONSES, (
        f"streak should have triggered before Stateful started; got {missing_hits_pre_stateful} pre-Stateful hits"
    )
    stateful_missing_hits = store.hits["missing"] - missing_hits_pre_stateful
    assert stateful_missing_hits == 0, (
        f"Stateful sent {stateful_missing_hits} requests to POST /missing despite the SKIP verdict"
    )
    assert store.hits["items_id"] > 0, "Stateful did not chain GET /items/{itemId} from the link"


def test_stateful_only_run_stops_calling_persistently_405_operations(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                        "required": ["id"],
                                    }
                                }
                            },
                            "links": {
                                "DeleteItem": {
                                    "operationId": "deleteItem",
                                    "parameters": {"itemId": "$response.body#/id"},
                                }
                            },
                        }
                    }
                }
            },
            "/items/{itemId}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer"})],
                    "responses": {"204": {"description": "Deleted"}},
                }
            },
        }
    )
    hits = {"delete": 0}

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": 1}), 201

    @app.route("/items/<item_id>", methods=["DELETE"])
    def delete_item(item_id):
        hits["delete"] += 1
        return jsonify({"error": "Method Not Allowed"}), 405

    schema = ctx.openapi.load_app_schema(app)
    EventStream(schema, phases=[PhaseName.STATEFUL_TESTING], modes=[GenerationMode.POSITIVE], max_examples=50).execute()

    assert hits["delete"] == SKIP_AFTER_UNSERVED_RESPONSES


def test_operation_showing_nothing_new_is_held_back_once_it_was_accepted(ctx, run_clock):
    operation = {"get": {"responses": {"200": {"description": "OK"}, "400": {"description": "Refused"}}}}
    app = ctx.openapi.make_flask_app({"/accepted": operation, "/refused": operation})

    @app.route("/accepted")
    def accepted():
        return jsonify({"state": "ready"})

    @app.route("/refused")
    def refused():
        return jsonify({"error": "Bad request"}), 400

    # The time limit makes fuzzing pass over the operations again and again.
    schema = ctx.openapi.load_app_schema(app)
    run_clock.advance_on_responses(seconds=1)
    stream = EventStream(
        schema,
        phases=[PhaseName.FUZZING],
        max_examples=2,
        max_time=60,
    ).execute()

    held_back = {
        event.recorder.label
        for event in stream.find_all(events.ScenarioFinished)
        if event.skip_reason == "No new behavior in recent passes"
    }
    assert held_back == {"GET /accepted"}


def test_operation_never_accepted_gets_valid_only_fuzzing_turns(ctx):
    operation = {
        "get": {
            "parameters": [{"name": "limit", "in": "query", "required": True, "schema": {"type": "integer"}}],
            "responses": {"200": {"description": "OK"}, "400": {"description": "Refused"}},
        }
    }
    app = ctx.openapi.make_flask_app({"/accepted": operation, "/refused": operation})

    @app.route("/accepted")
    def accepted():
        return jsonify({"state": "ready"})

    @app.route("/refused")
    def refused():
        return jsonify({"error": "Bad request"}), 400

    # The time limit makes fuzzing pass over the operations again and again.
    stream = EventStream(
        ctx.openapi.load_app_schema(app),
        phases=[PhaseName.FUZZING],
        max_examples=20,
        max_time=3,
    ).execute()

    valid_only = {
        event.recorder.label
        for event in stream.find_all(events.ScenarioFinished)
        if len(event.recorder.cases) >= 10
        and all(node.value.meta.generation.mode == GenerationMode.POSITIVE for node in event.recorder.cases.values())
    }
    assert valid_only == {"GET /refused"}
