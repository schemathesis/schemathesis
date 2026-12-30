from __future__ import annotations

import uuid
import warnings
from functools import partial
from queue import Queue
from typing import TYPE_CHECKING

from hypothesis.errors import InvalidArgument
from jsonschema_rs import ValidationError

from schemathesis.config import CoveragePhaseConfig, ExamplesPhaseConfig, FuzzingPhaseConfig, OperationOrdering
from schemathesis.core.errors import (
    AuthenticationError,
    HookExecutionError,
    InvalidRegexPattern,
    InvalidSchema,
    UnexpectedExit,
    is_regex_validation_error,
)
from schemathesis.core.result import Err, Ok, Result
from schemathesis.core.spec import Scheduler
from schemathesis.core.time_budget import BudgetExpired
from schemathesis.engine import Status, StopReason, events
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.run import (
    UNIT_PHASES,
    PhaseName,
    PhaseProgress,
    deferred_interrupt,
    drain_events,
    report_outage,
    running_workers,
)
from schemathesis.engine.run.unit._direct_executor import HeldBackCases, run_driver
from schemathesis.engine.run.unit._layered_scheduler import LayeredScheduler
from schemathesis.engine.run.unit._pool import WORKER_FINISHED, DefaultScheduler, create_workers, split_results
from schemathesis.engine.supervisor import SchedulingDirective, Verdict
from schemathesis.generation import overrides
from schemathesis.generation.drivers import CaseGenerator, build_coverage_generator, build_examples_generator
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.hypothesis.builder import HypothesisTestConfig, HypothesisTestMode
from schemathesis.generation.hypothesis.reporting import ignore_hypothesis_output
from schemathesis.generation.modes import GenerationMode

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from schemathesis.config import PhasesConfig
    from schemathesis.engine.context import EngineContext
    from schemathesis.engine.run import Phase
    from schemathesis.generation.case import Case
    from schemathesis.generation.overrides import Override
    from schemathesis.schemas import APIOperation

EVENT_QUEUE_TIMEOUT = 0.1


def _create_scheduler(
    engine: EngineContext, phase: Phase, *, only: frozenset[str] | None = None
) -> tuple[Scheduler, int]:
    """Create the appropriate scheduler and count the entries it will hand out."""
    operations: list[Result[APIOperation, InvalidSchema]] = list(engine.schema.get_all_operations())
    operations = [item for item in operations if not isinstance(item, Ok) or item.ok().is_testable_in(phase.name)]
    if only is not None:
        operations = [item for item in operations if isinstance(item, Ok) and item.ok().label in only]
    # Entries the schema could not produce never take a share, so counting them shrinks every other one.
    engine.reset_operation_slices(total_operations=sum(1 for item in operations if isinstance(item, Ok)))
    return _order_operations(engine, phase, operations), len(operations)


def _order_operations(
    engine: EngineContext, phase: Phase, operations: list[Result[APIOperation, InvalidSchema]]
) -> Scheduler:
    if _keeps_schema_order(engine, phase):
        return DefaultScheduler(operations=operations)
    successes, errors = split_results(operations)
    return _scheduler_for_layers(engine.schema.get_operation_layers(successes), operations, errors)


def _keeps_schema_order(engine: EngineContext, phase: Phase) -> bool:
    phase_config = engine.config.phases.get_by_name(name=phase.name.value)
    assert isinstance(phase_config, (FuzzingPhaseConfig, CoveragePhaseConfig, ExamplesPhaseConfig))
    return phase_config.operation_ordering == OperationOrdering.NONE


def _scheduler_for_layers(
    layers: list[list[APIOperation]],
    operations: list[Result[APIOperation, InvalidSchema]],
    errors: list[InvalidSchema],
) -> Scheduler:
    if not layers:
        return DefaultScheduler(operations=operations)
    if len(layers) == 1:
        return DefaultScheduler(
            operations=[*(Ok(operation) for operation in layers[0]), *(Err(error) for error in errors)]
        )
    return LayeredScheduler(layers, errors=errors)


