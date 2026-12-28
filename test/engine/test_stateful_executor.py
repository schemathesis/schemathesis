from __future__ import annotations

import itertools
import queue
import threading

import hypothesis
import pytest
from hypothesis import strategies as st

import schemathesis
from schemathesis.config import HealthCheck, SchemathesisConfig
from schemathesis.core.errors import AuthenticationError
from schemathesis.engine import Status, events
from schemathesis.engine.context import EngineContext
from schemathesis.engine.run import PhaseName
from schemathesis.engine.run.stateful._executor import (
    _classify_suite_error,
    _get_hypothesis_settings_kwargs_override,
)
from schemathesis.engine.run.stateful.context import StatefulContext
from schemathesis.generation.stateful.state_machine import DEFAULT_STATE_MACHINE_SETTINGS
from test.utils import EventStream, run_given


# Naming a subset of health checks must not re-enable the ones stateful testing suppresses by default.
def test_narrow_suppress_health_check_keeps_stateful_suppression():
    config = SchemathesisConfig()
    config.update(suppress_health_check=[HealthCheck.filter_too_much], max_failures=None)
    settings = config.projects.default.get_hypothesis_settings(phase="stateful")

    assert set(
        hypothesis.settings(settings, **_get_hypothesis_settings_kwargs_override(settings)).suppress_health_check
    ) == set(DEFAULT_STATE_MACHINE_SETTINGS.suppress_health_check)


# Replaying saved scenarios re-sends requests a live API already responded to differently.
@pytest.mark.parametrize(
    ("generation", "expected"),
    [
        ({}, {hypothesis.Phase.explicit, hypothesis.Phase.generate, hypothesis.Phase.target, hypothesis.Phase.shrink}),
        ({"no-shrink": True}, {hypothesis.Phase.explicit, hypothesis.Phase.generate, hypothesis.Phase.target}),
        (
            {"database": "none"},
            {hypothesis.Phase.explicit, hypothesis.Phase.generate, hypothesis.Phase.target, hypothesis.Phase.shrink},
        ),
    ],
    ids=["default", "no-shrink", "no-database"],
)
def test_stateful_skips_replaying_saved_scenarios(generation, expected):
    config = SchemathesisConfig.from_dict({"generation": generation})
    settings = config.projects.default.get_hypothesis_settings(phase="stateful")

    assert set(hypothesis.settings(settings, **_get_hypothesis_settings_kwargs_override(settings)).phases) == expected


def test_user_interrupt_after_the_deadline_is_not_a_clean_finish(ctx):
    # Ctrl-C and a spent budget both stop the suite; only the budget means "keep what you have".
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    engine = EngineContext(schema=schema, stop_event=threading.Event(), max_time=0)
    engine.stop()

    status, _, emitted = _classify_suite_error(KeyboardInterrupt(), ctx=None, engine=engine, settings=None)

    assert status == Status.INTERRUPTED
    assert emitted


def _inconsistent_replay_error() -> AssertionError:
    calls = []

    def rejects_first_value(value):
        calls.append(value)
        return len(calls) > 1

    try:

        @run_given(
            st.tuples(st.booleans().filter(rejects_first_value), st.integers()),
            max_examples=10,
            derandomize=True,
            phases=[hypothesis.Phase.generate, hypothesis.Phase.shrink],
        )
        def always_fails(value):
            raise ValueError(value)
    except AssertionError as exc:
        return exc
    raise AssertionError("Hypothesis replayed the shrunk example without diverging")


@pytest.mark.parametrize("is_limit_reached", [False, True], ids=["below-failure-limit", "at-failure-limit"])
@pytest.mark.hypothesis_nested
def test_replay_drawing_differently_is_not_a_suite_error(ctx, is_limit_reached):
    # Values learned from responses change what Hypothesis draws when it replays a scenario.
    schema = schemathesis.openapi.from_url(ctx.openapi.apps.users_crud().schema_url)
    engine = EngineContext(schema=schema, stop_event=threading.Event())
    if is_limit_reached:
        engine.control.reach_failure_limit()

    status, is_retried, errors = _classify_suite_error(
        _inconsistent_replay_error(),
        ctx=StatefulContext(event_queue=queue.Queue()),
        engine=engine,
        settings=DEFAULT_STATE_MACHINE_SETTINGS,
    )
    assert (status, is_retried, errors) == (Status.SUCCESS, not is_limit_reached, [])


# Hypothesis raises only the failure, which ends the suite, or nothing when the error does not repeat.
@pytest.mark.parametrize(
    "later",
    [[None], [ValueError("boom")]],
    ids=["error-once", "error-repeats"],
)
def test_check_error_before_a_failure_is_reported_once(ctx, later):
    outcomes = itertools.chain([ValueError("boom"), AssertionError("always fails")], itertools.cycle(later))

    @schemathesis.check
    def custom(ctx, response, case):
        outcome = next(outcomes)
        if outcome is not None:
            raise outcome

    stream = EventStream(
        schemathesis.openapi.from_url(ctx.openapi.apps.users_crud().schema_url),
        checks=[custom],
        phases=[PhaseName.STATEFUL_TESTING],
        max_examples=5,
    ).execute()

    assert [str(event.value) for event in stream.find_all(events.NonFatalError)] == ["boom"]
    assert (
        stream.find(events.PhaseFinished, phase=lambda phase: phase.name == PhaseName.STATEFUL_TESTING).status
        == Status.ERROR
    )


def test_nested_authentication_errors_are_reported_once_each():
    def error(message):
        return AuthenticationError("Provider", "get", message)

    group = ExceptionGroup("rules", [error("expired"), ExceptionGroup("replay", [error("expired"), error("locked")])])
    status, retry, emitted = _classify_suite_error(group, ctx=None, engine=None, settings=None)

    assert (status, retry) == (Status.ERROR, False)
    assert [str(event.value) for event in emitted] == [str(error("expired")), str(error("locked"))]
