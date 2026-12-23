from __future__ import annotations

import unittest
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING
from warnings import catch_warnings

from schemathesis.config._generation import GenerationConfig
from schemathesis.core.control import SkipTest
from schemathesis.engine import Status, StopReason, events
from schemathesis.engine._baseline import has_new_failures
from schemathesis.engine.context import EngineContext
from schemathesis.engine.control import BudgetExpired
from schemathesis.engine.run import TESTING_PHASES, PhaseName
from schemathesis.engine.run.unit._case import ServerWentAway
from schemathesis.engine.run.unit._errors import classify_test_exception
from schemathesis.engine.run.unit._scenario import Scenario, finish_scenario, iter_closing_events, start_scenario
from schemathesis.generation.hypothesis import add_database_key
from schemathesis.generation.hypothesis.marks import MissingPathParameters
from schemathesis.generation.hypothesis.reporting import ignore_hypothesis_output

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation


def run_test(
    *,
    operation: APIOperation,
    test_function: Callable,
    ctx: EngineContext,
    phase: PhaseName,
    suite_id: uuid.UUID,
    scenario_id: uuid.UUID,
) -> events.EventGenerator:
    errors: list[Exception] = []
    skip_reason = None
    assert phase in TESTING_PHASES
    scenario = start_scenario(operation=operation, ctx=ctx, phase=phase, suite_id=suite_id, scenario_id=scenario_id)
    recorder = scenario.recorder
    state = scenario.state
    generation = scenario.generation
    # Without `continue-on-failure`, Hypothesis stops at a failure and shrinks it, replaying the minimal input last
    recorder.shrinks_failures = not scenario.continue_on_failure and not generation.no_shrink
    non_fatal_error = scenario.non_fatal_error

    pending_events: list[events.EngineEvent] = []
    try:
        setup_hypothesis_database_key(
            test_function, operation, generation=generation, failed_before=scenario.failed_before
        )
        with catch_warnings(record=True), ignore_hypothesis_output():
            try:
                test_function(ctx=ctx, scenario=scenario, errors=errors, pending_events=pending_events)
            except BaseExceptionGroup as group:
                # A stop that cuts off the final replay of found failures arrives as one more failure.
                stops, remaining = group.split((BudgetExpired, ServerWentAway))
                if stops is None:
                    raise
                raise (stops.exceptions[0] if remaining is None else remaining) from None
        # Test body was not executed at all - Hypothesis did not generate any tests, but there is no error
        status = Status.SUCCESS
    except (SkipTest, unittest.case.SkipTest) as exc:
        status = Status.SKIP
        skip_reason = {"Hypothesis has been told to run no examples for this test.": "No examples in schema"}.get(
            str(exc), str(exc)
        )
    except BudgetExpired:
        # Only this operation's share ran out; keep what it produced, errors included.
        status, skip_reason, stored = _settle_stopped(
            scenario, errors, skip_reason=StopReason.MAX_TIME.skip_explanation
        )
        if stored is not None:
            yield stored
    except ServerWentAway:
        status, skip_reason, stored = _settle_stopped(
            scenario, errors, skip_reason=StopReason.SERVER_UNAVAILABLE.skip_explanation
        )
        if stored is not None:
            yield stored
    except KeyboardInterrupt:
        yield scenario.finished(Status.INTERRUPTED, skip_reason)
        yield events.Interrupted(phase=phase)
        return
    except (Exception, BaseExceptionGroup) as exc:
        status, error_events = classify_test_exception(
            exc, operation=operation, state=state, errors=errors, non_fatal_error=non_fatal_error
        )
        yield from error_events

    # Generation may skip the test after a failure was already found.
    if status in (Status.SUCCESS, Status.SKIP) and has_new_failures(recorder, ctx.config.load_baseline()):
        status, skip_reason = Status.FAILURE, None

    missing = MissingPathParameters.get(test_function)
    if missing:
        status = Status.ERROR
        yield non_fatal_error(missing)

    yield from iter_closing_events(scenario, ctx, pending_events=pending_events, errors=errors)

    yield finish_scenario(scenario, ctx, status, skip_reason)


def _settle_stopped(
    scenario: Scenario, errors: list[Exception], *, skip_reason: str | None
) -> tuple[Status, str | None, events.NonFatalError | None]:
    """Status of a scenario the run stopped early, plus the error event of a request that failed before the stop."""
    stored = scenario.state.unrecoverable_network_error
    if stored is not None:
        # A request that timed out or crashed before the stop is still this operation's own finding.
        return Status.ERROR, None, scenario.non_fatal_error(stored.error, code_sample=stored.code_sample)
    if errors:
        return Status.ERROR, None, None
    if not scenario.recorder.has_responses():
        return Status.SKIP, skip_reason, None
    return Status.SUCCESS, None, None


def setup_hypothesis_database_key(
    test: Callable, operation: APIOperation, generation: GenerationConfig, *, failed_before: bool
) -> None:
    """Give each API operation its own Hypothesis database entries, or disable the database when set to `none`."""
    # Continuing past a known failure, its replay would not fail and Hypothesis would delete it from the database.
    if failed_before or (generation.database is not None and generation.database.lower() == "none"):
        test._hypothesis_internal_database_key = None  # type: ignore[attr-defined]
        return
    # Hypothesis-decorated tests expose the wrapped test as `hypothesis.inner_test`.
    add_database_key(test.hypothesis.inner_test, operation.label)  # type: ignore[attr-defined]
