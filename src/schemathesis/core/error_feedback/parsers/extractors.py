from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.store import (
    BoundDirection,
    EnumPayload,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    ObservationPayload,
    ParameterPath,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.jsonschema.numeric import is_numeric_bound
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import as_index_or_key

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

ClassificationResult = tuple[ObservationKind, ObservationPayload | None]
RegexHandler = Callable[[re.Match[str]], ClassificationResult]
DictHandler = Callable[[dict], tuple[ClassificationResult, ...]]

# Operations using these methods bind from query, not body; undeclared fields attribute under QUERY for them.
QUERY_METHODS = frozenset({"GET", "DELETE", "HEAD"})


def location_for_method(method: str) -> ParameterLocation:
    return ParameterLocation.QUERY if method.upper() in QUERY_METHODS else ParameterLocation.BODY


def location_for_parameter(operation: APIOperation, parameter_path: ParameterPath, case: Case) -> ParameterLocation:
    if parameter_path and isinstance(parameter_path[0], str):
        location = location_for_name(operation, parameter_path[0], case)
        if location is not None:
            return location
    return location_for_method(operation.method)


def location_for_name(operation: APIOperation, name: str, case: Case) -> ParameterLocation | None:
    """Where the request sends `name`, or `None` when the sent body lacks it and no parameter declares it."""
    # A field the sent body contains belongs to the body; otherwise one named like a declared parameter belongs there.
    if (
        location_for_method(operation.method) is ParameterLocation.BODY
        and isinstance(case.body, dict)
        and name in case.body
    ):
        return ParameterLocation.BODY
    for location in (ParameterLocation.PATH, ParameterLocation.QUERY, ParameterLocation.HEADER):
        if name in operation.get_parameter_set(location):
            return location
    return None


def observe_at(
    operation_label: str,
    location: ParameterLocation,
    path: ParameterPath,
    classification: ClassificationResult,
    raw_message: str,
) -> Observation:
    """Observation about the field at `path` of a known location."""
    kind, payload = classification
    return Observation(
        operation_label=operation_label,
        location=location,
        parameter_path=path,
        kind=kind,
        raw_message=raw_message,
        payload=payload,
    )


def observe(
    operation: APIOperation, path: ParameterPath, classification: ClassificationResult, raw_message: str, case: Case
) -> Observation:
    """Observation about the field at `path`, located where the request sends it."""
    return observe_at(operation.label, location_for_parameter(operation, path, case), path, classification, raw_message)


_FIELD_PATH_SEGMENT = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def unknown_property(
    operation: APIOperation, location: ParameterLocation, path: ParameterPath, raw_message: str
) -> Iterator[Observation]:
    """Observations about the key at `path`, which the server does not know."""
    # Dropping a declared property by name is only safe at the top level.
    if len(path) == 1:
        yield observe_at(operation.label, location, path, (ObservationKind.UNEXPECTED_PROPERTY, None), raw_message)
    # The object rejects unknown keys, so invented extras would be refused too.
    yield observe_at(
        operation.label, location, path[:-1], (ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None), raw_message
    )


def split_field_path(raw: str) -> ParameterPath:
    """`address.street` -> ('address', 'street'); `items[0].name` and `items.0.name` -> ('items', 0, 'name')."""
    segments: list[str | int] = []
    for name, index in _FIELD_PATH_SEGMENT.findall(raw):
        segment = name or index
        segments.append(as_index_or_key(segment))
    return tuple(segments)


def lowercase_first_letter(name: str) -> str:
    """Map a PascalCase identifier (C# property, Go struct field) to its camelCase JSON property name."""
    if not name or not name[0].isupper():
        return name
    return name[0].lower() + name[1:]


def iter_texts(
    body: dict[str, object], keys: Sequence[str], *, array_keys: Sequence[str], item_keys: Sequence[str]
) -> Iterator[str]:
    """Strings under `keys` of `body`, then those under `item_keys` of the objects its `array_keys` list."""
    yield from (value for key in keys if isinstance(value := body.get(key), str))
    for array_key in array_keys:
        items = body.get(array_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    yield from (value for key in item_keys if isinstance(value := item.get(key), str))


def match_message(
    handlers: Iterable[tuple[re.Pattern[str], Callable[[re.Match[str]], ClassificationResult | None]]], message: str
) -> ClassificationResult | None:
    """The result for the first pattern that matches `message`."""
    for pattern, handler in handlers:
        match = pattern.match(message)
        if match is not None:
            return handler(match)
    return None


def size_limit(limit: int, direction: BoundDirection) -> ClassificationResult:
    """One side of a size bound."""
    if direction is BoundDirection.MIN:
        return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=limit, max=None)
    return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=limit)


