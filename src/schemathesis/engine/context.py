from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from schemathesis.auths import ReauthState
from schemathesis.checks import ClassBasedChecks
from schemathesis.config import CoveragePhaseConfig, ExamplesPhaseConfig, FuzzingPhaseConfig, ProjectConfig
from schemathesis.core.behaviors import BehaviorStore, Exchange
from schemathesis.core.error_feedback import ErrorFeedbackStore
from schemathesis.core.error_feedback.collector import record_observations
from schemathesis.core.failures import Failure
from schemathesis.core.statistic import StatefulInference
from schemathesis.engine._lazy import LazyInit
from schemathesis.engine.control import ExecutionControl
from schemathesis.engine.health import HealthState
from schemathesis.engine.link_calibration import LinkCalibrationState
from schemathesis.engine.observations import Observations
from schemathesis.engine.outage import ServerMonitor, ServerStatus
from schemathesis.engine.run import PhaseName
from schemathesis.engine.run.cache import Cache
from schemathesis.engine.supervisor import Supervisor
from schemathesis.generation import derive_operation_seed, derive_repeat_seed
from schemathesis.generation.case import Case
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.feedback import AuthHeaderLog, FeedbackSources
from schemathesis.python._constants.orchestrator import build_constants_pool
from schemathesis.python._constants.pool import ConstantsPool
from schemathesis.schemas import APIOperation

if TYPE_CHECKING:
    from types import TracebackType

    import requests

    from schemathesis.core.error_feedback.store import Observation
    from schemathesis.core.spec import ApiSchema
    from schemathesis.core.transport import Response
    from schemathesis.engine import StopReason
    from schemathesis.engine.recorder import ResponseOutcome, ScenarioRecorder
    from schemathesis.resources import ExtraDataSource


class _SliceBudget:
    """Splits the time left in the run evenly over the operations still to be dispatched."""

    __slots__ = ("_remaining_operations", "_lock")

    def __init__(self, total_operations: int) -> None:
        self._remaining_operations = total_operations
        self._lock = threading.Lock()

    def take(self, deadline: float) -> float:
        """Take one operation's share; time earlier operations left unused flows to later ones.

        Shares assume sequential operations, so several workers may finish early: budget wasted, no operation starved.
        """
        with self._lock:
            remaining_operations = max(self._remaining_operations, 1)
            self._remaining_operations -= 1
        now = time.monotonic()
        return now + max(deadline - now, 0.0) / remaining_operations


class TransportKwargs(TypedDict, total=False):
    """Request settings the engine passes to the transport for every call."""

    headers: dict[str, str]
    max_redirects: int | None
    verify: bool | str | None
    cert: str | tuple[str, str] | None
    timeout: float | int
    proxies: dict[str, str]
    session: requests.Session


@dataclass(slots=True)
class SendOutcome:
    """What the first send of an input produced; later copies of the input repeat it."""

    error: BaseException | None
    traceback: TracebackType | None
    response: ResponseOutcome | None