def execute(
    engine: EngineContext,
    phase: Phase,
    *,
    only: frozenset[str] | None = None,
    held_back: Mapping[str, list[Case]] | None = None,
) -> events.EventGenerator:
    """Run one unit-test phase; worker threads pull operations from the scheduler and test them.

    With `held_back`, each coverage operation sends these cases instead of generating its own.
    """
    try:
        scheduler, total_entries = _create_scheduler(engine, phase, only=only)
    except HookExecutionError as exc:
        yield from events.fail_phase(phase, exc, label=f"`{exc.hook_name}` hook")
        return

    suite_started = events.SuiteStarted(phase=phase.name)

    yield suite_started

    progress = PhaseProgress()

    event_queue: Queue = Queue()
    workers = create_workers(
        # A worker beyond the entry count would find nothing to run, yet its thread still costs memory.
        min(engine.config.workers, total_entries),
        partial(
            worker_task,
            event_queue=event_queue,
            scheduler=scheduler,
            ctx=engine,
            phase=phase.name,
            suite_id=suite_started.id,
            held_back=held_back,
        ),
        scheduler=scheduler,
        event_queue=event_queue,
    )

    try:
        # Ctrl-C while workers are joined must stop the run as well as one during the relay
        with (
            deferred_interrupt() as interrupted,
            running_workers(engine.control, workers, event_queue, timeout=EVENT_QUEUE_TIMEOUT) as worker_events,
        ):
            try:
                yield from _consume_worker_events(worker_events, len(workers), engine, phase.name, progress)
            except KeyboardInterrupt:
                # Soft stop, waiting for workers to terminate
                engine.stop()
        # Ctrl-C after the last event, while workers wound down
        if interrupted.is_set():
            engine.stop()
        if engine.is_interrupted and not engine.has_reached_the_failure_limit:
            yield from _consume_worker_events(drain_events(event_queue), len(workers), engine, phase.name, progress)
    except KeyboardInterrupt as exc:
        # Hard stop, don't wait for worker threads
        if isinstance(exc.__context__, GeneratorExit):
            # The consumer abandoned the event stream and the interrupt arrived while workers were winding
            # down. Honor the close instead of emitting the events below into a generator that is going away.
            raise exc.__context__ from None
        engine.stop()

    # Goes after all results: consumers count operations without one as skipped
    if engine.is_interrupted:
        progress.status = Status.INTERRUPTED
        yield events.Interrupted(phase=phase.name)

    yield from report_outage(engine, phase.name, progress)
    yield from _report_unreached(engine, scheduler, phase.name, suite_started.id)
    status = progress.final_status(phase)
    # A unit phase has one suite, so the two events go back to back
    yield events.SuiteFinished(id=suite_started.id, phase=phase.name, status=status)
    yield events.PhaseFinished(phase=phase, status=status, payload=None)


def _consume_worker_events(
    worker_events: Iterator, worker_count: int, engine: EngineContext, phase: PhaseName, progress: PhaseProgress
) -> events.EventGenerator:
    """Forward worker events until every worker finishes or the failure limit is reached."""
    finished = 0
    for event in worker_events:
        if event is WORKER_FINISHED:
            finished += 1
            if finished == worker_count:
                break
            continue
        progress.is_executed = True
        if isinstance(event, events.Interrupted):
            # Each worker may report the same interrupt; the phase reports it once, after all results
            engine.stop()
            continue
        yield event
        _record_event(engine, phase, event, progress)
        # A reached failure limit stops at N by design. A spent budget has no cap to
        # keep, so let the workers wind down and hand over what they already produced.
        if engine.has_reached_the_failure_limit:
            break


def _record_event(engine: EngineContext, phase: PhaseName, event: events.EngineEvent, progress: PhaseProgress) -> None:
    if isinstance(event, events.NonFatalError):
        progress.status = Status.ERROR
    if isinstance(event, events.ScenarioFinished):
        progress.status = _record_scenario_outcome(engine, phase, event, progress.status)
        progress.checks_ran = progress.checks_ran or any(event.recorder.checks.values())


def _record_scenario_outcome(
    engine: EngineContext, phase: PhaseName, event: events.ScenarioFinished, status: Status | None
) -> Status | None:
    """Record a finished scenario's failures and observations, and merge its status into the suite status."""
    if event.status != Status.SKIP and (status is None or status < event.status):
        status = event.status
    if event.status in (Status.ERROR, Status.FAILURE):
        engine.control.count_failure((phase, event.label))
    if phase == PhaseName.FUZZING and event.status == Status.FAILURE:
        assert event.label is not None
        engine.failed_operations.add(event.label)
    if phase == PhaseName.FUZZING and event.label is not None and event.recorder.interactions:
        known = engine.behaviors.distinct(event.label)
        grew = known > engine.known_behavior_counts.get(event.label, 0)
        engine.known_behavior_counts[event.label] = known
        engine.stale_passes[event.label] = 0 if grew else engine.stale_passes.get(event.label, 0) + 1
    engine.record_observations(event.recorder)
    return status


