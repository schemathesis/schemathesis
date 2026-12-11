"""Parser for the plain-text 4xx bodies of Rust web frameworks."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.field_inference import infer_path_from_request
from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    RegexHandler,
    numeric_bound,
    parse_number,
    size_bound,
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
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.parameters import ParameterLocation

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

# axum `Json<T>`, actix-web `web::Json`, and Qdrant's JSON wrapper around actix-web errors.
_DESERIALIZATION_PREFIXES = (
    "Failed to deserialize the JSON body into the target type: ",
    "Json deserialize error: ",
    "Format error in JSON body: ",
)
_POSITION_SUFFIX = re.compile(r" at line \d+ column \d+$")
# axum prepends the path to the failing value; serde messages start with a lowercase phrase that has spaces.
_PATH_PREFIX = re.compile(r"^(?P<path>[^\s:`]+): (?P<message>.+)$", re.DOTALL)

_MISSING_FIELD = re.compile(r"^missing field `(?P<name>[^`]+)`$")
_UNKNOWN_FIELD = re.compile(r"^unknown field `(?P<name>[^`]+)`, ")
_UNKNOWN_VARIANT = re.compile(r"^unknown variant `(?P<value>[^`]*)`, expected (?P<expected>.+)$")
_INVALID_TYPE = re.compile(
    r'^invalid type: (?:string "(?P<string>[^"\\]*)"|(?:integer|floating point) `(?P<number>[^`]+)`|[\w ]+), '
    r"expected (?P<expected>.+)$"
)
_BACKTICKED = re.compile(r"`([^`]+)`")

_INTEGER_TYPES = frozenset({"u8", "u16", "u32", "u64", "u128", "usize", "i8", "i16", "i32", "i64", "i128", "isize"})
_EXPECTED_TYPES = {
    "f32": "number",
    "f64": "number",
    "a string": "string",
    "a boolean": "boolean",
    "a sequence": "array",
    "a map": "object",
}

# Validation failures, one `<path>: <errors>` line per field: validator's default text and garde's messages.
_FIELD_LINE = re.compile(r"^(?P<path>[^\s:`]+): (?P<message>.+)$", re.MULTILINE)
_VALIDATOR_ERROR = re.compile(
    r"Validation error: (?P<code>\w+) \[\{(?P<params>.*?)\}\](?=, Validation error: |$)", re.MULTILINE
)
_VALIDATOR_NUMBER_PARAM = re.compile(r'"(?P<name>\w+)": Number\((?P<value>[^)]+)\)')
_VALIDATOR_FORMATS = {"email": "email", "url": "uri"}
_GARDE_MESSAGES: tuple[tuple[re.Pattern[str], RegexHandler], ...] = (
    (re.compile(r"length is lower than (\d+)"), size_bound(direction=BoundDirection.MIN)),
    (re.compile(r"length is greater than (\d+)"), size_bound(direction=BoundDirection.MAX)),
    (re.compile(r"lower than (-?\d+(?:\.\d+)?)"), numeric_bound(direction=BoundDirection.MIN, exclusive=False)),
    (re.compile(r"greater than (-?\d+(?:\.\d+)?)"), numeric_bound(direction=BoundDirection.MAX, exclusive=False)),
    (
        re.compile(r"does not match pattern /(.+)/"),
        lambda match: (ObservationKind.PATTERN, PatternPayload(regex=match.group(1))),
    ),
    (re.compile(r"not a valid email: .+"), lambda _: (ObservationKind.FORMAT, FormatPayload(name="email"))),
    (re.compile(r"not a valid url: .+"), lambda _: (ObservationKind.FORMAT, FormatPayload(name="uri"))),
    (re.compile(r"not set"), lambda _: (ObservationKind.MUST_NOT_BE_BLANK, None)),
)


def _validator_results(code: str, params: str) -> list[ClassificationResult]:
    if code in _VALIDATOR_FORMATS:
        return [(ObservationKind.FORMAT, FormatPayload(name=_VALIDATOR_FORMATS[code]))]
    if code == "required":
        return [(ObservationKind.MUST_NOT_BE_BLANK, None)]
    values = {match.group("name"): match.group("value") for match in _VALIDATOR_NUMBER_PARAM.finditer(params)}
    if code == "length":
        sizes = {name: int(value) for name, value in values.items() if value.isdigit()}
        equal = sizes.get("equal")
        return [
            (ObservationKind.SIZE_BOUND, SizeBoundPayload(min=sizes.get("min", equal), max=sizes.get("max", equal)))
        ]
    if code == "range":
        return [
            (
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=parse_number(values[name]), direction=direction, exclusive=exclusive),
            )
            for name, direction, exclusive in (
                ("min", BoundDirection.MIN, False),
                ("exclusive_min", BoundDirection.MIN, True),
                ("max", BoundDirection.MAX, False),
                ("exclusive_max", BoundDirection.MAX, True),
            )
            if name in values
        ]
    # `regex` omits the regex, and custom codes name no constraint.
    return []


def _garde_result(message: str) -> ClassificationResult | None:
    for pattern, handler in _GARDE_MESSAGES:
        match = pattern.fullmatch(message)
        if match is not None:
            return handler(match)
    return None


def _validation_line_results(message: str) -> list[ClassificationResult] | None:
    """Results for one field's message, or `None` when neither validator nor garde wrote it."""
    if message.startswith("Validation error: "):
        return [
            result
            for error in _VALIDATOR_ERROR.finditer(message)
            for result in _validator_results(error.group("code"), error.group("params"))
        ]
    garde = _garde_result(message)
    return None if garde is None else [garde]