@dataclass
class EngineContext:
    schema: ApiSchema
    control: ExecutionControl
    outcome_cache: dict[int, SendOutcome]
    start_time: float
    observations: Observations | None
    link_calibration: LinkCalibrationState | None
    behaviors: BehaviorStore

    __slots__ = (
        "schema",
        "control",
        "outcome_cache",
        "health",
        "server",
        "behaviors",
        "link_calibration",
        "start_time",
        "observations",
        "_thread_local",
        "_slice_budget",
        "_reserved_time",
        "cycle_index",
        "_stateful_suites",
        "_transport_kwargs_cache",
        "_extra_data_source",
        "_extra_data_source_lock",
        "_error_feedback",
        "_error_feedback_lock",
        "_supervisor",
        "_supervisor_lock",
        "_cache",
        "_cache_lock",
        "_checks",
        "_checks_lock",
        "_constants_pool",
        "_constants_pool_lock",
        "coverage_session",
        "held_back_cases",
        "failed_operations",
        "stateful_failures",
        "known_behavior_counts",
        "stale_passes",
        "has_skipped_stale_operation",
        "valid_only",
        "auth_header_log",
        "reauth",
    )

    def __init__(
        self,
        *,
        schema: ApiSchema,
        stop_event: threading.Event,
        observations: Observations | None = None,
        max_time: int | None = None,
        is_continuous: bool = False,
    ) -> None:
        self.schema = schema
        schema.raise_app_exceptions = False
        self.start_time = time.monotonic()
        self.control = ExecutionControl(
            stop_event=stop_event,
            max_failures=schema.config.max_failures,
            max_time=max_time,
            is_continuous=is_continuous,
            start_time=self.start_time,
        )
        self.outcome_cache = {}
        self.health = HealthState()
        self.server = ServerMonitor(health=self.health, control=self.control)
        self.behaviors = BehaviorStore(sources=schema.behavior_sources)
        self.link_calibration = LinkCalibrationState() if schema.config.phases.stateful.link_calibration else None
        self.observations = observations
        self._thread_local = threading.local()
        self._slice_budget: _SliceBudget | None = None
        self._reserved_time = 0.0
        self.cycle_index = 0
        self._stateful_suites = 0
        self._transport_kwargs_cache: dict[str | None, TransportKwargs] = {}
        self._extra_data_source = LazyInit.UNSET
        self._extra_data_source_lock = threading.Lock()
        self._error_feedback = LazyInit.UNSET
        self._error_feedback_lock = threading.Lock()
        self._supervisor = LazyInit.UNSET
        self._supervisor_lock = threading.Lock()
        self._cache = LazyInit.UNSET
        self._cache_lock = threading.Lock()
        self._checks = LazyInit.UNSET
        self._checks_lock = threading.Lock()
        self._constants_pool = LazyInit.UNSET
        self._constants_pool_lock = threading.Lock()
        self.reauth = ReauthState(retry_on_statuses=schema.reauth_retry_statuses)
        # Coverage generation state lives and dies with the run.
        self.coverage_session = GenerationSession()
        # Coverage cases a server may not survive, per operation, sent once every other coverage case went out.
        self.held_back_cases: dict[str, list[Case]] = {}
        # Operations whose fuzzing already failed in this run.
        self.failed_operations: set[str] = set()
        # Failures stateful testing reported, kept across its turns so later turns skip them.
        self.stateful_failures: set[Failure] = set()
        # Distinct behaviors each operation had shown by its last fuzzing pass, and its passes in a row without a new one.
        self.known_behavior_counts: dict[str, int] = {}
        self.stale_passes: dict[str, int] = {}
        # Whether the current cycle held an operation back for showing nothing new.
        self.has_skipped_stale_operation = False
        # Whether fuzzing sends only valid requests, to reach operations that have not accepted one yet.
        self.valid_only = False
        self.auth_header_log = AuthHeaderLog()

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    @property
    def config(self) -> ProjectConfig:
        return self.schema.config

    @property
    def running_time(self) -> float:
        return time.monotonic() - self.start_time

    @property
    def has_to_stop(self) -> bool:
        return self.control.is_stopped

    @property
    def is_interrupted(self) -> bool:
        return self.control.is_interrupted

    @property
    def has_reached_time_limit(self) -> bool:
        return self.control.has_reached_time_limit

    @property
    def has_reached_the_failure_limit(self) -> bool:
        return self.control.has_reached_the_failure_limit

    @property
    def stop_reason(self) -> StopReason:
        return self.control.stop_reason

    def record_observations(self, recorder: ScenarioRecorder) -> None:
        if self.observations is not None:
            self.observations.extract_observations_from(recorder)

    def record_behavior(self, case: Case, response: Response) -> None:
        declared = case.operation.query
        self.behaviors.record(
            operation_label=case.operation.label,
            exchange=Exchange(
                case=case,
                response=response,
                query_parameters=frozenset(name for name in case.query if name in declared),
            ),
        )

    def record_error_feedback(
        self,
        *,
        case: Case,
        response: Response,
        recorder: ScenarioRecorder,
        observations: tuple[Observation, ...],
        transport_kwargs: TransportKwargs,
    ) -> None:
        """Route one response into the error-feedback store: field-level, then schema-level observations."""
        assert self.error_feedback is not None
        record_observations(
            store=self.error_feedback,
            operation=case.operation,
            case=case,
            observations=observations,
            cache_writer=self.cache.writer,
        )
        case.operation.schema.record_runtime_observations(
            store=self.error_feedback,
            recorder=recorder,
            case=case,
            response=response,
            transport_kwargs=dict(transport_kwargs),
            cache_writer=self.cache.writer,
        )

    def apply_stateful_inference(self) -> StatefulInference:
        """Discover spec-specific stateful transitions; return the counts available."""
        return self.schema.apply_stateful_inference(self.observations)

    def feedback_for(self, *, operation: APIOperation, phase: PhaseName) -> FeedbackSources:
        """Runtime signals that guide generation for one operation in one phase."""
        return FeedbackSources(
            extra_data_source=self._extra_data_source_for(operation=operation, phase=phase),
            error_feedback=self.error_feedback,
            constants_value_source=self.constants_value_source(),
            auth_header_log=self.auth_header_log,
            auth_headers=self.auth_header_log.get(operation.label),
        )

    def _extra_data_source_for(self, *, operation: APIOperation, phase: PhaseName) -> ExtraDataSource | None:
        # Extra data sources augment generation only when enabled for this phase.
        phase_config = self.config.phases_for(operation=operation).get_by_name(name=phase.value)
        if isinstance(phase_config, (FuzzingPhaseConfig, ExamplesPhaseConfig, CoveragePhaseConfig)) and (
            phase_config.extra_data_sources.is_enabled and self.extra_data_source is not None
        ):
            return self.extra_data_source
        return None

    def record_origin(self, case: Case, response: Response) -> None:
        """Note which resources in the response the API had before the run."""
        if self.extra_data_source is not None:
            self.extra_data_source.record_origin(operation=case.operation, response=response, case=case)

    def deletes_existing_data(self, case: Case) -> bool:
        """Whether `case` deletes a resource the API had before the run."""
        # The run may depend on such data, for example on the account it signs in with.
        return self.extra_data_source is not None and self.extra_data_source.deletes_existing_data(
            operation=case.operation, case=case
        )

    def constants_value_source(self) -> ConstantsPool | None:
        # The pool is read-only during draws and values are picked with randomness drawn through Hypothesis, so strategies stay reproducible.
        if self.constants_pool.is_empty():
            return None
        return self.constants_pool

    def stop(self) -> None:
        self.control.stop()

    def check_server_status(self, exc: Exception) -> ServerStatus:
        """Stop the run when a refused or reset connection means the server went away for good."""
        status = self.server.check_status(exc)
        if status is ServerStatus.DOWN:
            self.control.is_server_unavailable = True
        return status

    def cache_outcome(self, key: int, error: BaseException | None, *, response: ResponseOutcome | None = None) -> None:
        # Keep the first traceback so every replay reports it once instead of stacking frames on it.
        traceback = None if error is None else error.__traceback__
        self.outcome_cache[key] = SendOutcome(error=error, traceback=traceback, response=response)

    def get_cached_outcome(self, key: int) -> SendOutcome | None:
        return self.outcome_cache.get(key)

    def get_session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is not None:
            return session
        from schemathesis.transport.requests import ManagedCookiesSession

        # One session serves every operation on this thread, so auth, headers and TLS settings travel with each request.
        session = ManagedCookiesSession()
        session.headers = {}
        self._thread_local.session = session
        return session

    @property
    def cycle_seed(self) -> int | None:
        """Run seed mixed with the cycle, so a repeat covers ground the last one did not."""
        return derive_repeat_seed(self.config.seed, self.cycle_index)

    def operation_seed(self, operation: APIOperation) -> int | None:
        """Cycle seed mixed with the operation label, so operations with identical parameters draw different inputs."""
        return derive_operation_seed(self.cycle_seed, operation.label)

    def repeat_seed(self, operation: APIOperation) -> int | None:
        """Fixed seed for a repeat of a deterministic run, so it does not replay the first pass."""
        if self.cycle_index == 0:
            return None
        return derive_operation_seed(derive_repeat_seed(0, self.cycle_index), operation.label)

    def next_stateful_seed(self) -> int | None:
        """Seed for the next stateful suite; every suite in the run gets its own, cycles included."""
        index = self._stateful_suites
        self._stateful_suites += 1
        return derive_repeat_seed(self.config.seed, index)

    def reserve_time(self, seconds: float) -> None:
        """Hold back part of the budget so a later phase is not starved by the ones before it."""
        self._reserved_time = seconds

    def reset_operation_slices(self, total_operations: int) -> None:
        """Reset the per-operation time share at the start of a unit phase."""
        self._slice_budget = _SliceBudget(total_operations)

    def take_operation_slice(self) -> None:
        """Take this worker's share of the remaining time for the operation it picked up."""
        deadline = self.control.deadline
        budget = self._slice_budget
        if deadline is None or budget is None:
            self._thread_local.slice_deadline = None
            return
        self._thread_local.slice_deadline = budget.take(deadline - self._reserved_time)

    def clear_operation_slice(self) -> None:
        """Let this worker finish the operation it holds without the deadline of its share."""
        self._thread_local.slice_deadline = None

    @property
    def is_operation_slice_expired(self) -> bool:
        deadline = getattr(self._thread_local, "slice_deadline", None)
        return deadline is not None and time.monotonic() >= deadline

    def get_transport_kwargs(self, operation: APIOperation | None = None) -> TransportKwargs:
        key = operation.label if operation is not None else None
        cached = self._transport_kwargs_cache.get(key)
        if cached is None:
            config = self.config
            settings = config.request_settings_for(operation=operation)
            cached = TransportKwargs(
                headers=config.headers_for(operation=operation),
                max_redirects=config.max_redirects_for(operation=operation),
                verify=settings.verify,
                cert=settings.cert,
            )
            # An explicit `None` would override the transport's default timeout and let a request hang forever.
            if settings.timeout is not None:
                cached["timeout"] = settings.timeout
            proxies = settings.proxies
            if proxies is not None:
                cached["proxies"] = proxies
            self._transport_kwargs_cache[key] = cached
        kwargs = cached.copy()
        if operation is not None:
            override = self.health.timeout_override(operation.label)
            if override is not None:
                base_timeout = kwargs.get("timeout")
                if base_timeout is None or override < base_timeout:
                    kwargs["timeout"] = override
        kwargs["session"] = self.get_session()
        return kwargs

    # Real data that augments generation; lazy to support per-operation configuration overrides.
    extra_data_source: LazyInit[ExtraDataSource | None] = LazyInit(lambda ctx: ctx.schema.create_extra_data_source())

    # Parser observations from 4xx responses; `None` when disabled by config.
    error_feedback: LazyInit[ErrorFeedbackStore | None] = LazyInit(
        lambda ctx: ErrorFeedbackStore() if ctx.config.phases.fuzzing.error_feedback.is_enabled else None
    )

    supervisor: LazyInit[Supervisor] = LazyInit(lambda ctx: Supervisor())

    cache: LazyInit[Cache] = LazyInit(lambda ctx: Cache(ctx))

    # Per-run class-based check instances, shared across worker threads.
    checks: LazyInit[ClassBasedChecks] = LazyInit(
        lambda ctx: ClassBasedChecks.from_registry(config=ctx.config.checks_config_for())
    )

    # Constants from user-defined sources and the loaded app, extracted once per run.
    constants_pool: LazyInit[ConstantsPool] = LazyInit(lambda ctx: build_constants_pool(ctx.schema))


def make_session(config: ProjectConfig, *, operation: APIOperation | None = None) -> requests.Session:
    from schemathesis.transport.requests import ManagedCookiesSession

    session = ManagedCookiesSession()
    session.headers = {}
    settings = config.request_settings_for(operation=operation)
    session.verify = settings.verify
    auth = config.auth_for(operation=operation)
    if auth is not None:
        session.auth = auth
    headers = config.headers_for(operation=operation)
    if headers:
        session.headers.update(headers)
    if settings.cert is not None:
        session.cert = settings.cert
    if settings.proxy is not None:
        session.proxies["all"] = settings.proxy
    return session
