from __future__ import annotations  # noqa: I001

import queue
import sys
import time
import unittest
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn
from warnings import catch_warnings, filterwarnings

import hypothesis
import requests
from hypothesis import reject
from hypothesis.control import current_build_context
from hypothesis.errors import (
    Flaky,
    HypothesisException,
    HypothesisWarning,
    InvalidDefinition,
    Unsatisfiable,
    UnsatisfiedAssumption,
)
from hypothesis.stateful import Rule

from schemathesis.checks import CheckContext, CheckFunction, validate
from schemathesis.core.control import SkipTest
from schemathesis.core.errors import AuthenticationError
from schemathesis.core.error_feedback.collector import parse_observations
from schemathesis.core.failures import Failure, FailureGroup
from schemathesis.core.timing import Instant
from schemathesis.core.transport import Response
from schemathesis.engine import Status, events
from schemathesis.engine._check_context import CheckContextCache
from schemathesis.engine.context import EngineContext
from schemathesis.engine.control import ExecutionControl
from schemathesis.engine.errors import (
    TestingState,
    UnhealthyAPIError,
    UnresponsiveOperationError,
    UnrecoverableNetworkError,
    drop_unhelpful_hypothesis_notes,
    is_inconsistent_replay,
    is_unrecoverable_network_error,
    replayable_case_id,
)
from schemathesis.engine.outage import ServerStatus, build_crash_sample
from schemathesis.engine.run import PhaseName
from schemathesis.engine.control import BudgetExpired
from schemathesis.engine.run.unit._case import ServerWentAway, check_server_status
from schemathesis.engine.run.unit._errors import translate_iteration_exception
from schemathesis.engine._baseline import is_known
from schemathesis.engine._rate_limit_retry import (
    TRANSPORT_ERRORS,
    TransportError,
    send_tracked,
    validate_with_rate_limited,
)
from schemathesis.engine.run.stateful.context import StatefulContext
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.generation import overrides
from schemathesis.generation.stateful.control import UnbuildableOperationFound
from schemathesis.generation.stateful.state_machine import release_state_machines
from schemathesis.generation.case import Case
from schemathesis.generation.hypothesis.reporting import UnsatisfiableSchema, ignore_hypothesis_output
from schemathesis.generation.stateful import STATEFUL_TESTS_LABEL
from schemathesis.generation.stateful.state_machine import (
    DEFAULT_STATE_MACHINE_SETTINGS,
    APIStateMachine,
    RecordingStateMachine,
    StepInput,
    StepOutput,
)
from schemathesis.generation.metrics import MetricCollector
from schemathesis.resources import record_delete_if_successful, record_interaction
from schemathesis.wfc.escalation import record_auth_outcome

if TYPE_CHECKING:
    import uuid

    from schemathesis.baseline import Baseline
    from schemathesis.core.error_feedback.store import Observation
    from schemathesis.resources import ResourceRecorder
    from schemathesis.schemas import APIOperation


def _replay_recorders_into_pool(extra_data_source: ResourceRecorder, recorders: list[ScenarioRecorder]) -> None:
    """Feed every captured interaction from this suite into the pool.

    The pool stays frozen during a Hypothesis run, so shrinking sees a stable strategy, and refreshes between suites.
    """
    for recorder in recorders:
        for case_id, interaction in recorder.interactions.items():
            # A step that failed with a network error has no response to learn from.
            if interaction.response is None:
                continue
            _record_into_pool(extra_data_source, recorder.cases[case_id].value, interaction.response)


def _record_into_pool(extra_data_source: ResourceRecorder, case: Case, response: Response) -> None:
    record_interaction(extra_data_source, case, response)
    record_delete_if_successful(extra_data_source, case, response.status_code)
    response.clear_cache()


def _get_hypothesis_settings_kwargs_override(settings: hypothesis.settings) -> dict[str, Any]:
    """Settings to override so they match the API state machine defaults."""
    kwargs: dict[str, Any] = {}
    hypothesis_default = hypothesis.settings.get_profile("default")
    # Replaying saved scenarios re-sends requests whose responses have since changed
    kwargs["phases"] = [phase for phase in settings.phases if phase is not hypothesis.Phase.reuse]
    if settings.deadline == hypothesis_default.deadline:
        kwargs["deadline"] = DEFAULT_STATE_MACHINE_SETTINGS.deadline
    # Suppressing a subset must not re-enable the rest, hence the union rather than a swap
    kwargs["suppress_health_check"] = list(
        dict.fromkeys([*DEFAULT_STATE_MACHINE_SETTINGS.suppress_health_check, *settings.suppress_health_check])
    )
    return kwargs


