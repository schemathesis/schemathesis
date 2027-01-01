from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from schemathesis.core.error_feedback import (
    BoundDirection,
    EnumPayload,
    ErrorFeedbackStore,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    ObservationPayload,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
    observation_fingerprint,
)
from schemathesis.core.error_feedback.store import MAX_ENTRIES_PER_BUCKET
from schemathesis.core.parameters import ParameterLocation


def _observation(
    *,
    kind: ObservationKind,
    payload: ObservationPayload,
    path: tuple[str, ...] = ("email",),
    location: ParameterLocation = ParameterLocation.BODY,
) -> Observation:
    return Observation(
        operation_label="POST /v1/foo",
        location=location,
        parameter_path=path,
        kind=kind,
        raw_message="",
        payload=payload,
    )


_PAYLOAD_VARIANTS = [
    (ObservationKind.FORMAT, FormatPayload(name="email"), FormatPayload(name="idn-email")),
    (ObservationKind.PATTERN, PatternPayload(regex="^a$"), PatternPayload(regex="^b$")),
    (ObservationKind.ENUM, EnumPayload(values=("a", "b")), EnumPayload(values=("c", "d"))),
    (
        ObservationKind.TYPE_MISMATCH,
        TypeMismatchPayload(type_name="java.lang.String"),
        TypeMismatchPayload(type_name="java.time.LocalDate"),
    ),
]
_PAYLOAD_VARIANT_IDS = ["format", "pattern", "enum", "type_mismatch"]


@pytest.mark.parametrize(("kind", "left", "right"), _PAYLOAD_VARIANTS, ids=_PAYLOAD_VARIANT_IDS)
def test_distinct_payload_variants_keep_separate_slots(kind, left, right):
    store = ErrorFeedbackStore()
    store.record(_observation(kind=kind, payload=left))
    store.record(_observation(kind=kind, payload=right))
    assert {
        observation.payload
        for observation in store.observations(operation_label="POST /v1/foo", location=ParameterLocation.BODY)
    } == {left, right}


@pytest.mark.parametrize(("kind", "left", "right"), _PAYLOAD_VARIANTS, ids=_PAYLOAD_VARIANT_IDS)
def test_distinct_payload_variants_produce_distinct_fingerprints(kind, left, right):
    assert observation_fingerprint(_observation(kind=kind, payload=left)) != observation_fingerprint(
        _observation(kind=kind, payload=right)
    )


def test_numeric_bound_min_and_max_remain_distinct():
    store = ErrorFeedbackStore()
    store.record(
        _observation(
            kind=ObservationKind.NUMERIC_BOUND,
            payload=NumericBoundPayload(bound=1.0, direction=BoundDirection.MIN, exclusive=False),
        )
    )
    store.record(
        _observation(
            kind=ObservationKind.NUMERIC_BOUND,
            payload=NumericBoundPayload(bound=10.0, direction=BoundDirection.MAX, exclusive=False),
        )
    )
    assert {
        observation.payload.direction
        for observation in store.observations(operation_label="POST /v1/foo", location=ParameterLocation.BODY)
    } == {BoundDirection.MIN, BoundDirection.MAX}


@pytest.mark.parametrize(
    "payloads",
    [
        (SizeBoundPayload(min=3, max=None), SizeBoundPayload(min=None, max=30)),
        (SizeBoundPayload(min=None, max=30), SizeBoundPayload(min=3, max=None)),
    ],
    ids=["min-first", "max-first"],
)
def test_size_bound_min_and_max_merge_into_one_canonical(payloads):
    # Parsers emit min and max separately; both edges must collapse into one canonical payload.
    store = ErrorFeedbackStore()
    for payload in payloads:
        store.record(_observation(kind=ObservationKind.SIZE_BOUND, payload=payload))
    observations = store.observations(operation_label="POST /v1/foo", location=ParameterLocation.BODY)
    assert len(observations) == 1
    assert observations[0].payload == SizeBoundPayload(min=3, max=30)


_MIN_AGE = NumericBoundPayload(bound=1, direction=BoundDirection.MIN, exclusive=False)
_MIN_AGE_OBSERVATION = _observation(kind=ObservationKind.NUMERIC_BOUND, payload=_MIN_AGE, path=("age",))


@pytest.mark.parametrize(
    "other",
    [
        replace(_MIN_AGE_OBSERVATION, operation_label="POST /v1/bar"),
        replace(_MIN_AGE_OBSERVATION, location=ParameterLocation.QUERY),
        replace(_MIN_AGE_OBSERVATION, payload=replace(_MIN_AGE, direction=BoundDirection.MAX)),
    ],
    ids=["operation", "location", "direction"],
)
def test_fingerprints_distinguish_operation_location_and_bound_direction(other):
    assert observation_fingerprint(_MIN_AGE_OBSERVATION) != observation_fingerprint(other)


