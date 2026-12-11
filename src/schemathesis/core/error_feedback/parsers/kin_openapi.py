from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    numeric_bound,
    size_bound,
)
from schemathesis.core.error_feedback.store import (
    BoundDirection,
    EnumPayload,
    FormatPayload,
    Observation,
    ObservationKind,
    ObservationPayload,
    ParameterPath,
    PatternPayload,
    TypeMismatchPayload,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import as_index_or_key, iter_decoded_pointer_segments

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

ReasonHandler = Callable[[re.Match[str]], ClassificationResult | None]

_BODY_ERROR = re.compile(r"^request body has an error: (?:doesn't match schema[^:]*: )?(?P<errors>.+)$", re.DOTALL)
_PARAMETER_ERROR = re.compile(
    r"^parameter \"(?P<name>[^\"]+)\" in (?P<location>query|path|header|cookie) has an error: (?P<errors>.+)$",
    re.DOTALL,
)
_BODY_ENTRY = re.compile(r"^(?:Error at \"(?P<pointer>[^\"]*)\": )?(?P<reason>.+)$", re.DOTALL)
# With the `MultiError` option, errors are joined by " | " and each is followed by schema and value dumps.
_ERROR_SEPARATOR = "\n | "
_DETAILS_MARKER = "\nSchema:"
_MISSING_PROPERTY = re.compile(r"^property \"(?P<name>[^\"]+)\" is missing$")
_UNSUPPORTED_PROPERTY = re.compile(r"^property \"(?P<name>[^\"]+)\" is unsupported$")
_NUMBER = r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)"


def _type_mismatch(match: re.Match[str]) -> ClassificationResult:
    return ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=match.group("type"))


def _enum(match: re.Match[str]) -> ClassificationResult | None:
    try:
        values = json.loads(match.group("values"))
    except ValueError:
        return None
    if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
        return None
    return ObservationKind.ENUM, EnumPayload(values=tuple(values))


def _pattern(match: re.Match[str]) -> ClassificationResult:
    return ObservationKind.PATTERN, PatternPayload(regex=match.group("regex"))


def _format(match: re.Match[str]) -> ClassificationResult:
    return ObservationKind.FORMAT, FormatPayload(name=match.group("format"))


_REASONS: tuple[tuple[re.Pattern[str], ReasonHandler], ...] = (
    (re.compile(r"^value must be an? (?P<type>integer|number|string|boolean|object|array)$"), _type_mismatch),
    (re.compile(r"^value .*: an invalid (?P<type>integer|number|boolean)"), _type_mismatch),
    (re.compile(rf"^number must be at most {_NUMBER}$"), numeric_bound(direction=BoundDirection.MAX, exclusive=False)),
    (re.compile(rf"^number must be at least {_NUMBER}$"), numeric_bound(direction=BoundDirection.MIN, exclusive=False)),
    (re.compile(rf"^number must be less than {_NUMBER}$"), numeric_bound(direction=BoundDirection.MAX, exclusive=True)),
    (re.compile(rf"^number must be more than {_NUMBER}$"), numeric_bound(direction=BoundDirection.MIN, exclusive=True)),
    (re.compile(r"^maximum (?:string length|number of items) is (\d+)$"), size_bound(direction=BoundDirection.MAX)),
    (re.compile(r"^minimum (?:string length|number of items) is (\d+)$"), size_bound(direction=BoundDirection.MIN)),
    (re.compile(r"^value is not one of the allowed values (?P<values>\[\".*\])$"), _enum),
    (re.compile(r"^string doesn't match the regular expression \"(?P<regex>.*)\"$", re.DOTALL), _pattern),
    (re.compile(r"^string doesn't match the format \"(?P<format>[^\"]+)\""), _format),
)


def _error_text(body: object) -> str | None:
    """The validator's error text: the whole `text/plain` body, or Echo's `{"message": ...}`."""
    if isinstance(body, dict):
        body = body.get("message")
    if not isinstance(body, str):
        return None
    text = body.strip()
    if _BODY_ERROR.match(text) or _PARAMETER_ERROR.match(text):
        return text
    return None


def _classify(reason: str) -> ClassificationResult | None:
    for pattern, handler in _REASONS:
        match = pattern.match(reason)
        if match is not None:
            return handler(match)
    return None


def _observation(
    operation: APIOperation,
    location: ParameterLocation,
    path: ParameterPath,
    kind: ObservationKind,
    message: str,
    payload: ObservationPayload = None,
) -> Observation:
    return Observation(
        operation_label=operation.label,
        location=location,
        parameter_path=path,
        kind=kind,
        raw_message=message,
        payload=payload,
    )


@PARSERS.register
class KinOpenApiParser:
    """Parser for kin-openapi request validation errors, as sent by oapi-codegen middlewares."""

    priority = 11

    def can_parse(self, *, body: object) -> bool:
        return _error_text(body) is not None

    def parse(self, *, operation: APIOperation, body: object, case: Case) -> tuple[Observation, ...]:
        text = _error_text(body)
        if text is None:
            return ()
        observations: list[Observation] = []
        parameter = _PARAMETER_ERROR.match(text)
        if parameter is not None:
            location = ParameterLocation(parameter.group("location"))
            path: ParameterPath = (parameter.group("name"),)
            for reason in _split_errors(parameter.group("errors")):
                observations.extend(_reason_observations(operation, location, path, reason, text))
            return tuple(observations)
        match = _BODY_ERROR.match(text)
        assert match is not None
        for entry in _split_errors(match.group("errors")):
            body_entry = _BODY_ENTRY.match(entry)
            assert body_entry is not None
            pointer = body_entry.group("pointer") or ""
            path = tuple(as_index_or_key(segment) for segment in iter_decoded_pointer_segments(pointer))
            observations.extend(
                _reason_observations(operation, ParameterLocation.BODY, path, body_entry.group("reason"), text)
            )
        return tuple(observations)


def _split_errors(errors: str) -> list[str]:
    return [error.split(_DETAILS_MARKER, 1)[0].strip() for error in errors.split(_ERROR_SEPARATOR)]


def _reason_observations(
    operation: APIOperation, location: ParameterLocation, path: ParameterPath, reason: str, text: str
) -> tuple[Observation, ...]:
    if _MISSING_PROPERTY.match(reason) is not None:
        return (_observation(operation, location, path, ObservationKind.MUST_NOT_BE_BLANK, text),)
    unsupported = _UNSUPPORTED_PROPERTY.match(reason)
    if unsupported is not None:
        # The object rejects unknown keys, so invented extras would be refused too.
        forbids = _observation(operation, location, path, ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, text)
        # Dropping a declared property by name is only safe at the top level.
        if path:
            return (forbids,)
        name = (unsupported.group("name"),)
        return (_observation(operation, location, name, ObservationKind.UNEXPECTED_PROPERTY, text), forbids)
    if not path:
        return ()
    result = _classify(reason)
    if result is None:
        return ()
    kind, payload = result
    return (_observation(operation, location, path, kind, text, payload),)


__all__ = ["KinOpenApiParser"]