def _validation_observations(operation: APIOperation, body: str) -> Iterable[Observation]:
    for line in _FIELD_LINE.finditer(body):
        path = split_field_path(line.group("path"))
        for result in _validation_line_results(line.group("message")) or ():
            yield _observation(operation, path, result, line.group(0))


def _deserialization_message(body: object) -> str | None:
    if isinstance(body, dict):
        status = body.get("status")
        if not isinstance(status, dict):
            return None
        body = status.get("error")
    if not isinstance(body, str):
        return None
    for prefix in _DESERIALIZATION_PREFIXES:
        if body.startswith(prefix):
            return _POSITION_SUFFIX.sub("", body[len(prefix) :].strip())
    return None


def _json_type(expected: str) -> str | None:
    if expected in _INTEGER_TYPES:
        return "integer"
    if expected.startswith("struct "):
        return "object"
    return _EXPECTED_TYPES.get(expected)


def _observation(
    operation: APIOperation,
    path: ParameterPath,
    result: ClassificationResult,
    message: str,
    location: ParameterLocation = ParameterLocation.BODY,
) -> Observation:
    kind, payload = result
    return Observation(
        operation_label=operation.label,
        location=location,
        parameter_path=path,
        kind=kind,
        raw_message=message,
        payload=payload,
    )


def _deserialization_observations(operation: APIOperation, message: str, case: Case) -> Iterable[Observation]:
    path: ParameterPath = ()
    serde_message = message
    prefixed = _PATH_PREFIX.match(message)
    if prefixed is not None:
        path = split_field_path(prefixed.group("path"))
        serde_message = prefixed.group("message")

    missing = _MISSING_FIELD.match(serde_message)
    if missing is not None:
        yield _observation(
            operation, (*path, missing.group("name")), (ObservationKind.MUST_NOT_BE_BLANK, None), message
        )
        return
    unknown = _UNKNOWN_FIELD.match(serde_message)
    if unknown is not None:
        # axum's path already ends with the unknown field.
        field_path = path or (unknown.group("name"),)
        # Dropping a declared property by name is only safe at the top level.
        if len(field_path) == 1:
            yield _observation(operation, field_path, (ObservationKind.UNEXPECTED_PROPERTY, None), message)
        yield _observation(operation, field_path[:-1], (ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None), message)
        return

    result: ClassificationResult
    rejected_value: str | None
    variant = _UNKNOWN_VARIANT.match(serde_message)
    invalid_type = _INVALID_TYPE.match(serde_message)
    if variant is not None:
        result = (ObservationKind.ENUM, EnumPayload(values=tuple(_BACKTICKED.findall(variant.group("expected")))))
        rejected_value = variant.group("value")
    elif invalid_type is not None:
        type_name = _json_type(invalid_type.group("expected"))
        if type_name is None:
            return
        result = (ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=type_name))
        rejected_value = invalid_type.group("string") or invalid_type.group("number")
    else:
        return

    location = ParameterLocation.BODY
    if not path:
        # actix-web names no field: find the one the request sent the rejected value in.
        if rejected_value is None:
            return
        slot = infer_path_from_request(case=case, rejected_value=rejected_value)
        if slot is None:
            return
        location, path = slot
    yield _observation(operation, path, result, message, location)


@PARSERS.register
class RustParser:
    """Parser for serde deserialization errors (axum, actix-web, Qdrant) and validator / garde validation lines."""

    priority = 5

    def can_parse(self, *, body: object) -> bool:
        if _deserialization_message(body) is not None:
            return True
        return isinstance(body, str) and any(
            _validation_line_results(line.group("message")) is not None for line in _FIELD_LINE.finditer(body)
        )

    def parse(self, *, operation: APIOperation, body: object, case: Case) -> tuple[Observation, ...]:
        message = _deserialization_message(body)
        if message is not None:
            return tuple(_deserialization_observations(operation, message, case))
        if isinstance(body, str):
            return tuple(_validation_observations(operation, body))
        return ()


__all__ = ["RustParser"]