_MIN_LENGTH = _observation(kind=ObservationKind.SIZE_BOUND, payload=SizeBoundPayload(min=3, max=None))
_KINDS = frozenset({ObservationKind.SIZE_BOUND})


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        (_MIN_LENGTH, False),
        (replace(_MIN_LENGTH, payload=SizeBoundPayload(min=None, max=30)), True),
        (replace(_MIN_LENGTH, location=ParameterLocation.QUERY), True),
        (_observation(kind=ObservationKind.REQUIRES_AUTHENTICATION, payload=None), False),
    ],
    ids=["repeated", "other-side-of-the-bound", "other-location", "other-kind"],
)
def test_only_feedback_that_changes_generation_counts_as_unused(observation, expected):
    store = ErrorFeedbackStore()
    store.record(_MIN_LENGTH)
    store.mark_used("POST /v1/foo", _KINDS)
    store.record(observation)

    assert store.should_rebuild("POST /v1/foo", _KINDS) is expected
    assert store.take_unused(_KINDS) == (frozenset({"POST /v1/foo"}) if expected else frozenset())


def test_feedback_past_the_bucket_cap_counts_as_unused():
    # The cap bounds what is remembered, not how much an operation has taught.
    store = ErrorFeedbackStore()
    for index in range(MAX_ENTRIES_PER_BUCKET):
        store.record(replace(_MIN_LENGTH, parameter_path=(f"f{index}",)))
    store.mark_used("POST /v1/foo", _KINDS)
    store.record(_MIN_LENGTH)

    assert store.should_rebuild("POST /v1/foo", _KINDS)


def _blank_field_observation(field: str, *, operation: str = "POST /api/users") -> Observation:
    return Observation(
        operation_label=operation,
        location=ParameterLocation.BODY,
        parameter_path=(field,),
        kind=ObservationKind.MUST_NOT_BE_BLANK,
        raw_message=f"{field} - must not be blank",
    )


def test_store_dedups_identical_observations_into_one_entry():
    store = ErrorFeedbackStore()
    for _ in range(1553):
        store.record(_blank_field_observation("email"))
    assert len(store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)) == 1


def test_store_evicts_lowest_count_entry_when_bucket_full():
    store = ErrorFeedbackStore()
    for i in range(MAX_ENTRIES_PER_BUCKET):
        store.record(_blank_field_observation(f"f{i}"))
        store.record(_blank_field_observation(f"f{i}"))
    for _ in range(50):
        store.record(_blank_field_observation("f0"))
    store.record(_blank_field_observation("new_field"))
    store.record(_blank_field_observation("new_field"))

    paths = {
        o.parameter_path for o in store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)
    }
    assert ("f0",) in paths
    assert ("new_field",) in paths
    assert len(paths) == MAX_ENTRIES_PER_BUCKET


def test_store_observations_surface_on_first_record():
    # Parsers emit only on a framework-specific match, so one occurrence is conclusive and surfaces at once.
    store = ErrorFeedbackStore()
    store.record(_blank_field_observation("email"))
    out = store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)
    assert len(out) == 1
    assert out[0].parameter_path == ("email",)


def test_store_checkpoint_bumps_generation_and_keeps_observations():
    store = ErrorFeedbackStore()
    store.record(_blank_field_observation("email"))
    store.record(_blank_field_observation("email"))
    assert store.generation == 0

    store.checkpoint()
    assert store.generation == 1
    assert len(store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)) == 1

    store.record(_blank_field_observation("name"))
    store.checkpoint()
    assert store.generation == 2


def test_store_checkpoint_keeps_generation_when_nothing_new_was_learned():
    store = ErrorFeedbackStore()
    store.checkpoint()
    store.record(_blank_field_observation("email"))
    store.checkpoint()
    store.checkpoint()
    store.record(_blank_field_observation("email"))
    store.checkpoint()
    assert store.generation == 1


def test_store_checkpoint_bumps_generation_when_a_size_bound_gains_an_edge():
    store = ErrorFeedbackStore()
    store.record(_observation(kind=ObservationKind.SIZE_BOUND, payload=SizeBoundPayload(min=3, max=None)))
    store.checkpoint()
    store.record(_observation(kind=ObservationKind.SIZE_BOUND, payload=SizeBoundPayload(min=None, max=30)))
    store.checkpoint()
    assert store.generation == 2


def test_store_record_does_not_bump_generation():
    store = ErrorFeedbackStore()
    store.record(_blank_field_observation("email"))
    store.record(_blank_field_observation("email"))
    store.record(_blank_field_observation("email"))
    assert store.generation == 0


def test_store_keeps_min_and_max_numeric_bounds_for_same_path():
    store = ErrorFeedbackStore()
    min_payload = NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=True)
    max_payload = NumericBoundPayload(bound=100.0, direction=BoundDirection.MAX, exclusive=False)
    for payload in (min_payload, min_payload, max_payload, max_payload):
        store.record(
            Observation(
                operation_label="POST /api/users",
                location=ParameterLocation.BODY,
                parameter_path=("qty",),
                kind=ObservationKind.NUMERIC_BOUND,
                raw_message="",
                payload=payload,
            )
        )
    out = store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)
    assert sorted((o.payload.direction, o.payload.bound) for o in out) == [
        (BoundDirection.MAX, 100.0),
        (BoundDirection.MIN, 0.0),
    ]


def test_store_concurrent_inserts_are_safe():
    store = ErrorFeedbackStore()

    def worker(field_index: int) -> None:
        ob = _blank_field_observation(f"f{field_index}")
        for _ in range(100):
            store.record(ob)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    out = store.observations(operation_label="POST /api/users", location=ParameterLocation.BODY)
    paths = sorted(o.parameter_path for o in out)
    assert paths == sorted((f"f{i}",) for i in range(8))