def _network_nonfatal_error(stored: UnrecoverableNetworkError) -> events.NonFatalError:
    error = UnhealthyAPIError(stored.reason) if stored.reason is not None else stored.error
    return _stateful_error(error, code_sample=stored.code_sample, case_id=stored.case_id)


# The suite status, whether to re-run the suite, and the events to emit.
SuiteOutcome = tuple[Status, bool, list[events.EngineEvent]]


def _network_error_outcome(state: TestingState) -> SuiteOutcome | None:
    """End the suite with the stored transport failure, if there is one."""
    stored = state.unrecoverable_network_error
    if stored is None:
        return None
    return Status.ERROR, False, [_network_nonfatal_error(stored)]


def _classify_failure_group(exc: FailureGroup, *, ctx: StatefulContext, engine: EngineContext) -> SuiteOutcome:
    # The state machine stopped on a failed check and already queued the failure; exit, or re-run with it marked known
    stored = ctx.state.take_unrecoverable_network_error()
    network_events: list[events.EngineEvent] = [_network_nonfatal_error(stored)] if stored is not None else []
    if engine.has_reached_the_failure_limit:
        return Status.FAILURE, False, network_events
    for failure in exc.exceptions:
        ctx.seen_in_run.add(failure)
    return Status.FAILURE, True, network_events


def _classify_flaky(*, ctx: StatefulContext, engine: EngineContext, settings: hypothesis.settings) -> SuiteOutcome:
    # A replay that cannot reproduce the failure does not unreport it: the suite already showed it.
    found = Status.FAILURE if ctx.has_new_failures_in_suite else Status.SUCCESS
    if engine.has_reached_the_failure_limit:
        return found, False, []
    # Flakiness from a transient transport failure: surface it and stop, since a replayed drop won't reproduce.
    network_outcome = _network_error_outcome(ctx.state)
    if network_outcome is not None:
        return network_outcome
    # Replaying a scenario after the server state changed ends the suite early; a fresh one spends the rest of the budget.
    retry = bool(ctx.seen_in_suite - ctx.seen_in_run) or ctx.completed_scenarios < settings.max_examples
    # A re-run must not rediscover this suite's failures
    ctx.seen_in_run.update(ctx.seen_in_suite)
    return found, retry, []


def _classify_suite_error(
    exc: Exception | KeyboardInterrupt | FailureGroup | SkipTest,
    *,
    ctx: StatefulContext,
    engine: EngineContext,
    settings: hypothesis.settings,
) -> SuiteOutcome:
    """Map a state machine failure into the suite status, whether to re-run it, and the events to emit."""
    if isinstance(exc, BudgetExpired):
        # The clock ended the suite; a failure found before it is its own group, and the engine reports the limit.
        return Status.SUCCESS, False, []
    if isinstance(exc, UnbuildableOperationFound):
        # A fresh suite never schedules the operation; it is reported when this suite finishes
        return Status.ERROR, True, []
    if isinstance(exc, ServerWentAway):
        return _network_error_outcome(ctx.state) or (Status.FAILURE if ctx.seen_in_suite else Status.SUCCESS, False, [])
    if isinstance(exc, KeyboardInterrupt):
        # Raised on the stop event or by user code in the state machine; stop the engine to cover the latter
        engine.stop()
        return Status.INTERRUPTED, False, [events.Interrupted(phase=PhaseName.STATEFUL_TESTING)]
    if isinstance(exc, (SkipTest, unittest.case.SkipTest)):
        # If `explicit` phase is used and there are no examples
        return Status.SKIP, False, []
    if isinstance(exc, FailureGroup):
        return _classify_failure_group(exc, ctx=ctx, engine=engine)
    # Several rules failing to authenticate, or a replay hitting the token-fetch breaker, arrive grouped.
    if isinstance(exc, BaseExceptionGroup):
        auth_errors = exc.subgroup(AuthenticationError)
        if auth_errors is not None:
            return Status.ERROR, False, [_stateful_error(error) for error in _distinct_errors(auth_errors)]
    if isinstance(exc, Flaky) or is_inconsistent_replay(exc):
        return _classify_flaky(ctx=ctx, engine=engine, settings=settings)
    if isinstance(exc, InvalidDefinition) and ctx.unbuildable_operations:
        # No rule can run once operations without generatable data are left out; each one is reported on its own
        return Status.ERROR, False, []
    if isinstance(exc, Unsatisfiable) and not isinstance(exc, UnsatisfiableSchema) and ctx.completed_scenarios > 0:
        # Hypothesis may give up on cases earlier scenarios proved possible; retry until `max_examples` scenarios ran
        return Status.SUCCESS, ctx.completed_scenarios < settings.max_examples, []
    drop_unhelpful_hypothesis_notes(exc)
    # Any other exception is an inner error and the test run should be stopped
    return _network_error_outcome(ctx.state) or (Status.ERROR, False, [_stateful_error(exc)])


