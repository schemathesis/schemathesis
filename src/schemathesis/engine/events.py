from __future__ import annotations

import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from schemathesis.core.behaviors import BehaviorCounts
from schemathesis.core.errors import HookExecutionError, InvalidSchema, RejectedSchemaDefinition
from schemathesis.core.failures import Failure
from schemathesis.core.schema_analysis import SchemaWarning
from schemathesis.core.warnings import SchemathesisWarning
from schemathesis.engine import Status
from schemathesis.engine.errors import EngineErrorInfo
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.run import Phase, PhaseName

if TYPE_CHECKING:
    from queue import Queue

    from schemathesis.engine import StopReason
    from schemathesis.engine.run.setup import SetupPayload

EventGenerator = Generator["EngineEvent", None, None]


@dataclass
class EngineEvent:
    """An event within the engine's lifecycle."""

    id: uuid.UUID
    timestamp: float
    # Indicates whether this event is the last in the event stream
    is_terminal = False


@dataclass
class EngineStarted(EngineEvent):
    """Start of an engine."""

    payload: Any | None

    __slots__ = ("id", "timestamp", "payload")

    def __init__(self, *, payload: Any | None = None) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.payload = payload


@dataclass
class PhaseEvent(EngineEvent):
    """Event associated with a specific execution phase."""

    phase: Phase


@dataclass(slots=True)
class StatefulPhasePayload:
    inferred_transitions: int
    # Transition counts measured after inference, over the same edge population the state machine traverses
    transitions_total: int
    transitions_selected: int


@dataclass
class PhaseStarted(PhaseEvent):
    """Start of an execution phase."""

    payload: StatefulPhasePayload | None
    # Labels of the operations this pass is limited to; `None` means every selected operation.
    operations: frozenset[str] | None

    __slots__ = ("id", "timestamp", "phase", "payload", "operations")

    def __init__(
        self, *, phase: Phase, payload: StatefulPhasePayload | None, operations: frozenset[str] | None = None
    ) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase
        self.payload = payload
        self.operations = operations


@dataclass
class PhaseFinished(PhaseEvent):
    """End of an execution phase."""

    status: Status
    payload: SetupPayload | None

    __slots__ = ("id", "timestamp", "phase", "status", "payload")

    def __init__(self, *, phase: Phase, status: Status, payload: SetupPayload | None) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase
        self.status = status
        self.payload = payload


@dataclass
class SetupWarnings(PhaseEvent):
    """Setup discovered warnings about the schema or the application code."""

    warnings: list[SchemaWarning]

    __slots__ = ("id", "timestamp", "phase", "warnings")

    def __init__(self, *, phase: Phase, warnings: list[SchemaWarning]) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase
        self.warnings = warnings


@dataclass
class TestEvent(EngineEvent):
    pass


@dataclass
class SuiteStarted(TestEvent):
    """Before executing a set of scenarios."""

    phase: PhaseName

    __slots__ = ("id", "timestamp", "phase")

    def __init__(self, *, phase: PhaseName) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase


@dataclass
class SuiteFinished(TestEvent):
    """After executing a set of test scenarios."""

    phase: PhaseName
    status: Status

    __slots__ = ("id", "timestamp", "phase", "status")

    def __init__(self, *, id: uuid.UUID, phase: PhaseName, status: Status) -> None:
        self.id = id
        self.timestamp = time.time()
        self.phase = phase
        self.status = status


@dataclass
class ScenarioEvent(TestEvent):
    suite_id: uuid.UUID


@dataclass
class ScenarioStarted(ScenarioEvent):
    """Before executing a grouped set of test steps."""

    phase: PhaseName

    __slots__ = ("id", "timestamp", "phase", "suite_id", "label")

    def __init__(self, *, phase: PhaseName, suite_id: uuid.UUID, label: str | None) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase
        self.suite_id = suite_id
        self.label = label


