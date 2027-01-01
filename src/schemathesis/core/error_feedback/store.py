from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Set
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TypeAlias

from schemathesis.core.parameters import ParameterLocation

# Path into a request payload: strings index objects, integers index arrays.
ParameterPath: TypeAlias = tuple[str | int, ...]

# Bound per (operation, location) bucket; lowest-count entry is evicted at the cap.
MAX_ENTRIES_PER_BUCKET = 100
# How often the unsent coverage cases of one operation are replaced because of new feedback.
MAX_REBUILDS = 3


class ObservationKind(StrEnum):
    """Kinds of signal a parser can extract from a 4xx body."""

    MUST_NOT_BE_BLANK = "must_not_be_blank"
    SIZE_BOUND = "size_bound"
    FORMAT = "format"
    NUMERIC_BOUND = "numeric_bound"
    PATTERN = "pattern"
    TYPE_MISMATCH = "type_mismatch"
    DATE_TIME_SHAPE = "date_time_shape"
    ENUM = "enum"
    REQUIRES_AUTHENTICATION = "requires_authentication"
    UNEXPECTED_PROPERTY = "unexpected_property"
    FORBIDS_ADDITIONAL_PROPERTIES = "forbids_additional_properties"


@dataclass(frozen=True, slots=True)
class SizeBoundPayload:
    """Size bounds of a string, array or object (`minLength`, `minItems`, `minProperties` and their max pairs).

    A bound is `None` when the error names only the violated side; the store merges observations of both sides.
    """

    min: int | None
    max: int | None


@dataclass(frozen=True, slots=True)
class FormatPayload:
    """JSON Schema `format` name (`email`, `uri`, `uuid`, ...), applied only to properties that declare no format."""

    name: str


class BoundDirection(StrEnum):
    MIN = "min"
    MAX = "max"


@dataclass(frozen=True, slots=True)
class NumericBoundPayload:
    """One side of a numeric range; `exclusive` excludes the bound itself."""

    bound: int | float
    direction: BoundDirection
    exclusive: bool


@dataclass(frozen=True, slots=True)
class PatternPayload:
    """Regex taken verbatim from an error message.

    The consumer rewrites Java-only constructs (PCRE escapes, POSIX classes, Python anchors) before writing `pattern`.
    """

    regex: str


@dataclass(frozen=True, slots=True)
class TypeMismatchPayload:
    """A JSON Schema type name, or a framework type such as a Java class name.

    The consumer fixes `type` for JSON Schema type names and maps anything else to a `format`.
    """

    type_name: str


class DateTimeShape(StrEnum):
    """What a server that refuses RFC 3339 date-times accepts in their place."""

    DATE = "date"
    ZONELESS = "zoneless"
    # A space between the date and the time.
    ZONELESS_SPACED = "zoneless_spaced"
    # Two digits, the day or the month, come before the year.
    DAY_FIRST_DATE = "day_first_date"
    DAY_FIRST_DATE_TIME = "day_first_date_time"


@dataclass(frozen=True, slots=True)
class DateTimeShapePayload:
    """The shape a date-time parse error reveals."""

    shape: DateTimeShape


@dataclass(frozen=True, slots=True)
class EnumPayload:
    """Allowed values from an error message, written as the property's `enum`."""

    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RequiresAuthPayload:
    """The operation requires the named security scheme; consumers add it to the operation's security requirements.

    Recorded when a retry with the scheme's configured credentials succeeds after an auth failure.
    """

    scheme_name: str


ObservationPayload = (
    SizeBoundPayload
    | FormatPayload
    | NumericBoundPayload
    | PatternPayload
    | TypeMismatchPayload
    | DateTimeShapePayload
    | EnumPayload
    | RequiresAuthPayload
    | None
)


@dataclass(frozen=True, slots=True)
class Observation:
    """One field-level signal observed from a single 4xx response."""

    operation_label: str
    location: ParameterLocation
    parameter_path: ParameterPath
    kind: ObservationKind
    raw_message: str
    payload: ObservationPayload = None


_EntryKey = tuple[ParameterPath, ObservationKind, object]
_BucketKey = tuple[str, ParameterLocation]


def _entry_key(observation: Observation) -> _EntryKey:
    # Each payload variant on one (path, kind) gets its own slot, except size bounds, whose min and max merge.
    payload = observation.payload
    discriminator: BoundDirection | str | tuple[str, ...] | None
    if isinstance(payload, NumericBoundPayload):
        discriminator = payload.direction
    elif isinstance(payload, FormatPayload):
        discriminator = payload.name
    elif isinstance(payload, PatternPayload):
        discriminator = payload.regex
    elif isinstance(payload, EnumPayload):
        discriminator = payload.values
    elif isinstance(payload, TypeMismatchPayload):
        discriminator = payload.type_name
    elif isinstance(payload, DateTimeShapePayload):
        discriminator = payload.shape
    else:
        discriminator = None
    return (observation.parameter_path, observation.kind, discriminator)