def _stateful_error(exc: Exception, code_sample: str | None = None, case_id: str | None = None) -> events.NonFatalError:
    return events.NonFatalError(
        error=exc,
        phase=PhaseName.STATEFUL_TESTING,
        label=STATEFUL_TESTS_LABEL,
        related_to_operation=False,
        code_sample=code_sample,
        case_id=case_id,
    )


def _unbuildable_operation_error(
    operation: APIOperation, error: Exception, *, state: TestingState
) -> events.NonFatalError:
    """Report an operation whose data cannot be generated under its own label, as the unit phases do."""

    def non_fatal_error(error: Exception, code_sample: str | None = None) -> events.NonFatalError:
        return events.NonFatalError(
            error=error,
            phase=PhaseName.STATEFUL_TESTING,
            label=operation.label,
            related_to_operation=True,
            code_sample=code_sample,
        )

    return translate_iteration_exception(error, operation=operation, state=state, non_fatal_error=non_fatal_error)


def _distinct_errors(group: BaseExceptionGroup) -> list[Exception]:
    distinct: dict[str, Exception] = {}
    for error in group.exceptions:
        if isinstance(error, BaseExceptionGroup):
            for nested in _distinct_errors(error):
                distinct.setdefault(str(nested), nested)
        elif isinstance(error, Exception):
            drop_unhelpful_hypothesis_notes(error)
            distinct.setdefault(str(error), error)
    return list(distinct.values())


def _unresponsive_operation_error(label: str, *, engine: EngineContext) -> UnresponsiveOperationError:
    health = engine.health.operations[label]
    total = health.completed + health.transport_failures
    return UnresponsiveOperationError(
        f"{health.transport_failures} of {total} requests failed while other operations responded; "
        "no further requests are sent to this operation"
    )


def _transport_code_sample(
    exc: TransportError, *, case: Case, engine: EngineContext, recorder: ScenarioRecorder
) -> str:
    transport_kwargs = engine.get_transport_kwargs(operation=case.operation)
    # A check may have sent the failed request.
    sent = recorder.find_sent_case(exc) or case
    return build_crash_sample(sent, exc, transport_kwargs, suspect=engine.server.find_suspect(exc))


def _unrecoverable_network_error(
    exc: TransportError, *, case: Case, engine: EngineContext, recorder: ScenarioRecorder
) -> UnrecoverableNetworkError | None:
    """Describe a fatal transport failure, or `None` when only the current step is skipped."""
    reason: str | None = None
    if isinstance(exc, requests.Timeout):
        reason = engine.health.abort_reason(now=time.monotonic())
        if reason is None:
            return None
    return UnrecoverableNetworkError(
        error=exc,
        code_sample=_transport_code_sample(exc, case=case, engine=engine, recorder=recorder),
        case=case,
        has_suspect=engine.server.find_suspect(exc) is not None,
        reason=reason,
    )


def _raise_if_stopped(engine: EngineContext) -> None:
    """Stop the scenario as soon as possible once the engine is told to stop."""
    if engine.has_to_stop:
        # Say which one stopped it: a spent budget is a planned finish, Ctrl-C is not.
        if engine.has_reached_time_limit and not engine.is_interrupted:
            raise BudgetExpired
        raise KeyboardInterrupt


def _reject_unusable_operation(engine: EngineContext, operation_label: str) -> None:
    use_probability = engine.health.frozen_use_probability(operation_label)
    # Always draw, so the data tree keeps its shape across replays as `use_probability` drops below 1.0.
    if not current_build_context().data.draw_boolean(p=use_probability):
        reject()
    if engine.health.is_unresponsive(operation_label) or engine.health.has_crashed_server(operation_label):
        reject()