def _report_unreached(
    engine: EngineContext, scheduler: Scheduler, phase: PhaseName, suite_id: uuid.UUID
) -> events.EventGenerator:
    """Skip the operations the time limit kept this phase from; a repeated pass already reached them once."""
    if engine.stop_reason is not StopReason.MAX_TIME or engine.cycle_index > 0:
        return
    while (result := scheduler.next_operation()) is not None:
        if isinstance(result, Ok):
            yield from events.iter_skipped_scenario(
                result.ok().label, phase, suite_id, skip_reason=StopReason.MAX_TIME.skip_explanation
            )


def worker_task(
    *,
    event_queue: Queue,
    scheduler: Scheduler,
    ctx: EngineContext,
    phase: PhaseName,
    suite_id: uuid.UUID,
    held_back: Mapping[str, list[Case]] | None,
) -> None:
    from hypothesis.errors import HypothesisWarning

    warnings.filterwarnings("ignore", message="The recursion limit will not be reset", category=HypothesisWarning)
    with ignore_hypothesis_output():
        try:
            while not ctx.has_to_stop:
                result = scheduler.next_operation()
                if result is None:
                    break

                if isinstance(result, Ok):
                    _run_operation(
                        result.ok(),
                        event_queue=event_queue,
                        ctx=ctx,
                        phase=phase,
                        suite_id=suite_id,
                        held_back=held_back,
                    )
                else:
                    _put_error(event_queue, result.err(), phase=phase, suite_id=suite_id)
        except BudgetExpired:
            # A hook sent a request that the time limit cut off, so the operation has no result.
            pass
        except KeyboardInterrupt:
            # A reached failure limit also ends workers this way, but it is not an interrupt.
            if not ctx.has_to_stop:
                ctx.stop()
            event_queue.put(events.Interrupted(phase=phase))


def _run_operation(
    operation: APIOperation,
    *,
    event_queue: Queue,
    ctx: EngineContext,
    phase: PhaseName,
    suite_id: uuid.UUID,
    held_back: Mapping[str, list[Case]] | None,
) -> None:
    """Test one operation in this phase, or report why it is skipped."""
    ctx.take_operation_slice()
    for error in operation.schema_errors:
        event_queue.put(
            events.NonFatalError(error=error, phase=phase, label=operation.label, related_to_operation=True)
        )
    verdict = _scheduling_verdict(ctx, operation, phase)
    if verdict.directive is SchedulingDirective.SKIP:
        events.put_skipped_scenario(
            event_queue, operation.label, phase, suite_id, skip_reason=verdict.reason, skip_warning=verdict.warning
        )
        return
    _run_scenario(operation, event_queue=event_queue, ctx=ctx, phase=phase, suite_id=suite_id, held_back=held_back)


_DISABLED_VERDICT = Verdict(directive=SchedulingDirective.SKIP, reason="Disabled for this operation")
_STALE_VERDICT = Verdict(directive=SchedulingDirective.SKIP, reason="No new behavior in recent passes")
# An operation is held back after this many fuzzing passes in a row without a new behavior.
_STALE_AFTER = 2


def _scheduling_verdict(ctx: EngineContext, operation: APIOperation, phase: PhaseName) -> Verdict:
    phases = ctx.config.phases_for(operation=operation)
    if _is_phase_disabled(phases, phase):
        return _DISABLED_VERDICT
    if phase == PhaseName.FUZZING and _should_skip_stale(ctx, operation.label):
        ctx.has_skipped_stale_operation = True
        return _STALE_VERDICT
    return ctx.supervisor.verdict(operation.label)


def _should_skip_stale(ctx: EngineContext, label: str) -> bool:
    stale = ctx.stale_passes.get(label, 0)
    if stale < _STALE_AFTER:
        return False
    # Every 2nd, 4th, then 8th cycle, so a late discovery is still possible.
    if ctx.cycle_index % (2 ** min(stale - _STALE_AFTER + 1, 3)) == 0:
        return False
    # An operation still waiting for its first accepted request keeps its turns.
    return ctx.behaviors.was_accepted(label)


def _run_scenario(
    operation: APIOperation,
    *,
    event_queue: Queue,
    ctx: EngineContext,
    phase: PhaseName,
    suite_id: uuid.UUID,
    held_back: Mapping[str, list[Case]] | None,
) -> None:
    scenario_started = events.ScenarioStarted(label=operation.label, phase=phase, suite_id=suite_id)
    event_queue.put(scenario_started)
    try:
        override = overrides.with_config_headers(ctx.config, operation=operation)
        feedback = ctx.feedback_for(operation=operation, phase=phase)
        if phase in (PhaseName.COVERAGE, PhaseName.EXAMPLES):
            generator = _build_driver_generator(operation, ctx, phase, override, feedback, held_back)
            _put_all(
                event_queue,
                run_driver(
                    generator=generator, ctx=ctx, phase=phase, suite_id=suite_id, scenario_id=scenario_started.id
                ),
            )
        else:
            _run_hypothesis_test(
                operation,
                event_queue=event_queue,
                ctx=ctx,
                phase=phase,
                scenario_started=scenario_started,
                override=override,
                feedback=feedback,
            )
    except Exception as exc:
        # An unexpected crash still closes the scenario as an error, otherwise the operation reads as skipped.
        _finish_with_error(event_queue, exc, scenario_started)
    except SystemExit as exc:
        # Left alone, it silently ends the worker, and its remaining operations go untested.
        _finish_with_error(event_queue, UnexpectedExit(exc), scenario_started)