def size_range(low: int, high: int) -> ClassificationResult:
    """Both sides of a size bound."""
    return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=low, max=high)


def size_range_from_match(match: re.Match[str]) -> ClassificationResult:
    """Size bounds captured in match groups 1 and 2."""
    return size_range(int(match.group(1)), int(match.group(2)))


def number_limit(bound: float, direction: BoundDirection, *, exclusive: bool) -> ClassificationResult:
    """One side of a numeric bound."""
    return ObservationKind.NUMERIC_BOUND, NumericBoundPayload(bound=bound, direction=direction, exclusive=exclusive)


def size_bound_handler(*, direction: BoundDirection) -> RegexHandler:
    """Handler for one side of a size bound captured in match group 1."""

    def handler(match: re.Match[str]) -> ClassificationResult:
        return size_limit(int(match.group(1)), direction)

    return handler


def exact_size_handler() -> RegexHandler:
    """Handler for "exactly N" size phrasings (Rails `wrong_length`), N in match group 1."""

    def handler(match: re.Match[str]) -> ClassificationResult:
        value = int(match.group(1))
        return size_range(value, value)

    return handler


def numeric_bound_handler(*, direction: BoundDirection, exclusive: bool) -> RegexHandler:
    """Handler for a numeric bound captured in match group 1."""

    def handler(match: re.Match[str]) -> ClassificationResult:
        return number_limit(parse_number(match.group(1)), direction, exclusive=exclusive)

    return handler


def inclusive_range(low: float, high: float) -> tuple[ClassificationResult, ...]:
    """Both sides of a numeric range that includes its bounds."""
    return (
        number_limit(low, BoundDirection.MIN, exclusive=False),
        number_limit(high, BoundDirection.MAX, exclusive=False),
    )


def regex_pattern(regex: str) -> ClassificationResult:
    return ObservationKind.PATTERN, PatternPayload(regex=regex)


def pattern_from_match(match: re.Match[str]) -> ClassificationResult:
    """Pattern captured in match group 1."""
    return regex_pattern(match.group(1))


def allowed_values(values: tuple[str, ...]) -> ClassificationResult:
    return ObservationKind.ENUM, EnumPayload(values=values)


def named_format(name: str) -> ClassificationResult:
    return ObservationKind.FORMAT, FormatPayload(name=name)


def type_mismatch(type_name: str) -> ClassificationResult:
    return ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=type_name)


def required_handler(_data: dict) -> tuple[ClassificationResult, ...]:
    return ((ObservationKind.MUST_NOT_BE_BLANK, None),)


def format_handler(format_name: str) -> DictHandler:
    def handler(_data: dict) -> tuple[ClassificationResult, ...]:
        return (named_format(format_name),)

    return handler


def size_from(key: str, direction: BoundDirection) -> DictHandler:
    """Handler for one side of a size bound under `key`."""

    def handler(data: dict) -> tuple[ClassificationResult, ...]:
        limit = data.get(key)
        if not isinstance(limit, int) or isinstance(limit, bool):
            return ()
        return (size_limit(limit, direction),)

    return handler


def bound_from(key: str, direction: BoundDirection, *, exclusive: bool) -> DictHandler:
    """Handler for a numeric bound under `key`."""

    def handler(data: dict) -> tuple[ClassificationResult, ...]:
        bound = data.get(key)
        # A custom deserializer may read numbers as `Decimal`; JSON Schema bounds take a float.
        if isinstance(bound, Decimal):
            bound = float(bound)
        if not is_numeric_bound(bound):
            return ()
        return (number_limit(bound, direction, exclusive=exclusive),)

    return handler


def pattern_handler(data: dict) -> tuple[ClassificationResult, ...]:
    pattern = data.get("pattern")
    if not isinstance(pattern, str):
        return ()
    return (regex_pattern(pattern),)


def enum_from_values(values: object) -> tuple[ClassificationResult, ...]:
    """Enum signal from the allowed values an error lists; none unless all of them are strings."""
    if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
        return ()
    return (allowed_values(tuple(values)),)


def messages_by_field(errors: object) -> dict[str, list[str]] | None:
    """The `{<field>: ["...", ...]}` object of an error envelope, or `None` for any other shape."""
    if not isinstance(errors, dict) or not errors:
        return None
    for value in errors.values():
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return None
    return errors


def int_or_none(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def parse_number(text: str) -> int | float:
    """Parse a numeric string, keeping integers exact: a float loses precision above 2**53."""
    try:
        return int(text)
    except ValueError:
        return float(text)


def number_or_none(value: object) -> int | float | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_number(value)
    except ValueError:
        return None