def _send_step(
    machine: RecordingStateMachine, case: Case, *, engine: EngineContext, ctx: StatefulContext
) -> Response | None:
    """Send the step's request and validate the response, waiting out rate limits when configured.

    `None` when the request is a dead end and is not sent.
    """
    machine.before_call(case)
    request_key = (case.operation.label, hash(case))
    # The final replay of a failure must reach the server, or Hypothesis reports it as flaky.
    if ctx.is_dead_end(request_key) and not current_build_context().is_final:
        machine.recorder.forget_case(case_id=case.id)
        return None

    def validate_step(response: Response) -> None:
        ctx.record_request_outcome(request_key, response.status_code)
        # The pool stays frozen during a scenario, but a later step must know what an earlier one created.
        engine.record_origin(case, response)
        machine.validate_response(response, case)

    kwargs = engine.get_transport_kwargs(operation=case.operation)
    try:
        rate_limited, response = send_tracked(
            engine,
            case,
            transport_kwargs=kwargs,
            emit=ctx.event_queue.put,
            send=lambda request_kwargs: machine.call(case, **request_kwargs),
            after_response=lambda response: machine.after_call(response, case),
        )
    except TRANSPORT_ERRORS as exc:
        # A request refused after an outage says nothing about the operation.
        if engine.check_server_status(exc) is ServerStatus.RESPONDING or not engine.server.is_after_outage(exc):
            machine.recorder.record_network_error(case_id=case.id, error=exc, suspect=engine.server.find_suspect(exc))
        raise
    return validate_with_rate_limited(
        rate_limited,
        response,
        validate_step,
        machine.recorder,
        case.id,
    )


def _report_skipped_step(
    error: Exception,
    exc: TransportError,
    *,
    case: Case,
    engine: EngineContext,
    ctx: StatefulContext,
    recorder: ScenarioRecorder,
) -> None:
    ctx.event_queue.put(
        events.NonFatalError(
            error=error,
            phase=PhaseName.STATEFUL_TESTING,
            label=case.operation.label,
            related_to_operation=True,
            code_sample=_transport_code_sample(exc, case=case, engine=engine, recorder=recorder),
            case_id=replayable_case_id(exc, case, has_suspect=engine.server.find_suspect(exc) is not None),
        )
    )


def _skip_step_after_timeout(
    exc: TransportError, *, case: Case, engine: EngineContext, ctx: StatefulContext, recorder: ScenarioRecorder
) -> NoReturn:
    """Skip the step, reporting its operation's first timeout and again once the operation stops responding."""
    label = case.operation.label
    if engine.health.mark_unresponsive(label):
        ctx.mark_timeout_reported(label)
        _report_skipped_step(
            _unresponsive_operation_error(label, engine=engine),
            exc,
            case=case,
            engine=engine,
            ctx=ctx,
            recorder=recorder,
        )
    elif ctx.mark_timeout_reported(label):
        _report_skipped_step(exc, exc, case=case, engine=engine, ctx=ctx, recorder=recorder)
    raise UnsatisfiedAssumption("transport failure absorbed by health monitor") from exc


def _skip_step_after_restart(
    exc: TransportError, *, case: Case, engine: EngineContext, ctx: StatefulContext, recorder: ScenarioRecorder
) -> NoReturn:
    """Skip the step and send no more requests to the operation that crashed the server, or it would crash again."""
    engine.health.mark_crashed_server(case.operation.label)
    _report_skipped_step(exc, exc, case=case, engine=engine, ctx=ctx, recorder=recorder)
    ctx.current_step_status = Status.ERROR
    raise UnsatisfiedAssumption("server restarted") from exc


def _record_network_error(
    exc: Exception, *, case: Case, engine: EngineContext, ctx: StatefulContext, recorder: ScenarioRecorder
) -> UnrecoverableNetworkError | None:
    """Keep a connection-level failure for the suite report; a timeout with no reason to abort skips the step."""
    # A timeout is per-request: a slow operation shouldn't abort the phase. Connection-level failures
    # (reset, chunked-encoding break) usually mean the server crashed; surface those on the first occurrence.
    if not isinstance(exc, TRANSPORT_ERRORS) or (
        not is_unrecoverable_network_error(exc) and engine.server.find_suspect(exc) is None
    ):
        return None
    network_error = _unrecoverable_network_error(exc, case=case, engine=engine, recorder=recorder)
    if network_error is None:
        _skip_step_after_timeout(exc, case=case, engine=engine, ctx=ctx, recorder=recorder)
    ctx.state.store_unrecoverable_network_error(network_error)
    return network_error