@dataclass
class ScenarioFinished(ScenarioEvent):
    """After executing a grouped set of test steps."""

    phase: PhaseName
    status: Status
    recorder: ScenarioRecorder
    elapsed_time: float
    skip_reason: str | None
    skip_warning: SchemathesisWarning | None
    # Whether this is a scenario that tries to reproduce a failure
    is_final: bool

    __slots__ = (
        "id",
        "timestamp",
        "phase",
        "suite_id",
        "label",
        "status",
        "recorder",
        "elapsed_time",
        "skip_reason",
        "skip_warning",
        "is_final",
    )

    def __init__(
        self,
        *,
        id: uuid.UUID,
        phase: PhaseName,
        suite_id: uuid.UUID,
        label: str | None,
        status: Status,
        recorder: ScenarioRecorder,
        elapsed_time: float,
        skip_reason: str | None,
        is_final: bool,
        skip_warning: SchemathesisWarning | None = None,
    ) -> None:
        self.id = id
        self.timestamp = time.time()
        self.phase = phase
        self.suite_id = suite_id
        self.label = label
        self.status = status
        self.recorder = recorder
        self.elapsed_time = elapsed_time
        self.skip_reason = skip_reason
        self.skip_warning = skip_warning
        self.is_final = is_final

    @property
    def is_test_scenario(self) -> bool:
        # Sign-up and login calls prepare the run; reports that count tests leave them out.
        return self.phase is not PhaseName.SETUP


def put_skipped_scenario(
    event_queue: Queue[EngineEvent],
    label: str,
    phase: PhaseName,
    suite_id: uuid.UUID,
    *,
    skip_reason: str | None,
    skip_warning: SchemathesisWarning | None = None,
) -> None:
    """Report an operation that is not tested in this phase as a scenario that started and was skipped."""
    for event in iter_skipped_scenario(label, phase, suite_id, skip_reason=skip_reason, skip_warning=skip_warning):
        event_queue.put(event)


def iter_skipped_scenario(
    label: str,
    phase: PhaseName,
    suite_id: uuid.UUID,
    *,
    skip_reason: str | None,
    skip_warning: SchemathesisWarning | None = None,
) -> EventGenerator:
    """Events of an operation that is not tested in this phase: a scenario that started and was skipped."""
    started = ScenarioStarted(label=label, phase=phase, suite_id=suite_id)
    yield started
    yield ScenarioFinished(
        id=started.id,
        suite_id=suite_id,
        phase=phase,
        label=label,
        status=Status.SKIP,
        recorder=ScenarioRecorder(label=label),
        elapsed_time=0.0,
        skip_reason=skip_reason,
        skip_warning=skip_warning,
        is_final=True,
    )


@dataclass
class FuzzScenarioStarted(ScenarioEvent):
    """Before executing a fuzz scenario (multi-operation sequence)."""

    worker_id: int

    __slots__ = ("id", "timestamp", "suite_id", "worker_id")

    def __init__(self, *, suite_id: uuid.UUID, worker_id: int) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.suite_id = suite_id
        self.worker_id = worker_id


@dataclass
class FuzzScenarioFinished(ScenarioEvent):
    """After executing a fuzz scenario."""

    worker_id: int
    recorder: ScenarioRecorder
    status: Status
    elapsed_time: float

    __slots__ = ("id", "timestamp", "suite_id", "worker_id", "recorder", "status", "elapsed_time")

    def __init__(
        self,
        *,
        id: uuid.UUID,
        suite_id: uuid.UUID,
        worker_id: int,
        recorder: ScenarioRecorder,
        status: Status,
        elapsed_time: float,
    ) -> None:
        self.id = id
        self.timestamp = time.time()
        self.suite_id = suite_id
        self.worker_id = worker_id
        self.recorder = recorder
        self.status = status
        self.elapsed_time = elapsed_time


@dataclass
class Interrupted(EngineEvent):
    """If execution was interrupted by Ctrl-C, or a received SIGTERM."""

    phase: PhaseName | None

    __slots__ = ("id", "timestamp", "phase")

    def __init__(self, *, phase: PhaseName | None) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.phase = phase


