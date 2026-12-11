from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.parsers import PARSERS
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
from schemathesis.core.parameters import ParameterLocation

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

# FastAPI, Litestar and Starlette prefix `loc` with a location; without a known prefix, `loc` is a body path.
_LOC_PREFIX_TO_LOCATION: dict[str, ParameterLocation] = {
    "body": ParameterLocation.BODY,
    "query": ParameterLocation.QUERY,
    "path": ParameterLocation.PATH,
    "header": ParameterLocation.HEADER,
    "cookie": ParameterLocation.COOKIE,
    "form": ParameterLocation.BODY,
    # Some frameworks name the segment after the handler argument.
    "parsed_body": ParameterLocation.BODY,
    "parsed_query": ParameterLocation.QUERY,
    "parsed_path": ParameterLocation.PATH,
    "parsed_headers": ParameterLocation.HEADER,
    "parsed_cookies": ParameterLocation.COOKIE,
}

# `ctx.expected` reads like "'USER' or 'ADMIN'"; values containing `'` get double quotes (`"O'Brien" or 'Smith'`).
_EXPECTED_TOKEN = re.compile(r"'([^']+)'|\"([^\"]+)\"")

# Some frameworks report every error under one generic `type` and drop `ctx`, leaving only Pydantic's message.
_TYPE_MESSAGE = re.compile(r"Input should be a valid (\w+)")
_MESSAGE_TYPE_TO_JSON_TYPE: dict[str, str] = {
    "integer": "integer",
    "number": "number",
    "string": "string",
    "boolean": "boolean",
    "list": "array",
    "array": "array",
    "dictionary": "object",
}

# Pydantic v2 `EmailStr` reports a generic `value_error`; only the message names the format.
_EMAIL_MESSAGE = "value is not a valid email address"


HandlerResult = tuple[ObservationKind, ObservationPayload] | tuple[None, None]
Handler = Callable[[dict], HandlerResult]


def _split_loc(loc: list, case: Case) -> tuple[ParameterLocation, ParameterPath]:
    if loc and isinstance(loc[0], str) and loc[0] in _LOC_PREFIX_TO_LOCATION:
        location, path = _LOC_PREFIX_TO_LOCATION[loc[0]], tuple(loc[1:])
    else:
        location, path = ParameterLocation.BODY, tuple(loc)
    # Some frameworks put the handler argument name after `body`; an error can't be nested in a key the body lacks.
    if (
        location is ParameterLocation.BODY
        and len(path) > 1
        and isinstance(case.body, dict)
        and path[0] not in case.body
    ):
        path = path[1:]
    return location, path


def _parse_expected(text: object) -> tuple[str, ...] | None:
    if not isinstance(text, str):
        return None
    values = tuple(match.group(1) or match.group(2) for match in _EXPECTED_TOKEN.finditer(text))
    return values or None


def _classify_message(message: object) -> HandlerResult:
    if not isinstance(message, str):
        return None, None
    if message.startswith(_EMAIL_MESSAGE):
        return ObservationKind.FORMAT, FormatPayload(name="email")
    match = _TYPE_MESSAGE.match(message)
    type_name = _MESSAGE_TYPE_TO_JSON_TYPE.get(match.group(1)) if match else None
    if type_name is None:
        return None, None
    return ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=type_name)


def _missing(_context: dict) -> HandlerResult:
    return ObservationKind.MUST_NOT_BE_BLANK, None


def _string_too_short(context: dict) -> HandlerResult:
    min_length = context.get("min_length")
    if not isinstance(min_length, int):
        return None, None
    return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=min_length, max=None)


def _string_too_long(context: dict) -> HandlerResult:
    max_length = context.get("max_length")
    if not isinstance(max_length, int):
        return None, None
    return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=max_length)


def _limit_value_size_bound(direction: BoundDirection) -> Handler:
    def handler(context: dict) -> HandlerResult:
        limit = context.get("limit_value")
        if not isinstance(limit, int) or isinstance(limit, bool):
            return None, None
        if direction is BoundDirection.MIN:
            return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=limit, max=None)
        return ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=limit)

    return handler


def _numeric_bound(direction: BoundDirection, exclusive: bool, context_key: str) -> Handler:
    def handler(context: dict) -> HandlerResult:
        bound = context.get(context_key)
        # Decimal fields put a `Decimal` in `ctx`; JSON Schema bounds take a float.
        if isinstance(bound, Decimal):
            bound = float(bound)
        if not isinstance(bound, (int, float)) or isinstance(bound, bool):
            return None, None
        return ObservationKind.NUMERIC_BOUND, NumericBoundPayload(bound=bound, direction=direction, exclusive=exclusive)

    return handler


def _type_mismatch(type_name: str) -> Handler:
    def handler(_context: dict) -> HandlerResult:
        return ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=type_name)

    return handler


def _string_pattern_mismatch(context: dict) -> HandlerResult:
    pattern = context.get("pattern")
    if not isinstance(pattern, str):
        return None, None
    return ObservationKind.PATTERN, PatternPayload(regex=pattern)


def _enum_handler(context: dict) -> HandlerResult:
    values = _parse_expected(context.get("expected"))
    if values is None:
        return None, None
    return ObservationKind.ENUM, EnumPayload(values=values)