def _parse_step_observations(engine: EngineContext, case: Case, response: Response) -> tuple[Observation, ...]:
    """Parse the 4xx body once, for both link calibration and error feedback."""
    if engine.error_feedback is None and engine.link_calibration is None:
        return ()
    return parse_observations(case.operation, case, response)


def _calibrate_link(
    engine: EngineContext,
    response: Response,
    *,
    observations: tuple[Observation, ...],
    step_input: StepInput | None,
    recorder: ScenarioRecorder,
) -> None:
    """Record this step's outcome against the score of the link that produced it."""
    if step_input is None or engine.link_calibration is None:
        return
    engine.schema.record_link_outcome(
        calibration=engine.link_calibration,
        response=response,
        observations=observations,
        step_input=step_input,
        recorder=recorder,
    )


def _feed_error_feedback(
    engine: EngineContext,
    case: Case,
    response: Response,
    *,
    observations: tuple[Observation, ...],
    recorder: ScenarioRecorder,
) -> None:
    if engine.error_feedback is None:
        return
    engine.record_error_feedback(
        case=case,
        response=response,
        recorder=recorder,
        observations=observations,
        transport_kwargs=engine.get_transport_kwargs(operation=case.operation),
    )


def _validate_step_response(
    response: Response,
    case: Case,
    *,
    step_input: StepInput | None,
    recorder: ScenarioRecorder,
    additional_checks: tuple[CheckFunction, ...],
    engine: EngineContext,
    ctx: StatefulContext,
    check_context_cache: CheckContextCache,
) -> None:
    """Feed the response to calibration, auth escalation, the supervisor, behaviors and feedback, then run the checks."""
    ctx.metric_collector.store(case, response)
    observations = _parse_step_observations(engine, case, response)
    _calibrate_link(engine, response, observations=observations, step_input=step_input, recorder=recorder)
    record_auth_outcome(case, response.status_code)
    engine.supervisor.observe(case, response, cache_writer=engine.cache.writer)
    engine.record_behavior(case, response)
    _feed_error_feedback(engine, case, response, observations=observations, recorder=recorder)
    check_ctx = check_context_cache.get_or_create(
        operation=case.operation, ctx=engine, phase="stateful"
    ).to_check_context(engine, recorder=recorder, phase=PhaseName.STATEFUL_TESTING)
    validate_response(
        response=response,
        case=case,
        stateful_ctx=ctx,
        check_ctx=check_ctx,
        control=engine.control,
        recorder=recorder,
        additional_checks=additional_checks,
        baseline=engine.config.load_baseline(),
    )


def _begin_suite(engine: EngineContext, suite_recorders: list[ScenarioRecorder]) -> None:
    """Promote observations from the previous suite into the stable read state."""
    if engine.link_calibration is not None:
        engine.link_calibration.begin_suite()
    engine.health.begin_suite()
    suite_recorders.clear()
    if engine.error_feedback is not None:
        engine.error_feedback.checkpoint()


def _hold_suite_recorder(
    engine: EngineContext, suite_recorders: list[ScenarioRecorder], recorder: ScenarioRecorder
) -> None:
    """Keep the scenario's recorder until the suite ends, when its interactions feed the pool."""
    if engine.extra_data_source is not None:
        suite_recorders.append(recorder)


def _keep_scenario_error(ctx: StatefulContext, exc: BaseException | None) -> None:
    """Keep the first error that ended a scenario of the suite; failed checks are reported when they happen."""
    if (
        ctx.scenario_error is None
        and isinstance(exc, Exception)
        and not isinstance(exc, HypothesisException)
        and not is_inconsistent_replay(exc)
    ):
        ctx.scenario_error = exc


def _report_suite_errors(ctx: StatefulContext, error_events: list[events.EngineEvent]) -> bool:
    """Report each error once; `True` when the suite ended without its first error, which is reported too."""
    error = ctx.scenario_error
    is_missing = error is not None and not any(isinstance(event, events.NonFatalError) for event in error_events)
    if error is not None and is_missing:
        error_events = [*error_events, _stateful_error(error)]
    for event in error_events:
        if not isinstance(event, events.NonFatalError) or ctx.mark_error_reported(event.value):
            ctx.event_queue.put(event)
    return is_missing


