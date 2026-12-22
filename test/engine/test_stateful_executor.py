from __future__ import annotations

import threading

import hypothesis
import pytest
from hypothesis import strategies as st

import schemathesis
from schemathesis.config import HealthCheck, SchemathesisConfig
from schemathesis.core.errors import AuthenticationError
from schemathesis.engine import Status
from schemathesis.engine.context import EngineContext
from schemathesis.engine.errors import TestingState
from schemathesis.engine.run.stateful._executor import (
    _classify_suite_error,
    _get_hypothesis_settings_kwargs_override,
)
from schemathesis.engine.run.stateful.context import StatefulContext
from schemathesis.generation.stateful.state_machine import DEFAULT_STATE_MACHINE_SETTINGS
from test.utils import run_given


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

    status, _, emitted = _classify_suite_error(KeyboardInterrupt(), ctx=None, engine=engine, state=None, settings=None)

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


@pytest.mark.hypothesis_nested
def test_replay_drawing_differently_is_not_a_suite_error(ctx):
    # Values learned from responses change what Hypothesis draws when it replays a scenario.
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    engine = EngineContext(schema=schema, stop_event=threading.Event())

    assert _classify_suite_error(
        _inconsistent_replay_error(),
        ctx=StatefulContext(),
        engine=engine,
        state=TestingState(),
        settings=DEFAULT_STATE_MACHINE_SETTINGS,
    ) == (Status.SUCCESS, True, [])


@pytest.mark.hypothesis_nested
def test_replay_drawing_differently_after_the_failure_limit_ends_the_phase(ctx):
    schema = schemathesis.openapi.from_url(ctx.openapi.apps.users_crud().schema_url)
    engine = EngineContext(schema=schema, stop_event=threading.Event())
    engine.control.reach_failure_limit()

    assert _classify_suite_error(
        _inconsistent_replay_error(),
        ctx=StatefulContext(),
        engine=engine,
        state=TestingState(),
        settings=DEFAULT_STATE_MACHINE_SETTINGS,
    ) == (Status.SUCCESS, False, [])


def test_nested_authentication_errors_are_reported_once_each():
    def error(message):
        return AuthenticationError("Provider", "get", message)

    group = ExceptionGroup("rules", [error("expired"), ExceptionGroup("replay", [error("expired"), error("locked")])])
    status, retry, emitted = _classify_suite_error(group, ctx=None, engine=None, state=None, settings=None)

    assert (status, retry) == (Status.ERROR, False)
    assert [str(event.value) for event in emitted] == [str(error("expired")), str(error("locked"))]
