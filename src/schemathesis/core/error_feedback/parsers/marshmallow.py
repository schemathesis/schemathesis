from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    RegexHandler,
    exact_size_handler,
    location_for_parameter,
    match_message,
    named_format,
    number_limit,
    numeric_bound_handler,
    observe_at,
    parse_number,
    size_bound_handler,
    size_range_from_match,
    type_mismatch,
    unknown_property,
)
from schemathesis.core.error_feedback.store import (
    BoundDirection,
    EnumPayload,
    Observation,
    ObservationKind,
    ParameterPath,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import as_index_or_key

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

# webargs / flask-smorest / APIFlask wrapper keys, only when the value is a dict: a field may be named `errors`.
_ENVELOPE_WRAPPERS: frozenset[str] = frozenset({"errors", "detail", "messages"})

_LOCATION_KEYS: dict[str, ParameterLocation] = {
    "json": ParameterLocation.BODY,
    "form": ParameterLocation.BODY,
    "files": ParameterLocation.BODY,
    "query": ParameterLocation.QUERY,
    "querystring": ParameterLocation.QUERY,
    "headers": ParameterLocation.HEADER,
    "cookies": ParameterLocation.COOKIE,
    "view_args": ParameterLocation.PATH,
    "path": ParameterLocation.PATH,
}

_LITERAL_MESSAGES: dict[str, ClassificationResult] = {
    "Missing data for required field.": (ObservationKind.MUST_NOT_BE_BLANK, None),
    "Field may not be null.": (ObservationKind.MUST_NOT_BE_BLANK, None),
    "Not a valid email address.": named_format("email"),
    "Not a valid URL.": named_format("uri"),
    "Not a valid UUID.": named_format("uuid"),
    "Not a valid date.": named_format("date"),
    "Not a valid datetime.": named_format("date-time"),
    "Not a valid time.": named_format("time"),
    "Not a valid integer.": type_mismatch("integer"),
    "Not a valid number.": type_mismatch("number"),
    "Not a valid boolean.": type_mismatch("boolean"),
    "Not a valid string.": type_mismatch("string"),
    "Not a valid list.": type_mismatch("array"),
    "Not a valid tuple.": type_mismatch("array"),
    "Not a valid mapping type.": type_mismatch("object"),
    "Unknown field.": (ObservationKind.UNEXPECTED_PROPERTY, None),
}

_LENGTH_RANGE = re.compile(r"^Length must be between (\d+) and (\d+)\.$")
_RANGE_BETWEEN = re.compile(
    r"^Must be greater than(?P<min_inc>\s+or\s+equal\s+to)?\s+(?P<min>-?\d+(?:\.\d+)?) "
    r"and less than(?P<max_inc>\s+or\s+equal\s+to)?\s+(?P<max>-?\d+(?:\.\d+)?)\.$"
)

_REGEX_HANDLERS: tuple[tuple[re.Pattern[str], RegexHandler], ...] = (
    (re.compile(r"^Shorter than minimum length (\d+)\.$"), size_bound_handler(direction=BoundDirection.MIN)),
    (re.compile(r"^Longer than maximum length (\d+)\.$"), size_bound_handler(direction=BoundDirection.MAX)),
    (re.compile(r"^Length must be (\d+)\.$"), exact_size_handler()),
    (
        re.compile(r"^Must be greater than or equal to (-?\d+(?:\.\d+)?)\.$"),
        numeric_bound_handler(direction=BoundDirection.MIN, exclusive=False),
    ),
    (
        re.compile(r"^Must be less than or equal to (-?\d+(?:\.\d+)?)\.$"),
        numeric_bound_handler(direction=BoundDirection.MAX, exclusive=False),
    ),
    (
        re.compile(r"^Must be greater than (-?\d+(?:\.\d+)?)\.$"),
        numeric_bound_handler(direction=BoundDirection.MIN, exclusive=True),
    ),
    (
        re.compile(r"^Must be less than (-?\d+(?:\.\d+)?)\.$"),
        numeric_bound_handler(direction=BoundDirection.MAX, exclusive=True),
    ),
)

_ONEOF = re.compile(r"^Must be one of: (?P<choices>.+?)\.$")


def _classify(message: str) -> tuple[ClassificationResult, ...]:
    """Classifications for `message`: two for a range, otherwise zero or one."""
    literal = _LITERAL_MESSAGES.get(message)
    if literal is not None:
        return (literal,)
    range_match = _LENGTH_RANGE.match(message)
    if range_match is not None:
        return (size_range_from_match(range_match),)
    range_pair = _RANGE_BETWEEN.match(message)
    if range_pair is not None:
        return (
            number_limit(
                parse_number(range_pair.group("min")),
                BoundDirection.MIN,
                exclusive=range_pair.group("min_inc") is None,
            ),
            number_limit(
                parse_number(range_pair.group("max")),
                BoundDirection.MAX,
                exclusive=range_pair.group("max_inc") is None,
            ),
        )
    classification = match_message(_REGEX_HANDLERS, message)
    if classification is not None:
        return (classification,)
    oneof_match = _ONEOF.match(message)
    if oneof_match is not None:
        values = tuple(part.strip() for part in oneof_match.group("choices").split(","))
        return ((ObservationKind.ENUM, EnumPayload(values=values)),)
    return ()


def _walk(
    value: object,
    *,
    path: ParameterPath,
    location: ParameterLocation,
    at_root: bool,
) -> Iterator[tuple[ParameterPath, ParameterLocation, str]]:
    if isinstance(value, dict):
        for key, child in value.items():
            if at_root and key in _ENVELOPE_WRAPPERS and isinstance(child, dict):
                yield from _walk(child, path=path, location=location, at_root=True)
                continue
            new_location = _LOCATION_KEYS.get(key)
            if new_location is not None and isinstance(child, dict):
                yield from _walk(child, path=path, location=new_location, at_root=False)
                continue
            yield from _walk(child, path=(*path, as_index_or_key(key)), location=location, at_root=False)
    elif isinstance(value, list):
        if value and all(isinstance(item, str) for item in value):
            for message in value:
                yield path, location, message
            return
        for index, item in enumerate(value):
            yield from _walk(item, path=(*path, index), location=location, at_root=False)


def _has_recognized_message(body: object, *, default_location: ParameterLocation) -> bool:
    return any(_classify(message) for _, _, message in _walk(body, path=(), location=default_location, at_root=True))


@PARSERS.register
class MarshmallowParser:
    """Parser for marshmallow validation envelopes: plain, webargs, flask-smorest, APIFlask."""

    priority = 4

    def can_parse(self, *, body: object) -> bool:
        if not isinstance(body, dict) or not body:
            return False
        return _has_recognized_message(body, default_location=ParameterLocation.BODY)

    def parse(self, *, operation: APIOperation, body: object, case: Case) -> tuple[Observation, ...]:
        assert isinstance(body, dict)
        observations: list[Observation] = []
        for path, location, message in _walk(body, path=(), location=ParameterLocation.UNKNOWN, at_root=True):
            if location is ParameterLocation.UNKNOWN:
                location = location_for_parameter(operation, path, case)
            for kind, payload in _classify(message):
                if kind is ObservationKind.UNEXPECTED_PROPERTY:
                    observations.extend(unknown_property(operation, location, path, message))
                else:
                    observations.append(observe_at(operation.label, location, path, (kind, payload), message))
        return tuple(observations)


__all__ = ["MarshmallowParser"]