def _report_unbuildable_operations(ctx: StatefulContext) -> bool:
    """Report operations left out since the last report; `True` when there were any."""
    unreported = ctx.take_unreported_unbuildable()
    for operation, error in unreported:
        ctx.event_queue.put(_unbuildable_operation_error(operation, error, state=ctx.state))
    return bool(unreported)


def _record_suite_into_pool(engine: EngineContext, suite_recorders: list[ScenarioRecorder]) -> None:
    """Feed the suite's recorders into the pool before the next suite builds its strategies."""
    if engine.extra_data_source is not None and suite_recorders:
        _replay_recorders_into_pool(engine.extra_data_source, suite_recorders)


def _close_suite_early(engine: EngineContext, event_queue: queue.Queue, suite_started: events.SuiteStarted) -> bool:
    """Finish the suite before any scenario when the run is interrupted or out of time."""
    if engine.is_interrupted:
        event_queue.put(events.Interrupted(phase=PhaseName.STATEFUL_TESTING))
        event_queue.put(
            events.SuiteFinished(id=suite_started.id, phase=PhaseName.STATEFUL_TESTING, status=Status.INTERRUPTED)
        )
        return True
    if engine.has_reached_time_limit:
        # No scenario ran, so this suite has no result to report.
        event_queue.put(events.SuiteFinished(id=suite_started.id, phase=PhaseName.STATEFUL_TESTING, status=Status.SKIP))
        return True
    return False


def _suite_seed(engine: EngineContext, settings: hypothesis.settings) -> int | None:
    """A fresh seed per suite: a retry or a later cycle must not replay an earlier suite."""
    # Deterministic mode skips a generated seed, since any seed takes precedence over `derandomize`.
    return engine.next_stateful_seed() if not settings.derandomize or engine.config.has_explicit_seed else None


def _run_step(
    machine: RecordingStateMachine,
    case: Case,
    *,
    engine: EngineContext,
    ctx: StatefulContext,
    unique_inputs: bool,
) -> StepOutput | None:
    """Send one scenario step and record its outcome; `None` when this input already passed."""
    will_send = False
    # Hooks may change the case before it is sent; it is identified by what was generated.
    key = None
    try:
        _raise_if_stopped(engine)
        _reject_unusable_operation(engine, case.operation.label)
        if unique_inputs:
            key = hash(case)
            if key in ctx.passed_steps:
                return None
        if engine.deletes_existing_data(case):
            return None
        will_send = True
    finally:
        if not will_send:
            # The request is never sent, so the case must not count in the summary
            machine.recorder.forget_case(case_id=case.id)
    try:
        response = _send_step(machine, case, engine=engine, ctx=ctx)
        if response is None:
            return None
        result = StepOutput(response, case)
        ctx.current_step_status = Status.SUCCESS
    except UnsatisfiedAssumption:
        raise
    except FailureGroup:
        ctx.current_step_status = Status.FAILURE
        raise
    except Exception as exc:
        status = check_server_status(exc, case, engine, machine.recorder)
        if isinstance(exc, TRANSPORT_ERRORS) and status is ServerStatus.RESTARTED:
            _skip_step_after_restart(exc, case=case, engine=engine, ctx=ctx, recorder=machine.recorder)
        network_error = _record_network_error(exc, case=case, engine=engine, ctx=ctx, recorder=machine.recorder)
        ctx.current_step_status = Status.ERROR
        # Replaying the scenario against an API that stopped responding would only wait out more timeouts.
        if status is ServerStatus.DOWN or (network_error is not None and network_error.reason is not None):
            raise ServerWentAway from None
        raise
    except KeyboardInterrupt as exc:
        if isinstance(exc, BudgetExpired):
            # Cut off by the time limit, the request says nothing about the operation.
            machine.recorder.forget_case(case_id=case.id)
        ctx.current_step_status = Status.INTERRUPTED
        raise
    else:
        if key is not None:
            ctx.passed_steps.add(key)
    return result


