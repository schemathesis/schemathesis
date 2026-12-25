from __future__ import annotations

import re
from typing import TYPE_CHECKING

from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    DictHandler,
    bound_from,
    format_handler,
    named_format,
    observe_at,
    pattern_handler,
    required_handler,
    size_from,
    type_mismatch,
)
from schemathesis.core.error_feedback.store import (
    BoundDirection,
    EnumPayload,
    Observation,
    ObservationKind,
    ParameterPath,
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


def _classify_message(message: object) -> tuple[ClassificationResult, ...]:
    if not isinstance(message, str):
        return ()
    if message.startswith(_EMAIL_MESSAGE):
        return (named_format("email"),)
    match = _TYPE_MESSAGE.match(message)
    type_name = _MESSAGE_TYPE_TO_JSON_TYPE.get(match.group(1)) if match else None
    return () if type_name is None else (type_mismatch(type_name),)


def _type_mismatch(type_name: str) -> DictHandler:
    def handler(_context: dict) -> tuple[ClassificationResult, ...]:
        return (type_mismatch(type_name),)

    return handler


def _enum_handler(context: dict) -> tuple[ClassificationResult, ...]:
    values = _parse_expected(context.get("expected"))
    return () if values is None else ((ObservationKind.ENUM, EnumPayload(values=values)),)


_TYPE_CODE_HANDLERS: dict[str, DictHandler] = {
    "missing": required_handler,
    "value_error.missing": required_handler,
    "string_too_short": size_from("min_length", BoundDirection.MIN),
    "string_too_long": size_from("max_length", BoundDirection.MAX),
    "value_error.any_str.min_length": size_from("limit_value", BoundDirection.MIN),
    "value_error.any_str.max_length": size_from("limit_value", BoundDirection.MAX),
    "greater_than": bound_from("gt", BoundDirection.MIN, exclusive=True),
    "greater_than_equal": bound_from("ge", BoundDirection.MIN, exclusive=False),
    "less_than": bound_from("lt", BoundDirection.MAX, exclusive=True),
    "less_than_equal": bound_from("le", BoundDirection.MAX, exclusive=False),
    "value_error.number.not_gt": bound_from("limit_value", BoundDirection.MIN, exclusive=True),
    "value_error.number.not_ge": bound_from("limit_value", BoundDirection.MIN, exclusive=False),
    "value_error.number.not_lt": bound_from("limit_value", BoundDirection.MAX, exclusive=True),
    "value_error.number.not_le": bound_from("limit_value", BoundDirection.MAX, exclusive=False),
    "type_error.str": _type_mismatch("string"),
    "type_error.integer": _type_mismatch("integer"),
    "type_error.float": _type_mismatch("number"),
    "type_error.bool": _type_mismatch("boolean"),
    "type_error.list": _type_mismatch("array"),
    "type_error.dict": _type_mismatch("object"),
    "string_pattern_mismatch": pattern_handler,
    "value_error.str.regex": pattern_handler,
    "enum": _enum_handler,
    "literal_error": _enum_handler,
    # Date and time failures use a different code per input shape; all map to one format.
    "date_parsing": format_handler("date"),
    "date_from_datetime_parsing": format_handler("date"),
    "date_from_datetime_inexact": format_handler("date"),
    "datetime_parsing": format_handler("date-time"),
    "datetime_from_date_parsing": format_handler("date-time"),
    "time_parsing": format_handler("time"),
    "uuid_parsing": format_handler("uuid"),
    "url_parsing": format_handler("uri"),
    "value_error.email": format_handler("email"),
    "value_error.url": format_handler("uri"),
    "type_error.uuid": format_handler("uuid"),
    "value_error.date": format_handler("date"),
    "value_error.datetime": format_handler("date-time"),
    "value_error.time": format_handler("time"),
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
            message = entry.get("msg")
            raw_message = message if isinstance(message, str) else ""
            if type_code == "extra_forbidden":
                # Rejected key is the last `loc` segment; forbid extras on its parent.
                location, path = _split_loc(loc, case)
                observations.append(
                    observe_at(
                        operation.label,
                        location,
                        path[:-1],
                        (ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None),
                        raw_message,
                    )
                )
                continue
            location, path = _split_loc(loc, case)
            handler = _TYPE_CODE_HANDLERS.get(type_code)
            if handler is None:
                classifications = _classify_message(message)
            else:
                raw_context = entry.get("ctx")
                classifications = handler(raw_context if isinstance(raw_context, dict) else {})
            for classification in classifications:
                if path or (loc == ["body"] and classification[0] is ObservationKind.MUST_NOT_BE_BLANK):
                    observations.append(observe_at(operation.label, location, path, classification, raw_message))
        return tuple(observations)
