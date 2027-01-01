from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from schemathesis.auths import set_learned_on_case, switch_to_assigned_user
from schemathesis.core.errors import AuthenticationError
from schemathesis.core.failures import Failure, FailureGroup
from schemathesis.core.time_budget import BudgetExpired
from schemathesis.engine import Status, StopReason, events
from schemathesis.engine._baseline import has_new_failures
from schemathesis.engine.errors import UnexpectedError
from schemathesis.engine.run import PhaseName
from schemathesis.engine.run.unit._case import (
    ServerWentAway,
    raise_if_stopped,
    run_one_case,
)
from schemathesis.engine.run.unit._errors import (
    translate_iteration_exception,
)
from schemathesis.engine.run.unit._scenario import finish_scenario, iter_closing_events, start_scenario
from schemathesis.generation.drivers import CoverageGenerator, GenerationProblems
from schemathesis.generation.hypothesis.reporting import ignore_hypothesis_output
from schemathesis.generation.meta import CoverageScenario, coverage_scenario

if TYPE_CHECKING:
    from schemathesis.engine.context import EngineContext
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation.case import Case
    from schemathesis.generation.drivers import CaseGenerator
    from schemathesis.schemas import APIOperation

_NO_CASES_REASONS = {
    PhaseName.EXAMPLES: "No examples in schema",
    PhaseName.COVERAGE: "No coverage cases could be generated",
}


@dataclass(slots=True)
class HeldBackCases:
    """Coverage cases of one operation sent after every other coverage case."""

    operation: APIOperation
    cases: list[Case]
    problems: GenerationProblems = field(default_factory=GenerationProblems)

    def __iter__(self) -> Iterator[Case]:
        return iter(self.cases)


def run_driver(
    *,
    generator: CaseGenerator,
    ctx: EngineContext,
    phase: PhaseName,
    suite_id: uuid.UUID,
    scenario_id: uuid.UUID,
) -> events.EventGenerator:
    """Drive a progressive case generator directly, one case at a time."""
    scenario = start_scenario(
        operation=generator.operation, ctx=ctx, phase=phase, suite_id=suite_id, scenario_id=scenario_id
    )
    operation = scenario.operation
    recorder = scenario.recorder
    continue_on_failure = scenario.continue_on_failure
    non_fatal_error = scenario.non_fatal_error

    status = Status.SUCCESS
    any_case_ran = False
    any_case_errored = False
    budget_expired = False
    server_went_away = False
    try:
        # Silence Hypothesis stderr chatter so it doesn't leak into the engine's event stream.
        with ignore_hypothesis_output():
            held_back: list[Case] = []
            holds_back = not isinstance(generator, HeldBackCases)
            for case in generator:
                # Read the stop reason once: a second clock read could pass the deadline and fake an interrupt.
                raise_if_stopped(ctx.stop_reason)
                # A server may not survive these, so they must not cut off the cases of other operations.
                if holds_back and coverage_scenario(case) is CoverageScenario.OVERSIZED_STRING:
                    held_back.append(case)
                    continue
                # Examples and held-back cases are generated before any is sent, so what earlier responses taught
                # about auth is applied here.
                set_learned_on_case(case)
                switch_to_assigned_user(case)
                any_case_ran = True
                try:
                    run_one_case(case=case, ctx=ctx, scenario=scenario)
                except UnexpectedError:
                    # Already in `scenario.errors`; later cases still run and their errors surface together.
                    any_case_errored = True
                    continue
                except (FailureGroup, Failure):
                    # Cases that follow what the API asked for may reach what the rejected one could not.
                    if not (isinstance(generator, CoverageGenerator) and generator.will_rebuild):
                        raise
                    status = Status.FAILURE
            # A scenario cut short drops them, like any other case it never reached.
            if held_back:
                ctx.held_back_cases[operation.label] = held_back
    except (FailureGroup, Failure):
        status = Status.FAILURE
    except BudgetExpired:
        budget_expired = True
    except ServerWentAway:
        server_went_away = True
        stored = scenario.state.unrecoverable_network_error
        if stored is not None:
            # A crash caught before the outage was confirmed is still this operation's own finding.
            status = Status.ERROR
            yield non_fatal_error(stored.error, code_sample=stored.code_sample)
    except KeyboardInterrupt:
        yield scenario.finished(Status.INTERRUPTED, None)
        raise
    except AuthenticationError as exc:
        status = Status.ERROR
        yield non_fatal_error(exc)
    except Exception as exc:
        status = Status.ERROR
        yield translate_iteration_exception(
            exc,
            operation=operation,
            state=scenario.state,
            non_fatal_error=non_fatal_error,
        )

    status, skip_reason = _final_status(
        status,
        phase=phase,
        any_case_ran=any_case_ran,
        any_case_errored=any_case_errored,
        budget_expired=budget_expired,
        server_went_away=server_went_away,
        recorder=recorder,
    )
    if status == Status.SUCCESS and continue_on_failure and has_new_failures(recorder, ctx.config.load_baseline()):
        status = Status.FAILURE

    # Errors recorded during pre-iteration setup.
    for deferred_error in generator.problems.deferred_errors:
        status = Status.ERROR
        yield non_fatal_error(deferred_error)

    yield from iter_closing_events(scenario, ctx)

    yield finish_scenario(scenario, ctx, status, skip_reason)


def _final_status(
    status: Status,
    *,
    phase: PhaseName,
    any_case_ran: bool,
    any_case_errored: bool,
    budget_expired: bool,
    server_went_away: bool,
    recorder: ScenarioRecorder,
) -> tuple[Status, str | None]:
    """Turn a scenario that raised nothing into a skip or an error when its cases did not run cleanly."""
    if status != Status.SUCCESS:
        return status, None
    if not any_case_ran:
        return Status.SKIP, StopReason.MAX_TIME.skip_explanation if budget_expired else _NO_CASES_REASONS[phase]
    if any_case_errored:
        return Status.ERROR, None
    if server_went_away and not recorder.has_responses():
        return Status.SKIP, StopReason.SERVER_UNAVAILABLE.skip_explanation
    if budget_expired and not recorder.has_responses():
        return Status.SKIP, StopReason.MAX_TIME.skip_explanation
    return status, None