def instrument(
    state_machine: type[APIStateMachine],
    *,
    engine: EngineContext,
    ctx: StatefulContext,
    suite_recorders: list[ScenarioRecorder],
) -> type[APIStateMachine]:
    """Subclass the state machine so its scenarios emit events and feed the engine."""
    unique_inputs = engine.config.generation_for(phase="stateful").unique_inputs
    check_context_cache = CheckContextCache()

    class _InstrumentedStateMachine(state_machine):  # type: ignore[valid-type,misc]
        """State machine with additional hooks for emitting events."""

        # The suite that scenarios report to; the suite loop sets it before every run.
        suite_id: ClassVar[uuid.UUID]

        def __init__(self) -> None:
            super().__init__()
            # The state machine creates a fresh `TransitionController` per scenario.
            # Inject the engine's supervisor so transitions targeting operations with
            # a SKIP verdict (consistently-405 operations detected during the unit
            # phases) are filtered out of rule preconditions before Hypothesis selects
            # them.
            self.control.supervisor = engine.supervisor
            # Operations whose data cannot be generated stay out of every later scenario and are reported once
            self.control.unbuildable = ctx.unbuildable_operations

        def setup(self) -> None:
            self._current_input: StepInput | None = None
            self._last_response: Response | None = None
            scenario_started = events.ScenarioStarted(
                label=None, phase=PhaseName.STATEFUL_TESTING, suite_id=self.suite_id
            )
            self._started_at = Instant()
            self._scenario_id = scenario_started.id
            ctx.event_queue.put(scenario_started)

        def _repr_step(self, rule: Rule, data: dict, result: StepOutput) -> str:
            return ""

        def before_call(self, case: Case) -> None:
            overrides.for_operation(engine.config, operation=case.operation).apply_to(case)
            return super().before_call(case)

        def step(self, input: StepInput) -> StepOutput | None:
            self._current_input = input
            return _run_step(self, input.case, engine=engine, ctx=ctx, unique_inputs=unique_inputs)

        def after_call(self, response: Response, case: Case) -> None:
            super().after_call(response, case)
            self._last_response = response

        def validate_response(
            self, response: Response, case: Case, additional_checks: tuple[CheckFunction, ...] = (), **kwargs: Any
        ) -> None:
            # A rate limit that was waited out says nothing about the link; the response to the last attempt does.
            step_input = self._current_input if response is self._last_response else None
            _validate_step_response(
                response,
                case,
                step_input=step_input,
                recorder=self.recorder,
                additional_checks=additional_checks,
                engine=engine,
                ctx=ctx,
                check_context_cache=check_context_cache,
            )

        def teardown(self) -> None:
            _keep_scenario_error(ctx, sys.exception())
            build_ctx = current_build_context()
            ctx.event_queue.put(
                events.ScenarioFinished(
                    id=self._scenario_id,
                    suite_id=self.suite_id,
                    phase=PhaseName.STATEFUL_TESTING,
                    label=None,
                    status=ctx.current_step_status or Status.SKIP,
                    recorder=self.recorder,
                    elapsed_time=self._started_at.elapsed,
                    skip_reason=None,
                    is_final=build_ctx.is_final,
                )
            )
            _hold_suite_recorder(engine, suite_recorders, self.recorder)
            ctx.metric_collector.maximize()
            ctx.reset_scenario()
            super().teardown()

    return _InstrumentedStateMachine


def _run_suite(
    machine: type[APIStateMachine],
    *,
    seed: int | None,
    rule_order_seed: int,
    settings: hypothesis.settings,
    engine: EngineContext,
    ctx: StatefulContext,
) -> SuiteOutcome:
    """Run one suite of scenarios and return its status, whether to re-run it, and the events to emit."""
    seeded = hypothesis.seed(seed)(machine)
    seeded.rule_order_seed = rule_order_seed
    try:
        with catch_warnings(), ignore_hypothesis_output():
            filterwarnings("ignore", category=HypothesisWarning, message="Generating overly large repr")
            seeded.run(settings=settings)
    except (Exception, KeyboardInterrupt, FailureGroup, SkipTest) as exc:
        return _classify_suite_error(exc, ctx=ctx, engine=engine, settings=settings)
    return Status.SUCCESS, False, []


