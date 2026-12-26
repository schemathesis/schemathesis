from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from schemathesis.core.timing import Instant
from schemathesis.core.warnings import SchemathesisWarning
from schemathesis.engine import Status, events
from schemathesis.engine._check_context import collect_check_context_data
from schemathesis.engine.errors import TestingState, deduplicate_errors
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.run import PhaseName
from schemathesis.engine.run.unit._case import record_extra_data_from_recorder
from schemathesis.engine.supervisor import SchedulingDirective

if TYPE_CHECKING:
    from schemathesis.checks import CheckContext
    from schemathesis.config import GenerationConfig
    from schemathesis.engine.context import EngineContext, TransportKwargs
    from schemathesis.schemas import APIOperation


@dataclass(slots=True)
class Scenario:
    """Everything one unit-phase scenario for an operation runs with."""

    operation: APIOperation
    phase: PhaseName
    suite_id: uuid.UUID
    scenario_id: uuid.UUID
    started_at: Instant
    recorder: ScenarioRecorder
    state: TestingState
    check_ctx: CheckContext
    generation: GenerationConfig
    transport_kwargs: TransportKwargs
    continue_on_failure: bool
    # The operation's fuzzing already failed in an earlier cycle of this run.
    failed_before: bool
    # Errors raised while testing cases; reported once the scenario ends.
    errors: list[Exception] = field(default_factory=list)
    # Events to emit once the scenario ends.
    pending_events: list[events.EngineEvent] = field(default_factory=list)

    def non_fatal_error(self, error: Exception, code_sample: str | None = None) -> events.NonFatalError:
        return events.NonFatalError(
            error=error,
            phase=self.phase,
            label=self.operation.label,
            related_to_operation=True,
            code_sample=code_sample,
            case_id=self.state.get_case_id_for(error),
        )

    def finished(
        self, status: Status, skip_reason: str | None, *, skip_warning: SchemathesisWarning | None = None
    ) -> events.ScenarioFinished:
        return events.ScenarioFinished(
            id=self.scenario_id,
            suite_id=self.suite_id,
            phase=self.phase,
            label=self.operation.label,
            recorder=self.recorder,
            status=status,
            elapsed_time=self.started_at.elapsed,
            skip_reason=skip_reason,
            skip_warning=skip_warning,
            is_final=False,
        )


def start_scenario(
    *, operation: APIOperation, ctx: EngineContext, phase: PhaseName, suite_id: uuid.UUID, scenario_id: uuid.UUID
) -> Scenario:
    """Resolve the per-operation configuration a scenario needs and open a fresh error-feedback window."""
    started_at = Instant()
    recorder = ScenarioRecorder(label=operation.label, config=ctx.config.output)
    check_data = collect_check_context_data(operation=operation, ctx=ctx, phase=phase.value)
    # Stopping again on a failure an earlier cycle reported would spend every later cycle resending its input.
    failed_before = phase == PhaseName.FUZZING and operation.label in ctx.failed_operations
    scenario = Scenario(
        operation=operation,
        phase=phase,
        suite_id=suite_id,
        scenario_id=scenario_id,
        started_at=started_at,
        recorder=recorder,
        state=TestingState(),
        check_ctx=check_data.to_check_context(ctx, recorder=recorder, phase=phase),
        generation=ctx.config.generation_for(operation=operation, phase=phase.value),
        transport_kwargs=check_data.transport_kwargs,
        continue_on_failure=failed_before or ctx.config.continue_on_failure_for(operation=operation),
        failed_before=failed_before,
    )
    if phase == PhaseName.FUZZING:
        ctx.behaviors.start_turn(operation.label)
    _checkpoint_error_feedback(ctx)
    return scenario


def _checkpoint_error_feedback(ctx: EngineContext) -> None:
    if ctx.error_feedback is not None:
        ctx.error_feedback.checkpoint()


def finish_scenario(
    scenario: Scenario, ctx: EngineContext, status: Status, skip_reason: str | None
) -> events.ScenarioFinished:
    verdict = ctx.supervisor.verdict(scenario.operation.label)
    # A scenario the supervisor cut short left the operation untested, unless it already found something.
    if verdict.directive is SchedulingDirective.SKIP and status is Status.SUCCESS:
        status, skip_reason = Status.SKIP, verdict.reason
    return scenario.finished(status, skip_reason, skip_warning=verdict.warning)


def iter_closing_events(scenario: Scenario, ctx: EngineContext) -> Iterator[events.EngineEvent]:
    """Yield deferred events and deduplicated errors, then feed what the scenario captured into the resource pool."""
    yield from scenario.pending_events
    for error in deduplicate_errors(scenario.errors):
        yield scenario.non_fatal_error(error)
    record_extra_data_from_recorder(ctx, scenario.operation, scenario.recorder)