def _format_handler(format_name: str) -> Handler:
    def handler(_context: dict) -> HandlerResult:
        return ObservationKind.FORMAT, FormatPayload(name=format_name)

    return handler


_TYPE_CODE_HANDLERS: dict[str, Handler] = {
    "missing": _missing,
    "value_error.missing": _missing,
    "string_too_short": _string_too_short,
    "string_too_long": _string_too_long,
    "value_error.any_str.min_length": _limit_value_size_bound(BoundDirection.MIN),
    "value_error.any_str.max_length": _limit_value_size_bound(BoundDirection.MAX),
    "greater_than": _numeric_bound(BoundDirection.MIN, exclusive=True, context_key="gt"),
    "greater_than_equal": _numeric_bound(BoundDirection.MIN, exclusive=False, context_key="ge"),
    "less_than": _numeric_bound(BoundDirection.MAX, exclusive=True, context_key="lt"),
    "less_than_equal": _numeric_bound(BoundDirection.MAX, exclusive=False, context_key="le"),
    "value_error.number.not_gt": _numeric_bound(BoundDirection.MIN, exclusive=True, context_key="limit_value"),
    "value_error.number.not_ge": _numeric_bound(BoundDirection.MIN, exclusive=False, context_key="limit_value"),
    "value_error.number.not_lt": _numeric_bound(BoundDirection.MAX, exclusive=True, context_key="limit_value"),
    "value_error.number.not_le": _numeric_bound(BoundDirection.MAX, exclusive=False, context_key="limit_value"),
    "type_error.str": _type_mismatch("string"),
    "type_error.integer": _type_mismatch("integer"),
    "type_error.float": _type_mismatch("number"),
    "type_error.bool": _type_mismatch("boolean"),
    "type_error.list": _type_mismatch("array"),
    "type_error.dict": _type_mismatch("object"),
    "string_pattern_mismatch": _string_pattern_mismatch,
    "value_error.str.regex": _string_pattern_mismatch,
    "enum": _enum_handler,
    "literal_error": _enum_handler,
    # Date and time failures use a different code per input shape; all map to one format.
    "date_parsing": _format_handler("date"),
    "date_from_datetime_parsing": _format_handler("date"),
    "date_from_datetime_inexact": _format_handler("date"),
    "datetime_parsing": _format_handler("date-time"),
    "datetime_from_date_parsing": _format_handler("date-time"),
    "time_parsing": _format_handler("time"),
    "uuid_parsing": _format_handler("uuid"),
    "url_parsing": _format_handler("uri"),
    "value_error.email": _format_handler("email"),
    "value_error.url": _format_handler("uri"),
    "type_error.uuid": _format_handler("uuid"),
    "value_error.date": _format_handler("date"),
    "value_error.datetime": _format_handler("date-time"),
    "value_error.time": _format_handler("time"),
}


def _detail_entries(body: object) -> list | None:
    # Entries live under `detail` (FastAPI) or `exception_detail` (some apps); same shape.
    if not isinstance(body, dict):
        return None
    for key in ("detail", "exception_detail"):
        entries = body.get(key)
        if isinstance(entries, list) and entries:
            return entries
    return None


@PARSERS.register
class PydanticParser:
    """Parser for Pydantic `ValidationError` envelopes: `{"detail"|"exception_detail": [{type, loc, ctx}, ...]}`."""

    priority = 7

    def can_parse(self, *, body: object) -> bool:
        entries = _detail_entries(body)
        if entries is None:
            return False
        first = entries[0]
        return isinstance(first, dict) and isinstance(first.get("type"), str) and isinstance(first.get("loc"), list)

    def parse(
        self,
        *,
        operation: APIOperation,
        body: object,
        case: Case,
    ) -> tuple[Observation, ...]:
        entries = _detail_entries(body)
        if entries is None:
            return ()
        observations: list[Observation] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            type_code = entry.get("type")
            loc = entry.get("loc")
            if not isinstance(type_code, str) or not isinstance(loc, list):
                continue
            if type_code == "extra_forbidden":
                # Rejected key is the last `loc` segment; forbid extras on its parent.
                location, path = _split_loc(loc, case)
                parent_path = path[:-1]
                raw_message = entry.get("msg")
                observations.append(
                    Observation(
                        operation_label=operation.label,
                        location=location,
                        parameter_path=parent_path,
                        kind=ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES,
                        raw_message=raw_message if isinstance(raw_message, str) else "",
                        payload=None,
                    )
                )
                continue
            location, path = _split_loc(loc, case)
            handler = _TYPE_CODE_HANDLERS.get(type_code)
            if handler is None:
                kind, payload = _classify_message(entry.get("msg"))
            else:
                raw_context = entry.get("ctx")
                kind, payload = handler(raw_context if isinstance(raw_context, dict) else {})
            if kind is None:
                continue
            if not path and not (loc == ["body"] and kind is ObservationKind.MUST_NOT_BE_BLANK):
                continue
            raw_message = entry.get("msg")
            observations.append(
                Observation(
                    operation_label=operation.label,
                    location=location,
                    parameter_path=path,
                    kind=kind,
                    raw_message=raw_message if isinstance(raw_message, str) else "",
                    payload=payload,
                )
            )
        return tuple(observations)
