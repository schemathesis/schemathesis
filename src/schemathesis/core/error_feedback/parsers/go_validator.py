from __future__ import annotations

import re
from typing import TYPE_CHECKING, TypeGuard

from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    DictHandler,
    format_handler,
    location_for_parameter,
    lowercase_first_letter,
    number_or_none,
    required_handler,
    split_field_path,
)
from schemathesis.core.error_feedback.store import (
    BoundDirection,
    EnumPayload,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    ParameterPath,
    SizeBoundPayload,
    TypeMismatchPayload,
)

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

_FORMAT_TAGS: dict[str, str] = {"email": "email", "url": "uri", "uuid": "uuid"}
_NUMERIC_KINDS: frozenset[str] = frozenset(
    {"int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64", "float32", "float64"}
)
_SIZE_KINDS: frozenset[str] = frozenset({"string", "slice", "array", "map"})

# One clause of the default-form `error` string; the namespace may hold indices like `Body.Tags[0]`.
_DEFAULT_CLAUSE = re.compile(
    r"Key: '(?P<namespace>[^']+)' Error:Field validation for '[^']+' failed on the '(?P<tag>[^']+)' tag"
)
# Namespace segment with an optional index: `Tags[0]` -> ('Tags', '0').
_SEGMENT = re.compile(r"^([^[]+)(?:\[(\d+)\])?$")
# `encoding/json` type errors; the path after the struct name uses JSON names, with array indices as segments.
_UNMARSHAL_TYPE = re.compile(
    r"json: cannot unmarshal \w+ into (?:Go struct field )?\w+\.(?P<field>\S+) of type (?P<type>\S+)"
)
# Echo's rewording of the same error.
_ECHO_UNMARSHAL_TYPE = re.compile(r"Unmarshal type error: expected=(?P<type>[^,]+), got=\w+, field=(?P<field>[^,]+)")
_UNKNOWN_FIELD = re.compile(r"json: unknown field \"(?P<name>[^\"]+)\"")
_GO_INTEGER_KINDS = _NUMERIC_KINDS - {"float32", "float64"}


def _split_namespace(namespace: str) -> ParameterPath:
    """`Body.Email` -> ('email',); `Body.Tags[0]` -> ('tags', 0); `Body.NestedUser.Email` -> ('nestedUser', 'email')."""
    if not namespace or "." not in namespace:
        return ()
    segments: list[str | int] = []
    for part in namespace.split(".")[1:]:
        match = _SEGMENT.match(part)
        if match is None:
            return ()
        segments.append(lowercase_first_letter(match.group(1)))
        if match.group(2) is not None:
            segments.append(int(match.group(2)))
    return tuple(segments)


def _datetime_handler(issue: dict) -> tuple[ClassificationResult, ...]:
    # `param` is a Go time layout (`2006-01-02`, `time.RFC3339`); only layouts with a time part contain `:`.
    param = issue.get("param")
    if not isinstance(param, str) or not param:
        return ()
    name = "date-time" if ":" in param else "date"
    return ((ObservationKind.FORMAT, FormatPayload(name=name)),)


def _oneof_handler(issue: dict) -> tuple[ClassificationResult, ...]:
    param = issue.get("param")
    if not isinstance(param, str) or not param:
        return ()
    values = tuple(param.split())
    if not values:
        return ()
    return ((ObservationKind.ENUM, EnumPayload(values=values)),)


def _len_handler(issue: dict) -> tuple[ClassificationResult, ...]:
    param = issue.get("param")
    if not isinstance(param, str):
        return ()
    try:
        value = int(param)
    except ValueError:
        return ()
    return ((ObservationKind.SIZE_BOUND, SizeBoundPayload(min=value, max=value)),)


def _bound_handler(direction: BoundDirection, exclusive: bool) -> DictHandler:
    """`gte`/`lte`/`gt`/`lt`, numeric in validator/v10."""

    def handler(issue: dict) -> tuple[ClassificationResult, ...]:
        bound = number_or_none(issue.get("param"))
        if bound is None:
            return ()
        return (
            (
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=bound, direction=direction, exclusive=exclusive),
            ),
        )

    return handler


def _polymorphic_bound_handler(direction: BoundDirection) -> DictHandler:
    """`min`/`max`: a size bound for strings and collections, a numeric bound for numbers."""

    def handler(issue: dict) -> tuple[ClassificationResult, ...]:
        param = issue.get("param")
        if not isinstance(param, str) or not param:
            return ()
        kind = issue.get("kind")
        if kind in _SIZE_KINDS:
            try:
                limit = int(param)
            except ValueError:
                return ()
            payload = (
                SizeBoundPayload(min=limit, max=None)
                if direction is BoundDirection.MIN
                else SizeBoundPayload(min=None, max=limit)
            )
            return ((ObservationKind.SIZE_BOUND, payload),)
        if kind in _NUMERIC_KINDS:
            bound = number_or_none(param)
            if bound is None:
                return ()
            return (
                (
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=bound, direction=direction, exclusive=False),
                ),
            )
        return ()

    return handler