def observation_fingerprint(observation: Observation) -> str:
    """Dedup key across all buckets: `(operation_label, location, parameter_path, kind, payload-discriminator)`."""
    bucket = observation.operation_label, observation.location.value
    path, kind, discriminator = _entry_key(observation)
    if isinstance(discriminator, BoundDirection):
        discriminator = discriminator.value
    return repr((bucket, tuple(path), kind.value, discriminator))


@dataclass(slots=True)
class _Entry:
    """Dedup state for one (path, kind): canonical first-seen Observation + running count."""

    canonical: Observation
    count: int = 0


@dataclass(slots=True)
class _OperationFeedback:
    """How much feedback one operation got, and how much of it its coverage cases already use."""

    # New or changed observations; evicted ones stay counted.
    changes: Counter[ObservationKind] = field(default_factory=Counter)
    used: int = 0
    rebuilds: int = 0

    def total(self, kinds: Set[ObservationKind]) -> int:
        return sum(count for kind, count in self.changes.items() if kind in kinds)


class ErrorFeedbackStore:
    """Thread-safe store of parser observations with a `generation` counter that strategy caches key on.

    `generation` changes only at `checkpoint()` after new feedback, so it stays fixed during a Hypothesis suite.
    """

    __slots__ = ("_buckets", "_operations", "_lock", "_generation", "_changed")

    def __init__(self) -> None:
        self._buckets: dict[_BucketKey, dict[_EntryKey, _Entry]] = {}
        self._operations: dict[str, _OperationFeedback] = {}
        self._lock = threading.Lock()
        self._generation = 0
        # Whether the observations visible to strategies changed since the last checkpoint.
        self._changed = False

    @property
    def generation(self) -> int:
        return self._generation

    def checkpoint(self) -> None:
        """Engine-side boundary marker; never call from inside a Hypothesis suite."""
        with self._lock:
            if self._changed:
                self._generation += 1
                self._changed = False

    def mark_used(self, operation_label: str, kinds: Set[ObservationKind]) -> None:
        """Note that the operation's cases are about to be built with everything recorded so far."""
        with self._lock:
            operation = self._operations.get(operation_label)
            if operation is not None:
                operation.used = operation.total(kinds)

    def take_unused(self, kinds: Set[ObservationKind]) -> frozenset[str]:
        """Operations with feedback of these `kinds` that no case uses yet; it counts as used from now on."""
        taken = set()
        with self._lock:
            for label, operation in self._operations.items():
                total = operation.total(kinds)
                if total > operation.used:
                    operation.used = total
                    taken.add(label)
        return frozenset(taken)

    def should_rebuild(self, operation_label: str, kinds: Set[ObservationKind]) -> bool:
        """Whether the operation's unsent cases miss feedback of these `kinds` and may still be replaced."""
        with self._lock:
            operation = self._operations.get(operation_label)
            return (
                operation is not None and operation.rebuilds < MAX_REBUILDS and operation.total(kinds) > operation.used
            )

    def count_rebuild(self, operation_label: str) -> None:
        with self._lock:
            self._operations[operation_label].rebuilds += 1

    def distinct_observations(self) -> int:
        with self._lock:
            return sum(len(bucket) for bucket in self._buckets.values())

    def record(self, observation: Observation) -> None:
        """Insert with dedup on (path, kind, payload-discriminator); evicts the lowest-count entry when full."""
        bucket_key: _BucketKey = (observation.operation_label, observation.location)
        entry_key = _entry_key(observation)
        with self._lock:
            bucket = self._buckets.setdefault(bucket_key, {})
            entry = bucket.get(entry_key)
            if entry is None:
                if len(bucket) >= MAX_ENTRIES_PER_BUCKET:
                    # Drop the weakest signal so a noisy bucket can't lock out new ones.
                    victim = min(bucket, key=lambda k: bucket[k].count)
                    del bucket[victim]
                bucket[entry_key] = _Entry(
                    canonical=observation,
                    count=1,
                )
                self._count_change(observation)
            else:
                entry.count += 1
                # Validators may report one side of a size bound; merge both sides into the canonical payload.
                if isinstance(observation.payload, SizeBoundPayload) and isinstance(
                    entry.canonical.payload, SizeBoundPayload
                ):
                    merged = SizeBoundPayload(
                        min=observation.payload.min
                        if observation.payload.min is not None
                        else entry.canonical.payload.min,
                        max=observation.payload.max
                        if observation.payload.max is not None
                        else entry.canonical.payload.max,
                    )
                    if merged != entry.canonical.payload:
                        entry.canonical = replace(entry.canonical, payload=merged)
                        self._count_change(observation)

    def _count_change(self, observation: Observation) -> None:
        self._changed = True
        self._operations.setdefault(observation.operation_label, _OperationFeedback()).changes[observation.kind] += 1

    def observations(
        self,
        *,
        operation_label: str,
        location: ParameterLocation,
    ) -> tuple[Observation, ...]:
        """Snapshot of every observation for one (operation, location).

        One occurrence suffices: parsers emit only on framework-specific matches; waiting lets wrong examples through.
        """
        with self._lock:
            bucket = self._buckets.get((operation_label, location))
            if bucket is None:
                return ()
            return tuple(entry.canonical for entry in bucket.values())
