from __future__ import annotations

from typing import Any

from schemathesis.core.error_feedback import (
    Observation,
    ObservationKind,
    ObservationPayload,
)
from schemathesis.core.parameters import ParameterLocation


def parse_observations(
    parser,
    body,
    ctx,
    case_factory,
    *,
    method: str = "post",
    path: str = "/api/users",
    case_kwargs: dict[str, Any] | None = None,
):
    operation = ctx.openapi.load_operation(f"{method.upper()} {path}")
    return parser.parse(operation=operation, body=body, case=case_factory(**(case_kwargs or {})))


def observation_signatures(observations: tuple[Observation, ...]) -> list[tuple]:
    return sorted((observation.parameter_path, observation.kind, observation.payload) for observation in observations)


def located_signatures(observations: tuple[Observation, ...]) -> tuple[tuple, ...]:
    return tuple((o.operation_label, o.location, o.parameter_path, o.kind, o.payload) for o in observations)


SPRING_MESSAGES = (
    b'{"error":"Bad Request","status":400,'
    b'"messages":["zipcode - must not be blank","city - must not be blank"],'
    b'"timestamp":"2026-04-30T18:08:24Z"}'
)


def drf_observation(
    *,
    operation: str,
    location: ParameterLocation,
    path: tuple[str | int, ...],
    kind: ObservationKind,
    raw_message: str,
    payload: ObservationPayload = None,
) -> Observation:
    return Observation(
        operation_label=operation,
        location=location,
        parameter_path=path,
        kind=kind,
        raw_message=raw_message,
        payload=payload,
    )


DRF_DETAIL_WRAPPED_BODY = {"detail": {"tags": ["This field may not be blank."]}}