_TAG_HANDLERS: dict[str, DictHandler] = {
    "required": required_handler,
    "email": format_handler("email"),
    "url": format_handler("uri"),
    "uuid": format_handler("uuid"),
    "datetime": _datetime_handler,
    "oneof": _oneof_handler,
    "len": _len_handler,
    "min": _polymorphic_bound_handler(BoundDirection.MIN),
    "max": _polymorphic_bound_handler(BoundDirection.MAX),
    "gte": _bound_handler(BoundDirection.MIN, exclusive=False),
    "lte": _bound_handler(BoundDirection.MAX, exclusive=False),
    "gt": _bound_handler(BoundDirection.MIN, exclusive=True),
    "lt": _bound_handler(BoundDirection.MAX, exclusive=True),
}


def _is_structured_issue(issue: object) -> TypeGuard[dict]:
    return isinstance(issue, dict) and isinstance(issue.get("tag"), str) and isinstance(issue.get("namespace"), str)


def _extract_structured(body: object) -> list[dict] | None:
    if not isinstance(body, dict):
        return None
    candidate = body.get("errors")
    if not isinstance(candidate, list) or not candidate or not all(_is_structured_issue(e) for e in candidate):
        return None
    return candidate


def _envelope_message(body: object) -> str | None:
    """Gin's `{"error": ...}` or Echo's `{"message": ...}` text."""
    if not isinstance(body, dict):
        return None
    for key in ("error", "message"):
        message = body.get(key)
        if isinstance(message, str):
            return message
    return None


def _is_default_envelope(message: str) -> bool:
    return (
        "Field validation for" in message
        or _UNMARSHAL_TYPE.search(message) is not None
        or _ECHO_UNMARSHAL_TYPE.search(message) is not None
        or _UNKNOWN_FIELD.search(message) is not None
    )


def _json_type_name(go_type: str) -> str | None:
    """JSON type a Go type decodes from; named types such as `main.Address` say nothing about it."""
    if go_type in _GO_INTEGER_KINDS:
        return "integer"
    if go_type in ("float32", "float64"):
        return "number"
    if go_type == "string":
        return "string"
    if go_type == "bool":
        return "boolean"
    if go_type.startswith("["):
        return "array"
    if go_type.startswith("map["):
        return "object"
    return None


def _classify_default_clause(tag: str) -> tuple[ClassificationResult, ...]:
    handler = _TAG_HANDLERS.get(tag)
    if handler is None:
        return ()
    # Default form has no `kind` or `param`, so handlers that need them return empty.
    return handler({})


def _structured_observations(issues: list[dict], operation: APIOperation, case: Case) -> tuple[Observation, ...]:
    observations: list[Observation] = []
    for issue in issues:
        path = _split_namespace(issue["namespace"])
        if not path:
            continue
        handler = _TAG_HANDLERS.get(issue["tag"])
        if handler is None:
            continue
        for kind, payload in handler(issue):
            observations.append(
                Observation(
                    operation_label=operation.label,
                    location=location_for_parameter(operation, path, case),
                    parameter_path=path,
                    kind=kind,
                    raw_message="",
                    payload=payload,
                )
            )
    return tuple(observations)


def _default_observations(message: str, operation: APIOperation, case: Case) -> tuple[Observation, ...]:
    observations: list[Observation] = []
    for match in _DEFAULT_CLAUSE.finditer(message):
        path = _split_namespace(match.group("namespace"))
        if not path:
            continue
        for kind, payload in _classify_default_clause(match.group("tag")):
            observations.append(
                Observation(
                    operation_label=operation.label,
                    location=location_for_parameter(operation, path, case),
                    parameter_path=path,
                    kind=kind,
                    raw_message=message,
                    payload=payload,
                )
            )
    for match in (*_UNMARSHAL_TYPE.finditer(message), *_ECHO_UNMARSHAL_TYPE.finditer(message)):
        type_name = _json_type_name(match.group("type"))
        if type_name is None:
            continue
        path = split_field_path(match.group("field"))
        observations.append(
            Observation(
                operation_label=operation.label,
                location=location_for_parameter(operation, path, case),
                parameter_path=path,
                kind=ObservationKind.TYPE_MISMATCH,
                raw_message=message,
                payload=TypeMismatchPayload(type_name=type_name),
            )
        )
    for match in _UNKNOWN_FIELD.finditer(message):
        path = (match.group("name"),)
        location = location_for_parameter(operation, path, case)
        observations.append(
            Observation(
                operation_label=operation.label,
                location=location,
                parameter_path=path,
                kind=ObservationKind.UNEXPECTED_PROPERTY,
                raw_message=message,
            )
        )
        # The decoder rejects unknown keys at every level, so invented extras would be refused too.
        observations.append(
            Observation(
                operation_label=operation.label,
                location=location,
                parameter_path=(),
                kind=ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES,
                raw_message=message,
            )
        )
    return tuple(observations)


@PARSERS.register
class GoValidatorParser:
    """Parser for `go-playground/validator` and `encoding/json` errors in Gin/Echo/Fiber envelopes."""

    priority = 11

    def can_parse(self, *, body: object) -> bool:
        if _extract_structured(body) is not None:
            return True
        message = _envelope_message(body)
        return message is not None and _is_default_envelope(message)

    def parse(self, *, operation: APIOperation, body: object, case: Case) -> tuple[Observation, ...]:
        issues = _extract_structured(body)
        if issues is not None:
            return _structured_observations(issues, operation, case)
        message = _envelope_message(body)
        if message is not None and _is_default_envelope(message):
            return _default_observations(message, operation, case)
        return ()


__all__ = ["GoValidatorParser"]