@dataclass
class NonFatalError(EngineEvent):
    """Error that doesn't halt execution but should be reported."""

    info: EngineErrorInfo
    value: Exception
    phase: PhaseName | None
    label: str
    related_to_operation: bool
    # The recorded case that `st replay` can send again.
    case_id: str | None

    __slots__ = ("id", "timestamp", "info", "value", "phase", "label", "related_to_operation", "case_id")

    def __init__(
        self,
        *,
        error: Exception,
        phase: PhaseName | None,
        label: str,
        related_to_operation: bool,
        code_sample: str | None = None,
        case_id: str | None = None,
    ) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.info = EngineErrorInfo(error=error, code_sample=code_sample)
        self.value = error
        self.phase = phase
        self.label = label
        self.related_to_operation = related_to_operation
        self.case_id = case_id

    @property
    def error_type(self) -> type[Exception]:
        """The kind of error reports show once per operation."""
        # A definition its own draft rejects is one schema error, whichever generation path found it
        if isinstance(self.value, RejectedSchemaDefinition):
            return InvalidSchema
        return type(self.value)

    def __eq__(self, other: object) -> bool:
        assert isinstance(other, NonFatalError)
        return self.label == other.label and self.error_type is other.error_type

    def __hash__(self) -> int:
        return hash((self.label, self.error_type))


def hook_error(phase: PhaseName, error: HookExecutionError) -> NonFatalError:
    """A run-level error raised by a user hook."""
    return NonFatalError(error=error, phase=phase, label=f"`{error.hook_name}` hook", related_to_operation=False)


def fail_phase(phase: Phase, error: Exception, *, label: str) -> EventGenerator:
    """Events of a phase that errored before testing anything."""
    yield NonFatalError(error=error, phase=phase.name, label=label, related_to_operation=False)
    yield PhaseFinished(phase=phase, status=Status.ERROR, payload=None)


@dataclass
class FatalError(EngineEvent):
    """Internal error in the engine."""

    exception: Exception
    is_terminal = True

    __slots__ = ("id", "timestamp", "exception")

    def __init__(self, *, exception: Exception) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.exception = exception


@dataclass(slots=True)
class CacheRunMetrics:
    """End-of-run cache-effectiveness metrics, surfaced for downstream analysis tooling."""

    # Denominator for "share of signal recovered from cache": distinct error-feedback
    # observations the store accumulated this run (live discovery + entries restored from cache).
    observations_total: int = 0


@dataclass(slots=True)
class RunSummary:
    """End-of-run summary stored in `EngineFinished.payload`."""

    cache: CacheRunMetrics = field(default_factory=CacheRunMetrics)
    # Number of successful reactive-auth-refresh recoveries this run.
    reauth_count: int = 0
    # Whether the reauth circuit breaker tripped this run.
    reauth_broke: bool = False
    # Behavior counts by operation label.
    behaviors: dict[str, BehaviorCounts] = field(default_factory=dict)


@dataclass
class EngineFinished(EngineEvent):
    """The final event of the run. No more events after this point."""

    is_terminal = True
    running_time: float
    stop_reason: StopReason
    payload: RunSummary | None
    # Failures from class-based `after_run`.
    failures: list[Failure]
    # Class-based checks whose `after_run` did not run because the run stopped early.
    skipped_checks: list[str]

    __slots__ = ("id", "timestamp", "running_time", "stop_reason", "payload", "failures", "skipped_checks")

    def __init__(
        self,
        *,
        running_time: float,
        stop_reason: StopReason,
        payload: RunSummary | None = None,
        failures: list[Failure] | None = None,
        skipped_checks: list[str] | None = None,
    ) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.running_time = running_time
        self.stop_reason = stop_reason
        self.payload = payload
        self.failures = failures if failures is not None else []
        self.skipped_checks = skipped_checks if skipped_checks is not None else []


@dataclass
class RateLimitRetry(EngineEvent):
    """Emitted when a 429 response triggers an automatic retry wait."""

    operation: str
    delay: float
    retries_left: int

    __slots__ = ("id", "timestamp", "operation", "delay", "retries_left")

    def __init__(self, *, operation: str, delay: float, retries_left: int) -> None:
        self.id = uuid.uuid4()
        self.timestamp = time.time()
        self.operation = operation
        self.delay = delay
        self.retries_left = retries_left