def execute_state_machine_loop(
    *,
    state_machine: type[APIStateMachine],
    event_queue: queue.Queue,
    engine: EngineContext,
) -> None:
    configured_hypothesis_settings = engine.config.get_hypothesis_settings(phase="stateful", apply_ci_profile=False)
    kwargs = _get_hypothesis_settings_kwargs_override(configured_hypothesis_settings)
    hypothesis_settings = hypothesis.settings(configured_hypothesis_settings, **kwargs)
    generation = engine.config.generation_for(phase="stateful")

    # Suites converge through failures new to the run, not ones earlier stateful turns reported.
    ctx = StatefulContext(
        event_queue=event_queue,
        metric_collector=MetricCollector(metrics=generation.maximize),
        seen_in_run=engine.stateful_failures,
    )

    # Recorders of the current suite; the pool stays frozen for shrinking and takes their writes before the next suite.
    suite_recorders: list[ScenarioRecorder] = []
    instrumented = instrument(state_machine, engine=engine, ctx=ctx, suite_recorders=suite_recorders)

    suites_started = 0
    try:
        while True:
            # Runs until an iteration finds no new failures
            _begin_suite(engine, suite_recorders)
            suite_started = events.SuiteStarted(phase=PhaseName.STATEFUL_TESTING)
            instrumented.suite_id = suite_started.id
            event_queue.put(suite_started)
            if _close_suite_early(engine, event_queue, suite_started):
                break
            suite_status = Status.SUCCESS
            seed = _suite_seed(engine, hypothesis_settings)
            # Each suite opens with Hypothesis's simplest scenarios; a per-suite rule order varies their first step.
            rule_order_seed = seed if seed is not None else suites_started
            suites_started += 1
            try:
                suite_status, retry, error_events = _run_suite(
                    instrumented,
                    seed=seed,
                    rule_order_seed=rule_order_seed,
                    settings=hypothesis_settings,
                    engine=engine,
                    ctx=ctx,
                )
                if _report_suite_errors(ctx, error_events) and suite_status is not Status.INTERRUPTED:
                    suite_status = Status.ERROR
            finally:
                if _report_unbuildable_operations(ctx):
                    suite_status = Status.ERROR
                _record_suite_into_pool(engine, suite_recorders)
                event_queue.put(
                    events.SuiteFinished(
                        id=suite_started.id,
                        phase=PhaseName.STATEFUL_TESTING,
                        status=suite_status,
                    )
                )
                ctx.reset_suite()
            if retry:
                continue
            # One clean pass, then hand the budget back: under a time limit the engine repeats the whole
            # sequence, and holding on here would leave every later phase without a turn.
            break

    finally:
        # Each cycle builds new classes; Hypothesis would otherwise keep every finished one alive.
        release_state_machines(instrumented, state_machine)


def validate_response(
    *,
    response: Response,
    case: Case,
    stateful_ctx: StatefulContext,
    check_ctx: CheckContext,
    control: ExecutionControl,
    recorder: ScenarioRecorder,
    additional_checks: tuple[CheckFunction, ...] = (),
    baseline: Baseline | None = None,
) -> None:
    checked_by: dict[Failure, str] = {}

    def on_failure(name: str, collected: set[Failure], failure: Failure) -> None:
        checked_by.setdefault(failure, name)
        if failure in stateful_ctx.seen_in_suite or failure in stateful_ctx.seen_in_run:
            return
        failure_data = recorder.find_failure_data(parent_id=case.id, failure=failure)

        # A failure like use-after-free may reference a case on a sibling branch; the reproduction needs it too.
        recorder.record_reproducible_failure(
            name=name,
            case_id=failure_data.case.id,
            failure=failure,
            cases=recorder.iter_chain_cases(case_id=failure_data.case.id, related_case_ids=failure.related_case_ids()),
            verify=failure_data.verify,
        )
        # Known failures are accepted debt, so they must not spend the `--max-failures` budget.
        if not is_known(failure, name, baseline):
            control.count_failure(failure)
            stateful_ctx.has_new_failures_in_suite = True
        stateful_ctx.seen_in_suite.add(failure)
        collected.add(failure)

    def on_success(name: str, case: Case) -> None:
        recorder.record_check_success(name=name, case_id=case.id)

    failures = validate(
        case=case,
        response=response,
        ctx=check_ctx,
        checks=tuple(check_ctx.internals.checks) + tuple(additional_checks),
        on_failure=on_failure,
        on_success=on_success,
    )

    new = [failure for failure in failures if not is_known(failure, checked_by[failure], baseline)]
    if new:
        raise FailureGroup(new) from None
