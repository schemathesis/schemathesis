from __future__ import annotations

import re
from typing import TYPE_CHECKING, TypeGuard

from schemathesis.core import NOT_SET
from schemathesis.core.error_feedback.parsers import PARSERS
from schemathesis.core.error_feedback.parsers.extractors import (
    ClassificationResult,
    DictHandler,
    RegexHandler,
    bound_from,
    enum_from_values,
    location_for_method,
    match_message,
    named_format,
    numeric_bound_handler,
    observe,
    observe_at,
    pattern_from_match,
    pattern_handler,
    required_handler,
    size_bound_handler,
    size_from,
    type_mismatch,
)
from schemathesis.core.error_feedback.store import (
    BoundDirection,
    Observation,
    ObservationKind,
    ParameterPath,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import as_index_or_key, decode_pointer_segment

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

_LOCATION_PREFIXES: dict[str, ParameterLocation] = {
    "body": ParameterLocation.BODY,
    "query": ParameterLocation.QUERY,
    "params": ParameterLocation.PATH,
    "headers": ParameterLocation.HEADER,
}

_FASTIFY_VALIDATION_CODE = "FST_ERR_VALIDATION"


def _to_segment(raw: str) -> str | int:
    """Decode an RFC 6901 segment; ASCII-digit segments become ints (array indices)."""
    return as_index_or_key(decode_pointer_segment(raw))


def _split_instance_path(raw: str) -> ParameterPath:
    """`/user/email` -> ('user', 'email'); `/tags/0` -> ('tags', 0); '' -> ()."""
    if not raw:
        return ()
    return tuple(_to_segment(s) for s in raw.lstrip("/").split("/"))


def _split_dotted_path(raw: str) -> ParameterPath:
    """Legacy AJV 6 `dataPath` form: `.email` / `.user.email` / `[0]` / `['weird key']`."""
    if not raw:
        return ()
    segments: list[str | int] = []
    for token in re.findall(r"\.([^.\[]+)|\[([0-9]+)\]|\['([^']+)'\]", raw):
        prop, index, quoted = token
        if index:
            segments.append(int(index))
        elif quoted:
            segments.append(quoted)
        else:
            segments.append(prop)
    return tuple(segments)


def _params(error: dict) -> dict:
    raw = error.get("params")
    return raw if isinstance(raw, dict) else {}


def _format_handler(params: dict) -> tuple[ClassificationResult, ...]:
    name = params.get("format")
    if not isinstance(name, str):
        return ()
    return (named_format(name),)


def _enum_handler(params: dict) -> tuple[ClassificationResult, ...]:
    return enum_from_values(params.get("allowedValues"))


def _type_handler(params: dict) -> tuple[ClassificationResult, ...]:
    expected = params.get("type")
    if not isinstance(expected, str):
        return ()
    return (type_mismatch(expected),)


_KEYWORD_HANDLERS: dict[str, DictHandler] = {
    "format": _format_handler,
    "pattern": pattern_handler,
    "enum": _enum_handler,
    "type": _type_handler,
    "required": required_handler,
    "minLength": size_from("limit", BoundDirection.MIN),
    "maxLength": size_from("limit", BoundDirection.MAX),
    "minItems": size_from("limit", BoundDirection.MIN),
    "maxItems": size_from("limit", BoundDirection.MAX),
    "minimum": bound_from("limit", BoundDirection.MIN, exclusive=False),
    "maximum": bound_from("limit", BoundDirection.MAX, exclusive=False),
    "exclusiveMinimum": bound_from("limit", BoundDirection.MIN, exclusive=True),
    "exclusiveMaximum": bound_from("limit", BoundDirection.MAX, exclusive=True),
}


def _array_base_path(error: dict) -> ParameterPath:
    raw = error.get("instancePath")
    return _split_instance_path(raw) if isinstance(raw, str) else _split_dotted_path(error["dataPath"])


def _array_form_path(error: dict, base_path: ParameterPath) -> ParameterPath | None:
    if error.get("keyword") == "required":
        missing = _params(error).get("missingProperty")
        if not isinstance(missing, str):
            return None
        return (*base_path, missing)
    if not base_path:
        return None
    return base_path


def _is_root_body_type_error(error: dict, location: ParameterLocation, case: Case) -> bool:
    if location is not ParameterLocation.BODY:
        return False
    if case.body is not NOT_SET and case.body is not None:
        return False
    if error.get("keyword") != "type":
        return False
    return isinstance(_params(error).get("type"), str)


def _is_ajv_array_error(error: object) -> TypeGuard[dict]:
    return (
        isinstance(error, dict)
        and isinstance(error.get("keyword"), str)
        and (isinstance(error.get("instancePath"), str) or isinstance(error.get("dataPath"), str))
    )


def _extract_array_errors(body: object) -> list[dict] | None:
    if not isinstance(body, dict):
        return None
    candidate = body.get("errors")
    if not isinstance(candidate, list) or not candidate or not all(_is_ajv_array_error(e) for e in candidate):
        return None
    return candidate


# Fastify single-message form: `body must <phrase>` (root) or `<location>/<path> must <phrase>`.
_FASTIFY_CLAUSE = re.compile(
    r"(?P<location>body|query|params|headers)(?:/(?P<path>[^ ]+))? must "
    r"(?P<rest>.+?)(?=, (?:body|query|params|headers)(?:/| )|$)"
)
_FASTIFY_REQUIRED = re.compile(r"have required property '(.+?)'")


def _fastify_format(match: re.Match[str]) -> ClassificationResult:
    return named_format(match.group(1))


def _fastify_type(match: re.Match[str]) -> ClassificationResult:
    return type_mismatch(match.group(1))


_FASTIFY_PHRASE_HANDLERS: tuple[tuple[re.Pattern[str], RegexHandler], ...] = (
    (re.compile(r'^match format "(.+?)"$'), _fastify_format),
    (re.compile(r'^match pattern "(.+?)"$'), pattern_from_match),
    (re.compile(r"^be (integer|number|string|boolean|array|object|null)$"), _fastify_type),
    (re.compile(r"^NOT have fewer than (\d+) characters$"), size_bound_handler(direction=BoundDirection.MIN)),
    (re.compile(r"^NOT have more than (\d+) characters$"), size_bound_handler(direction=BoundDirection.MAX)),
    (re.compile(r"^NOT have fewer than (\d+) items$"), size_bound_handler(direction=BoundDirection.MIN)),
    (re.compile(r"^NOT have more than (\d+) items$"), size_bound_handler(direction=BoundDirection.MAX)),
    (re.compile(r"^be >= (-?\d+(?:\.\d+)?)$"), numeric_bound_handler(direction=BoundDirection.MIN, exclusive=False)),
    (re.compile(r"^be <= (-?\d+(?:\.\d+)?)$"), numeric_bound_handler(direction=BoundDirection.MAX, exclusive=False)),
    (re.compile(r"^be > (-?\d+(?:\.\d+)?)$"), numeric_bound_handler(direction=BoundDirection.MIN, exclusive=True)),
    (re.compile(r"^be < (-?\d+(?:\.\d+)?)$"), numeric_bound_handler(direction=BoundDirection.MAX, exclusive=True)),
)


def _classify_fastify_phrase(phrase: str) -> tuple[ClassificationResult, ...]:
    classification = match_message(_FASTIFY_PHRASE_HANDLERS, phrase)
    return () if classification is None else (classification,)


def _split_fastify_clauses(message: str) -> list[tuple[ParameterLocation, ParameterPath, str]]:
    clauses: list[tuple[ParameterLocation, ParameterPath, str]] = []
    for match in _FASTIFY_CLAUSE.finditer(message):
        location = _LOCATION_PREFIXES[match.group("location")]
        raw_path = match.group("path") or ""
        path = tuple(_to_segment(s) for s in raw_path.split("/")) if raw_path else ()
        clauses.append((location, path, match.group("rest").strip()))
    return clauses


def _is_fastify_envelope(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    if body.get("code") != _FASTIFY_VALIDATION_CODE:
        return False
    return isinstance(body.get("message"), str)


def _fastify_observations(body: dict, operation_label: str) -> tuple[Observation, ...]:
    message = body["message"]
    clauses = _split_fastify_clauses(message)
    if not clauses:
        return ()
    observations: list[Observation] = []
    for location, path, phrase in clauses:
        required_match = _FASTIFY_REQUIRED.match(phrase)
        if required_match is not None:
            full_path = (*path, required_match.group(1))
            observations.append(
                observe_at(operation_label, location, full_path, (ObservationKind.MUST_NOT_BE_BLANK, None), message)
            )
            continue
        if not path:
            continue
        for kind, payload in _classify_fastify_phrase(phrase):
            observations.append(observe_at(operation_label, location, path, (kind, payload), message))
    return tuple(observations)


def _array_observations(errors: list[dict], operation: APIOperation, case: Case) -> tuple[Observation, ...]:
    observations: list[Observation] = []
    for error in errors:
        handler = _KEYWORD_HANDLERS.get(error["keyword"])
        if handler is None:
            continue
        message = error.get("message")
        raw_message = message if isinstance(message, str) else ""
        base_path = _array_base_path(error)
        path = _array_form_path(error, base_path)
        if path is None:
            if not base_path and _is_root_body_type_error(error, location_for_method(operation.method), case):
                observations.append(
                    observe_at(
                        operation.label,
                        ParameterLocation.BODY,
                        (),
                        (ObservationKind.MUST_NOT_BE_BLANK, None),
                        raw_message,
                    )
                )
            continue
        for classification in handler(_params(error)):
            observations.append(observe(operation, path, classification, raw_message, case))
    return tuple(observations)


@PARSERS.register
class AjvParser:
    """Parser for AJV / Fastify validation envelopes."""

    priority = 12

    def can_parse(self, *, body: object) -> bool:
        if _extract_array_errors(body) is not None:
            return True
        if _is_fastify_envelope(body):
            assert isinstance(body, dict)
            return bool(_split_fastify_clauses(body["message"]))
        return False

    def parse(self, *, operation: APIOperation, body: object, case: Case) -> tuple[Observation, ...]:
        errors = _extract_array_errors(body)
        if errors is not None:
            return _array_observations(errors, operation, case)
        if _is_fastify_envelope(body):
            assert isinstance(body, dict)
            return _fastify_observations(body, operation.label)
        return ()


__all__ = ["AjvParser"]