def _build_driver_generator(
    operation: APIOperation,
    ctx: EngineContext,
    phase: PhaseName,
    override: Override,
    feedback: FeedbackSources,
    held_back: Mapping[str, list[Case]] | None,
) -> CaseGenerator:
    if phase == PhaseName.COVERAGE:
        if held_back is not None:
            return HeldBackCases(operation=operation, cases=held_back[operation.label])
        return build_coverage_generator(
            ctx.config, operation, override=override, feedback=feedback, session=ctx.coverage_session
        )
    return build_examples_generator(ctx.config, operation, override=override, feedback=feedback)


def _run_hypothesis_test(
    operation: APIOperation,
    *,
    event_queue: Queue,
    ctx: EngineContext,
    phase: PhaseName,
    scenario_started: events.ScenarioStarted,
    override: Override,
    feedback: FeedbackSources,
) -> None:
    from schemathesis.engine.run.unit._case import run_one_case
    from schemathesis.engine.run.unit._hypothesis_executor import run_test
    from schemathesis.generation.hypothesis.builder import create_test

    try:
        test_function = create_test(
            operation=operation,
            test_func=run_one_case,
            config=HypothesisTestConfig(
                modes=[HypothesisTestMode.FUZZING],
                settings=ctx.config.get_hypothesis_settings(
                    operation=operation, phase=phase.value, apply_ci_profile=False
                ),
                explicit_setting_names=ctx.config.explicit_hypothesis_settings(operation=operation, phase=phase.value),
                apply_ci_profile=False,
                seed=ctx.operation_seed(operation),
                repeat_seed=ctx.repeat_seed(operation),
                project=ctx.config,
                override=override,
                feedback=feedback,
                generation_modes=[GenerationMode.POSITIVE] if ctx.valid_only else None,
            ),
        )
    except (InvalidSchema, InvalidArgument, AuthenticationError, ValidationError) as exc:
        if is_regex_validation_error(exc):
            exc = InvalidRegexPattern.from_jsonschema_rs_error(exc)
        _finish_with_error(event_queue, exc, scenario_started)
        return
    # The test blocks: after CTRL-C it runs until the next network request checks the stop event,
    # so slow requests delay the stop.
    _put_all(
        event_queue,
        run_test(
            operation=operation,
            test_function=test_function,
            ctx=ctx,
            phase=phase,
            suite_id=scenario_started.suite_id,
            scenario_id=scenario_started.id,
        ),
    )


def _put_all(event_queue: Queue, stream: events.EventGenerator) -> None:
    for event in stream:
        event_queue.put(event)


def _put_error(event_queue: Queue, error: InvalidSchema, *, phase: PhaseName, suite_id: uuid.UUID) -> None:
    if error.method and error.path:
        scenario_started = events.ScenarioStarted(label=error.label, phase=phase, suite_id=suite_id)
        event_queue.put(scenario_started)
        _finish_with_error(event_queue, error, scenario_started)
    else:
        event_queue.put(
            events.NonFatalError(
                error=error,
                phase=phase,
                label=error.label,
                related_to_operation=False,
            )
        )


def _finish_with_error(event_queue: Queue, error: Exception, scenario_started: events.ScenarioStarted) -> None:
    label = scenario_started.label
    assert label is not None
    phase = scenario_started.phase
    event_queue.put(events.NonFatalError(error=error, phase=phase, label=label, related_to_operation=True))
    event_queue.put(
        events.ScenarioFinished(
            id=scenario_started.id,
            suite_id=scenario_started.suite_id,
            phase=phase,
            label=label,
            status=Status.ERROR,
            recorder=ScenarioRecorder(label="Error"),
            elapsed_time=0.0,
            skip_reason=None,
            is_final=True,
        )
    )


def _is_phase_disabled(phases: PhasesConfig, phase: PhaseName) -> bool:
    return phase in UNIT_PHASES and not phases.get_by_name(name=phase).enabled
