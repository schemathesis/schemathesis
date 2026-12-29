from __future__ import annotations

import enum
import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from functools import wraps
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import ParseResult, parse_qs, unquote, urlparse

import schemathesis
from schemathesis.auths import without_credentials
from schemathesis.checks import CheckContext, CheckFunction
from schemathesis.core import NOT_SET, media_types, string_to_boolean
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.failures import AcceptedNegativeData, AuthScenario, Failure, IgnoredAuth, reason_phrase
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    get_types,
    iter_branches,
    make_validator,
    property_schemas,
    resolve_bundled_ref,
    resolve_ref_in_own_bundle,
    resolve_ref_keeping_bundle,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, as_object_schema, declares_type
from schemathesis.core.mutations import Mutation, OperatorKind, render_mutations
from schemathesis.core.parameters import (
    NAMED_PARAMETER_LOCATIONS,
    PARAMETER_LOCATIONS,
    ParameterLocation,
    plain_str_values,
)
from schemathesis.core.transforms import resolve_path, to_wire_text
from schemathesis.core.transport import (
    AUTH_REJECTION_STATUSES,
    SAFE_METHODS,
    CallOutcome,
    Response,
    expand_status_code,
    expand_status_codes,
    find_header,
    has_header,
    is_success_status,
    response_content_type,
)
from schemathesis.core.validation import contains_lone_surrogate
from schemathesis.generation.case import Case
from schemathesis.generation.meta import (
    REQUEST_SHAPE_PROBES,
    CoveragePhaseData,
    CoverageScenario,
    ExamplesPhaseData,
    FuzzingPhaseData,
    StatefulPhaseData,
    coverage_scenario,
)
from schemathesis.hooks import dispatch_classify_call_outcome
from schemathesis.openapi.checks import (
    AllowHeaderMismatch,
    EnsureResourceAvailability,
    JsonSchemaError,
    MalformedMediaType,
    MissingContentType,
    MissingHeaderNotRejected,
    MissingHeaders,
    RejectedPositiveData,
    UndefinedContentType,
    UndefinedStatusCode,
    UnsupportedMethodResponse,
    UseAfterFree,
)
from schemathesis.specs.openapi._auth_retry import (
    declares_authorization_header,
    get_security_parameters,
    parse_cookie_header,
    set_invalid_auth,
)
from schemathesis.specs.openapi.serialization import (
    COLLECTION_FORMAT_DELIMITERS,
    inner_array_separator,
    sends_members_as_query_parameters,
)
from schemathesis.specs.openapi.utils import (
    array_separator,
    coerce_wire_string,
    declared_methods,
    numeric_wire_value_is_valid,
    parameter_types,
    path_array_delimiters,
    reads_as_null,
    sent_text_is_valid,
    sibling_template_declares,
    wire_items_are_valid,
    with_declared_header_names,
)
from schemathesis.transport.prepare import params_by_name, prepare_path, replaces_body
from schemathesis.transport.serialization import contains_binary

if TYPE_CHECKING:
    import jsonschema_rs

    from schemathesis.checks import CheckInternals
    from schemathesis.engine.recorder import RecordedScenario
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.parameters import OpenApiBody, OpenApiParameter, OpenApiParameterSet
    from schemathesis.specs.openapi.adapter.security import SecurityParameter
    from schemathesis.specs.openapi.schemas import OpenApiSchema


def is_request_shape_probe(case: Case) -> bool:
    # Response conformance does not matter for these probes.
    return coverage_scenario(case) in REQUEST_SHAPE_PROBES


def _is_openapi(case: Case) -> bool:
    from schemathesis.specs.openapi.schemas import OpenApiSchema

    return isinstance(case.operation.schema, OpenApiSchema)


def requires_openapi_schema(func: CheckFunction) -> CheckFunction:
    """Skip the check if the operation does not belong to an OpenAPI schema."""

    @wraps(func)
    def wrapper(ctx: CheckContext, response: Response, case: Case) -> bool | None:
        if not _is_openapi(case):
            return True
        return func(ctx, response, case)

    return wrapper


def skips_request_shape_probes(func: CheckFunction) -> CheckFunction:
    """Skip the check when a coverage request-shape probe targets the server."""

    @wraps(func)
    def wrapper(ctx: CheckContext, response: Response, case: Case) -> bool | None:
        if is_request_shape_probe(case):
            return True
        return func(ctx, response, case)

    return wrapper


def requires_case_meta(func: CheckFunction) -> CheckFunction:
    """Skip the check when `case.meta` is not available."""

    @wraps(func)
    def wrapper(ctx: CheckContext, response: Response, case: Case) -> bool | None:
        if case.meta is None:
            return True
        return func(ctx, response, case)

    return wrapper


def _get_openapi_schema(case: Case) -> OpenApiSchema:
    return cast("OpenApiSchema", case.operation.schema)


@schemathesis.check
@requires_openapi_schema
@skips_request_shape_probes
def status_code_conformance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    status_codes = case.operation.responses.status_codes
    # "default" can be used as the default response object for all HTTP codes that are not covered individually
    if "default" in status_codes:
        return None
    allowed_status_codes = list(_expand_status_codes(status_codes))
    if response.status_code not in allowed_status_codes:
        defined_status_codes = list(map(str, status_codes))
        responses_list = ", ".join(defined_status_codes)
        raise UndefinedStatusCode(
            operation=case.operation.label,
            status_code=response.status_code,
            defined_status_codes=defined_status_codes,
            allowed_status_codes=allowed_status_codes,
            message=f"Received: {response.status_code}\nDocumented: {responses_list}",
        )
    return None  # explicitly return None for mypy


def _expand_status_codes(responses: tuple[str, ...]) -> Iterator[int]:
    for code in responses:
        yield from expand_status_code(code)


@schemathesis.check
@requires_openapi_schema
@skips_request_shape_probes
def content_type_conformance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    schema = _get_openapi_schema(case)
    documented_content_types = schema.get_content_types(case.operation, response)
    if not documented_content_types:
        return None
    content_type = response_content_type(response)
    if content_type is None:
        all_media_types = [f"\n- `{content_type}`" for content_type in documented_content_types]
        raise MissingContentType(
            operation=case.operation.label,
            message=f"The following media types are documented in the schema:{''.join(all_media_types)}",
            media_types=documented_content_types,
        )
    for option in documented_content_types:
        try:
            expected_main, expected_sub = media_types.parse(option)
        except ValueError:
            _reraise_malformed_media_type(case, "Schema", option, option)
        try:
            received_main, received_sub = media_types.parse(content_type)
        except ValueError:
            _reraise_malformed_media_type(case, "Response", content_type, option)
        if media_types.matches_parts((expected_main, expected_sub), (received_main, received_sub)):
            return None
    raise UndefinedContentType(
        operation=case.operation.label,
        message=f"Received: {content_type}\nDocumented: {', '.join(documented_content_types)}",
        content_type=content_type,
        defined_content_types=documented_content_types,
    )


def _reraise_malformed_media_type(case: Case, location: str, actual: str, defined: str) -> NoReturn:
    raise MalformedMediaType(
        operation=case.operation.label,
        message=f"Media type for {location} is incorrect\n\nReceived: {actual}\nDocumented: {defined}",
        actual=actual,
        defined=defined,
    )


@schemathesis.check
@requires_openapi_schema
@skips_request_shape_probes
def response_headers_conformance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    from schemathesis.specs.openapi.validation import invalid_header_schema, maybe_raise_one_or_more

    response_definition = case.operation.responses.find_by_status_code(response.status_code)
    if response_definition is None:
        return None
    headers = response_definition.headers
    if not headers:
        return None

    errors: list[Failure] = []

    missing_headers = []

    for name, header in headers.items():
        values = response.headers.get(name.lower())
        if values is None:
            if header.is_required:
                missing_headers.append(name)
            continue
        # A header whose schema refers to a missing component has nothing to validate against.
        if header.unresolvable_reference is not None:
            continue
        try:
            validator = header.validator
        except ValueError as error:
            raise invalid_header_schema(case.operation, error, name, header.name_to_uri) from error
        if header.is_json:
            coerced = _parse_json_or_text(values[0])
        else:
            coerced = _coerce_header_value(
                values[0],
                header.schema,
                header.adapter.jsonschema_validator_cls,
                explode=header.definition.get("explode", False),
            )
        for exc in validator.iter_errors(coerced):
            errors.append(
                JsonSchemaError(
                    title="Response header does not conform to the schema",
                    operation=case.operation.label,
                    exc=exc,
                    root_schema=header.schema,
                    config=case.operation.schema.config.output,
                    name_to_uri=header.name_to_uri,
                    location=("headers", name),
                )
            )

    if missing_headers:
        formatted_headers = [f"\n- `{header}`" for header in missing_headers]
        message = f"The following required headers are missing from the response:{''.join(formatted_headers)}"
        errors.append(MissingHeaders(operation=case.operation.label, message=message, missing_headers=missing_headers))

    return maybe_raise_one_or_more(errors)  # type: ignore[func-returns-value]


def _parse_json_or_text(value: str) -> object:
    # A value that is not JSON is validated as text, so the schema reports the mismatch
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    # Python accepts escapes of lone surrogates, which valid JSON can not contain
    return value if contains_lone_surrogate(parsed) else parsed


def _object_pairs_from_text(value: str, *, explode: bool, separator: str = ",") -> list[list[str]] | None:
    """Key-value pairs of an object sent as `k=v,k=v` when exploded and `k,v,k,v` otherwise, if they all pair up."""
    if explode:
        pairs = [item.split("=", 1) for item in value.split(separator)]
    else:
        items = value.split(separator)
        pairs = [items[i : i + 2] for i in range(0, len(items), 2)]
    if any(len(pair) != 2 for pair in pairs):
        return None
    return pairs


def _coerce_header_value(
    value: str,
    schema: JsonSchema,
    validator_cls: type[jsonschema_rs.Validator],
    *,
    explode: bool = False,
    references: frozenset[str] = frozenset(),
) -> object:
    """Read header text as the first value `schema` accepts, or as the likeliest one when it accepts none."""
    # Header text is already a string.
    if isinstance(schema, dict) and schema.get("type") == "string":
        return value
    readings = _header_readings(value, schema, validator_cls, explode=explode, references=references)
    validator = try_make_validator(schema, validator_cls) if len(readings) > 1 else None
    if validator is None:
        return readings[0]
    return next((reading for reading in readings if validator.is_valid(reading)), readings[0])


def _header_readings(
    value: str,
    schema: JsonSchema,
    validator_cls: type[jsonschema_rs.Validator],
    *,
    explode: bool,
    references: frozenset[str],
) -> list[object]:
    """Values the header text may stand for, the likeliest first; never empty."""
    schema = as_object_schema(schema)
    if "type" not in schema:
        reference = schema.get("$ref")
        if isinstance(reference, str):
            # A recursive schema reads the same text again and again unless splitting makes it shorter.
            if reference in references:
                return [value]
            return _header_readings(
                value,
                resolve_ref_keeping_bundle(schema),
                validator_cls,
                explode=explode,
                references=references | {reference},
            )
        branches = [branch for keyword in ("anyOf", "oneOf", "allOf") for branch in schema.get(keyword, [])]
        if branches:
            return [
                reading
                for branch in branches
                for reading in _header_readings(
                    value, schema_with_bundle(branch, schema), validator_cls, explode=explode, references=references
                )
            ]
        # An untyped schema allows any type, but nothing tells how to read its header other than as text.
        if "enum" not in schema and "const" not in schema:
            return [value]
    types = parameter_types(schema)
    readings: list[object] = []
    # OpenAPI 3 headers use `simple` style: `k=v,k=v` when exploded, `k,v,k,v` otherwise.
    if "object" in types and "type" in schema:
        pairs = _object_pairs_from_text(value, explode=explode)
        if pairs is not None:
            properties = property_schemas(schema)
            additional = schema_with_bundle(schema.get("additionalProperties", {}), schema)
            readings.append(
                {key: _coerce_header_value(item, properties.get(key, additional), validator_cls) for key, item in pairs}
            )
    if "array" in types and "type" in schema:
        # Swagger 2.0 joins items with `collectionFormat` (default `csv`); each split item is coerced against `items`.
        delimiter = COLLECTION_FORMAT_DELIMITERS.get(schema.get("collectionFormat", "csv"))
        if delimiter is not None:
            items = schema_with_bundle(schema.get("items", {}), schema)
            readings.append(
                [
                    _coerce_header_value(
                        item, items, validator_cls, references=references if item == value else frozenset()
                    )
                    for item in value.split(delimiter)
                ]
            )
    if "string" in types:
        readings.append(value)
    if "null" in types and value.lower() == "null":
        readings.append(None)
    coerced = coerce_wire_string(value, types)
    if coerced is not None:
        readings.append(coerced)
    return readings or [value]


@schemathesis.check
@skips_request_shape_probes
def response_schema_conformance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    return case.operation.validate_response(response, case=case)


def _is_stringifying_media_type(media_type: str) -> bool:
    """Whether the media type sends every value as a string, as text types and `application/octet-stream` do."""
    return media_types.is_sent_as_text_parts(media_types.parse(media_type)) or media_type == "application/octet-stream"


def _declared_parameters_are_valid(case: Case, location: ParameterLocation) -> bool:
    """Whether the only difference from a valid request at `location` is undeclared extras, which servers ignore."""
    # Every non-body container defaults to an empty mapping, and the caller never passes `BODY`.
    value = case.get_container(location)
    assert isinstance(value, Mapping)
    container = case.operation.get_parameter_set(location)
    schema = container.schema
    properties = property_schemas(schema)
    if _has_serialization_sensitive_types(properties, container):
        # Arrays and objects are rewritten on the wire, so post-serialization validity is unknowable.
        return False
    validator_cls = case.operation.schema.adapter.jsonschema_validator_cls
    try:
        declared = _declared_values(value, container, properties, validator_cls)
        return make_validator(schema, validator_cls).is_valid(declared)
    except Exception:
        # Schema the validator cannot read (e.g. a pattern valid in Python but not ECMA 262).
        return False


def _has_other_negated_location(case: Case, *locations: ParameterLocation) -> bool:
    """Whether a location outside `locations` has a negation the server could act on."""
    meta = case.meta
    assert meta is not None
    for other in PARAMETER_LOCATIONS:
        if other in locations:
            continue
        if not meta.is_negative_at(other):
            continue
        if other != ParameterLocation.BODY and _declared_parameters_are_valid(case, other):
            continue
        return True
    return False


def _body_negation_becomes_valid_after_serialization(response: Response, case: Case) -> bool:
    """Whether the body is the only negative part and turns valid once serialized, e.g. stringified as `text/plain`."""
    meta = case.meta
    assert meta is not None

    if not meta.is_negative_at(ParameterLocation.BODY):
        return False

    media_type = case.media_type
    if media_type is None:
        return False

    if _is_stringifying_media_type(media_type):
        if not _text_body_is_valid_as_sent(case, media_type):
            return False
    elif (
        not _form_body_is_valid_as_sent(response, case, media_type)
        and not _parts_body_is_valid_as_sent(response, case, media_type)
        and not _unnamed_form_body_is_valid_as_sent(case, media_type)
    ):
        return False

    return not _has_other_negated_location(case, ParameterLocation.BODY)


_STRUCTURED_TYPES = ("object", "array")


def _text_body_is_valid_as_sent(case: Case, media_type: str) -> bool:
    """Whether a body sent as text reads as a value its schema accepts, e.g. `118` for a string with `maxLength: 3`."""
    # Raw bytes have no text reading to validate.
    if media_type == "application/octet-stream" or isinstance(case.body, bytes):
        return True
    body = case.operation.get_body_for_media_type(media_type)
    if body is None:
        return True
    types = parameter_types(body.validation_schema)
    # Whether a server parses text into an object or array is unknown, so any text may be read as valid.
    if any(name in _STRUCTURED_TYPES for name in types):
        return True
    try:
        return sent_text_is_valid(to_wire_text(case.body), body.is_valid, types)
    except ValueError:
        # A schema no validator loads leaves validity unknown.
        return True


def _has_misread_array(case: Case) -> bool:
    """Whether an array sent as one value violates the schema once a server reads its items from the text."""
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter

    for parameter in case.operation.iter_parameters():
        assert isinstance(parameter, OpenApiParameter)
        separator = array_separator(parameter.definition, parameter.location)
        container = case.get_container(parameter.location)
        if separator is None or not isinstance(container, Mapping):
            continue
        value = container.get(parameter.name)
        schema = parameter.validation_schema
        if not isinstance(value, str) or "array" not in parameter_types(schema):
            continue
        try:
            validator = parameter.get_validator()
        except Exception:
            continue
        text = str(value)
        definition = parameter.definition
        readings = [text.split(separator)]
        if (
            parameter.location == ParameterLocation.COOKIE
            and definition.get("style", "form") == "form"
            and definition.get("explode", True)
        ):
            # Exploded `form` arrays have no separator inside a cookie, so servers may read the text as the only item.
            readings.append([text])
        if not all(_items_read_as_valid(parameter, items, validator.is_valid) for items in readings):
            return True
    return False


def _items_read_as_valid(parameter: OpenApiParameter, items: list[str], is_valid: Callable[[object], bool]) -> bool:
    """Whether a server reading the item texts of an array parameter gets a valid array."""
    return wire_items_are_valid(
        items, is_valid, parameter.validation_schema, inner_separator=inner_array_separator(parameter.definition)
    )


def _has_form_array_misread_by_splitting(response: Response, case: Case) -> bool:
    """Whether a Swagger 2.0 form array, split as its `collectionFormat` says, violates the schema."""
    body = case.operation.get_body_for_media_type(case.media_type)
    if body is None or not body.form_arrays:
        return False
    fields = _sent_form_fields(response, body.media_type) or {}
    validator = try_make_validator(body.optimized_schema, _get_openapi_schema(case).adapter.jsonschema_validator_cls)
    return validator is not None and any(
        name in fields and not _form_array_is_valid_as_sent(parameter, fields[name], validator)
        for name, parameter in body.form_arrays.items()
    )


def _form_array_is_valid_as_sent(
    parameter: JsonSchemaObject, texts: Sequence[str | None], validator: jsonschema_rs.Validator
) -> bool:
    name = parameter["name"]
    # These arrays are never sent as typed parts.
    texts = cast("list[str]", texts)

    def is_valid(value: object) -> bool:
        return not _has_errors_at(validator, {name: value}, name)

    separator = array_separator(parameter, ParameterLocation.BODY)
    items = texts if separator is None else texts[0].split(separator)
    # `allowEmptyValue` accepts a blank text as is.
    return is_valid(texts[0]) or wire_items_are_valid(
        items, is_valid, parameter, inner_separator=inner_array_separator(parameter)
    )


def _is_unnamed_form_body(case: Case) -> bool:
    """Whether a form body has no named fields to send, e.g. a top-level array."""
    # Bytes go out verbatim and may already be a complete form.
    if case.body is NOT_SET or isinstance(case.body, (dict, bytes)) or case.media_type is None:
        return False
    if media_types.is_form_urlencoded(case.media_type):
        # Text goes out verbatim as an encoded form.
        return not isinstance(case.body, str)
    return media_types.parse(case.media_type) == ("multipart", "form-data")


def _body_accepts(case: Case, media_type: str, value: object) -> bool:
    body = case.operation.get_body_for_media_type(media_type)
    if body is None:
        return False
    try:
        return body.is_valid(value)
    except ValueError:
        # A schema no validator loads, e.g. one holding YAML `!!binary` values, leaves validity unknown.
        return False


def _unnamed_form_body_is_valid_as_sent(case: Case, media_type: str) -> bool:
    """Whether a multipart body without named fields satisfies its schema as the empty form a server reads from it."""
    # A urlencoded body goes out as text, read from the fields it holds.
    if media_types.is_form_urlencoded(media_type) or not _is_unnamed_form_body(case):
        return False
    return _body_accepts(case, media_type, {})


def _parts_body_is_valid_as_sent(response: Response, case: Case, media_type: str) -> bool:
    """Whether a body sent as unnamed parts, e.g. `multipart/mixed`, sent no parts while the schema allows none."""
    if not media_types.is_positional_multipart(media_type):
        return False
    request = response.request
    headers = f"Content-Type: {request.headers.get('Content-Type', '')}\r\n\r\n".encode()
    boundary = BytesParser(policy=HTTP).parsebytes(headers).get_boundary()
    # A document holding only its closing delimiter has no parts, which a server reads as the empty array.
    if not isinstance(request.body, bytes) or request.body.strip() != f"--{boundary}--".encode():
        return False
    return _body_accepts(case, media_type, [])


def _form_body_is_valid_as_sent(response: Response, case: Case, media_type: str) -> bool:
    """Whether a form body satisfies its schema as the server reads the fields sent."""
    body = case.body
    # Urlencoded names round-trip exactly, while multipart escapes some characters in part names.
    is_urlencoded = media_types.is_form_urlencoded(media_type)
    if not isinstance(body, dict):
        # A non-object urlencoded body goes out as text a server reads as fields, e.g. `[]` as one empty field.
        if not is_urlencoded or not (isinstance(body, str) or _is_unnamed_form_body(case)):
            return False
        body = {}
    fields = _sent_form_fields(response, media_type)
    if fields is None:
        return False
    alternative = case.operation.get_body_for_media_type(media_type)
    if alternative is None:
        return False
    try:
        validator_cls = _get_openapi_schema(case).adapter.jsonschema_validator_cls
        validator = make_validator(alternative.optimized_schema, validator_cls)
        properties = resolve_ref_in_own_bundle(alternative.optimized_schema).get("properties", {})
        arrays = alternative.form_arrays
        # A field missing from the wire was never received; empty lists and objects send nothing at all.
        sent: dict[str, object] = {
            name: value
            for name, value in body.items()
            if name not in fields and name not in arrays and not is_urlencoded and value not in ([], {})
        }
        for name, texts in fields.items():
            if None in texts:
                # Typed parts are not plain text, so they keep the generated value.
                if name in body:
                    sent[name] = body[name]
                continue
            if name in arrays:
                # A blank text may also be read as an empty array.
                if not _form_array_is_valid_as_sent(arrays[name], texts, validator) and (
                    texts != [""] or _has_errors_at(validator, {name: []}, name)
                ):
                    return False
                sent[name] = texts
                continue
            if _deep_object_member(name, properties) is not None:
                # Object members are read as in a query: the text sent, or the repeated value that fits the member.
                sent[name] = texts[0] if len(texts) == 1 else list(texts)
                continue
            part_readings = [_form_text_readings(cast(str, text)) for text in texts]
            readings: list[object] = [reading for part in part_readings for reading in part]
            if not is_urlencoded:
                # Multipart sends each array item as its own part; urlencoded styles may join items into one value.
                readings = [[part[0] for part in part_readings], [part[-1] for part in part_readings], *readings]
            # Servers read one of the repeated values and may parse it into the declared type.
            sent[name] = next(
                (reading for reading in readings if not _has_errors_at(validator, {**sent, name: reading}, name)),
                readings[0],
            )
        instance = _merge_bracketed_names(sent, properties, validator_cls, alternative.optimized_schema)
        # Arrays are already checked as split text.
        return all(
            error.instance_path and error.instance_path[0] in arrays for error in validator.iter_errors(instance)
        )
    except Exception:
        # Schemas the validator cannot read - can't tell whether the sent body is valid
        return False


def _form_text_readings(text: str) -> list[object]:
    """The ways a server may read a form field: as text, or parsed as JSON into a number, boolean, or null."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return [text]
    return [text, parsed]


def _has_errors_at(validator: jsonschema_rs.Validator, instance: dict[str, object], name: str) -> bool:
    return any(error.instance_path[:1] == [name] for error in validator.iter_errors(instance))


def _sent_form_fields(response: Response, media_type: str) -> Mapping[str, Sequence[str | None]] | None:
    """Field values in the sent form body; `None` marks a typed value, sent neither as plain text nor as a file."""
    content = response.request.body
    if content is None and media_types.is_form_urlencoded(media_type):
        # A form without fields is sent as an empty body.
        return {}
    if isinstance(content, str):
        content = content.encode()
    if not isinstance(content, bytes):
        return None
    if media_types.is_form_urlencoded(media_type):
        return parse_qs(content.decode("ascii", errors="replace"), keep_blank_values=True)
    if media_types.parse(media_type) != ("multipart", "form-data"):
        return None
    content_type = response.request.headers.get("Content-Type", "")
    message = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + content)
    fields: dict[str, list[str | None]] = {}
    for part in message.iter_parts():
        # The encoder names every part.
        name = cast(str, part.get_param("name", header="content-disposition"))
        text = None
        payload = part.get_payload(decode=True)
        # Parts with their own content type are typed values; files, marked by a filename, reach the server as is.
        if isinstance(payload, bytes) and (part.get_filename() is not None or "content-type" not in part):
            # Servers decode form text leniently, replacing bytes that are not valid UTF-8.
            text = payload.decode(errors="replace")
        fields.setdefault(name, []).append(text)
    return fields


def _body_negation_is_only_forbidden_property(case: Case) -> bool:
    """Whether the body breaks only properties the request schema forbids, such as read-only ones.

    The spec lets servers ignore such input, so accepting it is no failure.
    """
    meta = case.meta
    assert meta is not None

    if not meta.is_negative_at(ParameterLocation.BODY):
        return False

    # Another negative component has its own expectation, so the check still applies.
    if _has_other_negated_location(case, ParameterLocation.BODY):
        return False

    if case.body is NOT_SET:
        return False

    validator_cls = _get_openapi_schema(case).adapter.jsonschema_validator_cls
    alternative = case.operation.get_body_for_media_type(case.media_type)
    if alternative is None:
        return False
    schema = alternative.optimized_schema
    permissive = alternative.permissive_schema
    # No property was forbidden, so validating against the permissive schema would repeat the check below.
    if permissive is schema:
        return False
    try:
        if make_validator(schema, validator_cls).is_valid(case.body):
            return False
        return make_validator(permissive, validator_cls).is_valid(case.body)
    except Exception:
        # Schemas or values the validator cannot read: what was negated is unknown
        return False


def _query_negation_becomes_valid_after_serialization(response: Response, case: Case) -> bool:
    """Whether array values for scalar query parameters reach the server as valid text.

    `[67]` sends `?page=67` like a scalar, and frameworks may pick any repeated key, so one valid element suffices.
    """
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter

    meta = case.meta
    assert meta is not None

    location = ParameterLocation.QUERY
    if not meta.is_negative_at(location):
        return False
    query: object = case.query
    if not isinstance(query, Mapping):
        return False

    neutralized: set[tuple[ParameterLocation, str]] = set()
    sent_query = _sent_query_values(response, case)

    for param_name, param_value in query.items():
        param = case.operation.query.get(param_name)
        if param is None:
            # This is an additional property, not a schema-defined parameter
            continue
        assert isinstance(param, OpenApiParameter)

        # An optional parameter that was not sent at all can't make the request invalid.
        if sent_query is not None and param_name not in sent_query and not param.is_required:
            neutralized.add((location, param_name))
            continue

        elements = param_value if isinstance(param_value, list) else []
        sent_texts = sent_query.get(param_name, []) if sent_query is not None else []
        if not elements and not sent_texts:
            continue

        schema = param.validation_schema
        expected_types = parameter_types(schema)

        if _declares_type(schema, "array"):
            continue

        try:
            validator = param.get_validator()
        except Exception:
            neutralized.add((location, param_name))
            continue
        for element in elements:
            if validator.is_valid(element):
                neutralized.add((location, param_name))
                break
            # A string like "44" sends like int 44, and frameworks coerce query text to numbers and booleans.
            if isinstance(element, str):
                coerced = coerce_wire_string(element, expected_types)
                if coerced is not None and numeric_wire_value_is_valid(coerced, validator.is_valid):
                    neutralized.add((location, param_name))
                    break
        # Nested lists and objects reach the server as repeated keys or their string representation.
        if any(sent_text_is_valid(text, validator.is_valid, expected_types) for text in sent_texts):
            neutralized.add((location, param_name))

    if not neutralized:
        return False
    phase_data = meta.phase.data
    # Valid values of other parameters do not make up for the one the coverage phase negated.
    if (
        isinstance(phase_data, CoveragePhaseData)
        and phase_data.parameter_location == location
        and phase_data.parameter in case.operation.query
        and (location, phase_data.parameter) not in neutralized
    ):
        return False
    mutations = phase_data.mutations
    if not mutations:
        # Without mutation records, any negative component outside the query still makes the request invalid.
        return all(
            component_location == location or not component.mode.is_negative
            for component_location, component in meta.components.items()
        )
    # Any other mutated parameter or location still makes the request invalid.
    return all((mutation.parameter_location, mutation.parameter) in neutralized for mutation in mutations)


def _wire_value_matches_parameter(parameter: OpenApiParameter, wire_value: str) -> bool:
    """Whether the text sent for `parameter` satisfies its original schema."""
    try:
        validator = parameter.get_validator()
    except Exception:
        # The validator rejects the schema, so validity is unknown and nothing is reported.
        return True
    return sent_text_is_valid(wire_value, validator.is_valid, parameter_types(parameter.validation_schema))


def _type_mutations_become_valid_after_serialization(case: Case) -> bool:
    """Whether every type mutation of a numeric path or query parameter still parses as that type once sent as text.

    E.g. a string `"5"`, a query object `{"5": "x"}` sent as `?param=5`, or a path `%2B1` decoded to `+1`.
    """
    meta = case.meta
    assert meta is not None

    phase_data = meta.phase.data
    if not isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)) or not phase_data.mutations:
        return False

    locations = set()
    for mutation in phase_data.mutations:
        location = mutation.parameter_location
        component = meta.components.get(location) if location is not None else None
        if (
            mutation.operator != OperatorKind.CHANGE_TYPE
            or location not in (ParameterLocation.PATH, ParameterLocation.QUERY)
            or component is None
            or not component.mode.is_negative
            or mutation.parameter is None
            or not _type_mutation_is_valid_on_wire(case, location, mutation)
        ):
            return False
        locations.add(location)

    # Other negative locations still need checking
    return not _has_other_negated_location(case, *locations)


def _type_mutation_is_valid_on_wire(case: Case, location: ParameterLocation, mutation: Mutation) -> bool:
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter

    case_container = case.get_container(location)
    parameter_set = case.operation.get_parameter_set(location)
    member = _query_object_member(mutation, parameter_set)
    if member is not None:
        return isinstance(case_container, Mapping) and _member_is_valid_on_wire(case_container, member)
    name = str(mutation.parameter)
    parameter = parameter_set.get(name)
    if not isinstance(case_container, Mapping) or name not in case_container:
        return False
    if not isinstance(parameter, OpenApiParameter):
        return False

    value = case_container[name]
    if isinstance(value, (str, int, float)):
        # `str` subclasses like already-encoded path values are rejected by the validator.
        wire_value = _path_text(parameter, value) if location == ParameterLocation.PATH else str(value)
        return _wire_value_matches_parameter(parameter, wire_value)
    if location == ParameterLocation.QUERY and isinstance(value, dict):
        # `urlencode(doseq=True)` sends each dict key as a value: `{"5": "x"}` becomes `?page_size=5`.
        return any(_wire_value_matches_parameter(parameter, str(key)) for key in value)
    return False


@dataclass
class QueryObjectMember:
    """A member of an object query parameter, which a mutation changed."""

    parameter: OpenApiParameter
    name: str
    schema: JsonSchema

    __slots__ = ("parameter", "name", "schema")


def _query_object_member(mutation: Mutation, container: OpenApiParameterSet) -> QueryObjectMember | None:
    # Mutations of a member are named after it, and their path starts at the parameter that holds it.
    if len(mutation.path) != 2:
        return None
    parameter_name, name = (str(step) for step in mutation.path)
    parameter = container.get(parameter_name)
    if parameter is None or parameter.definition.get("in") != "query":
        return None
    return QueryObjectMember(parameter=parameter, name=name, schema=_member_schemas(parameter).get(name, {}))


def _member_schemas(parameter: OpenApiParameter) -> dict[str, JsonSchema]:
    schema = parameter.validation_schema
    return property_schemas(resolve_ref_keeping_bundle(schema)) if isinstance(schema, dict) else {}


def sent_member_texts(parameter: OpenApiParameter, query: Mapping[str, object]) -> dict[str, object]:
    """Values sent for the declared members of an object query parameter, by member name, as its style writes them."""
    members = _member_schemas(parameter)
    definition = parameter.definition
    style = definition.get("style", "form")
    if style == "deepObject":
        sent = {name: query[f"{parameter.name}[{name}]"] for name in members if f"{parameter.name}[{name}]" in query}
    elif definition.get("explode", style == "form"):
        sent = {name: query[name] for name in members if name in query}
    else:
        items = str(query.get(parameter.name, "")).split(",")
        sent = {name: text for name, text in zip(items[::2], items[1::2], strict=False) if name in members}
    # Repeated names hold list values, and an empty list sends nothing.
    return {
        name: value[0] if isinstance(value, list) and len(value) == 1 else value
        for name, value in sent.items()
        if value != []
    }


def _nested_names(key: str, query: Mapping[str, object]) -> set[str]:
    prefix = f"{key}["
    return {name[len(prefix) :].split("]", 1)[0] for name in query if name.startswith(prefix)}


def _has_forbidden_member(schema: JsonSchemaObject, members: Mapping[str, JsonSchema], names: set[str]) -> bool:
    """Whether some name is not among the declared members of an object that allows no others."""
    return (
        schema.get("additionalProperties") is False
        and "patternProperties" not in schema
        and not names.issubset(members)
    )


def _nested_member_is_valid(
    parameter: OpenApiParameter, key: str, schema: JsonSchema, query: Mapping[str, object]
) -> bool:
    """Whether a server gets a valid value for an object member sent under `key`; `True` if that is unknown."""
    types = parameter_types(schema)
    if key in query:
        validator = try_make_validator(schema, parameter.adapter.jsonschema_validator_cls)
        text = str(to_wire_text(query[key]))
        return (
            validator is None
            or sent_text_is_valid(text, validator.is_valid, types)
            # An empty object or array is sent as an empty value
            or (text == "" and (validator.is_valid({}) or validator.is_valid([])))
        )
    if "array" in types:
        return True
    if "object" not in types:
        return False
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    members = property_schemas(resolved)
    names = _nested_names(key, query)
    if _has_forbidden_member(resolved, members, names):
        return False
    return names.issuperset(resolved.get("required", [])) and all(
        _nested_member_is_valid(parameter, f"{key}[{name}]", members[name], query) for name in names & members.keys()
    )


def _query_object_misses_required_member(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    """Whether a required or sent object query parameter reaches the wire without a required member or a valid nested one."""
    definition = parameter.definition
    schema = parameter.validation_schema
    # `content` parameters have no `schema` and are sent as one encoded value
    if (
        definition.get("in") != "query"
        or not isinstance(definition.get("schema"), dict)
        or not isinstance(schema, dict)
    ):
        return False
    required = resolve_ref_keeping_bundle(schema).get("required")
    if parameter_types(schema) != ["object"] or not isinstance(required, list):
        return False
    if definition.get("style", "form") == "form" and definition.get("explode", True):
        if not sends_members_as_query_parameters(definition):
            return False
        # Members are sent as top-level parameters, so an absent object reads the same as one without members
        is_sent = False
        member_keys = {name: name for name in required}
    else:
        member_keys = {name: f"{parameter.name}[{name}]" for name in required}
        is_sent = any(
            key.startswith(f"{parameter.name}[") or (key == parameter.name and query[key] not in ("", []))
            for key in query
        )
    if not (is_sent or parameter.is_required):
        return False
    # An object member is sent as one parameter per nested value, like `filter[a][x]`
    members = _member_schemas(parameter)
    required = [
        name
        for name in required
        if not (
            _nested_names(member_keys[name], query)
            and _nested_member_is_valid(parameter, member_keys[name], members.get(name, {}), query)
        )
    ]
    sent = sent_member_texts(parameter, query)
    return any(name not in sent for name in required)


def _is_negated_query_parameter(
    phase_data: CoveragePhaseData | FuzzingPhaseData | StatefulPhaseData | ExamplesPhaseData, name: str
) -> bool:
    if isinstance(phase_data, CoveragePhaseData):
        return phase_data.parameter_location == ParameterLocation.QUERY and phase_data.parameter == name
    # Mutations of an object member are named after it, and their path starts at the parameter that holds it.
    return isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)) and any(
        mutation.parameter_location == ParameterLocation.QUERY
        and name == (mutation.path[0] if mutation.path else mutation.parameter)
        for mutation in phase_data.mutations
    )


def _is_required_array_missing(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    types = parameter_types(parameter.validation_schema)
    return parameter.is_required and parameter.name not in query and "array" in types and "object" not in types


def _is_required_query_parameter_absent(
    parameter: OpenApiParameter, query: Mapping[str, object], container: OpenApiParameterSet
) -> bool:
    """Whether a required query parameter is not sent, and no valid value of it is sent as nothing."""
    if not parameter.is_required or parameter.name in query:
        return False
    # Undeclared names may be members of an object, which are sent without the name of the parameter.
    if any(name not in container for name in query):
        return False
    try:
        validator = parameter.get_validator()
    except Exception:
        return False
    return not validator.is_valid([]) and not validator.is_valid({})


def _has_top_level_type(schema: JsonSchema) -> bool:
    """Whether the schema tells how to read a text; under `anyOf` and alike, item and property schemas are unknown."""
    return "type" in resolve_ref_keeping_bundle(as_object_schema(schema))


def _query_parameter_reads_as_valid(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    """Whether a server gets a valid value for an array or object query parameter; `True` if that is unknown."""
    definition = parameter.definition
    schema = parameter.validation_schema
    try:
        is_valid = parameter.get_validator().is_valid
    except Exception:
        return True
    if definition.get("in") != "query":
        return True
    value = query.get(parameter.name)
    items = value if isinstance(value, list) else [value]
    texts = [str(to_wire_text(item)) for item in items if item is not None]
    if media_types.is_json_lenient(parameter.content_media_type):
        if not texts:
            return not parameter.is_required
        return any(is_valid(_parse_json_or_text(text)) for text in texts)
    if "content" in definition:
        return True
    if not _has_top_level_type(schema):
        # Declared members apply even without `type: object`, but text under the parameter's own name may be of any type.
        return bool(texts) or _query_object_members_read_as_valid(parameter, query)
    types = parameter_types(schema)
    if any(sent_text_is_valid(text, is_valid, types) for text in texts):
        return True
    if "object" in types and _query_object_members_read_as_valid(parameter, query):
        return True
    return "array" in types and _query_array_reads_as_valid(parameter, texts, is_valid)


def _query_array_reads_as_valid(
    parameter: OpenApiParameter, texts: list[str], is_valid: Callable[[object], bool]
) -> bool:
    if texts in ([], [""]) and (not parameter.is_required or is_valid([])):
        return True
    schema = parameter.validation_schema
    inner_separator = inner_array_separator(parameter.definition)
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    item_schema = schema_with_bundle(resolved.get("items", {}), resolved)
    if inner_separator is None and _allows_container_type(item_schema):
        # No style defines how arrays and objects are written inside an array.
        return True
    separator = array_separator(parameter.definition, ParameterLocation.QUERY)
    if separator is not None and len(texts) == 1:
        texts = texts[0].split(separator)
    texts = [_without_zero_fraction(text, item_schema) for text in texts]
    if _items_read_as_valid(parameter, texts, is_valid):
        return True
    if inner_separator is not None:
        return False
    validator = make_validator(item_schema, parameter.adapter.jsonschema_validator_cls)
    # Items of different types are read one by one, e.g. `1` and `null` in an array of nullable integers.
    types = parameter_types(item_schema)
    readings: list[object] = []
    for text in texts:
        if validator.is_valid(text):
            readings.append(text)
        elif reads_as_null(text, validator.is_valid):
            readings.append(None)
        elif (coerced := coerce_wire_string(text, types)) is not None:
            readings.append(coerced)
        else:
            return False
    return is_valid(readings)


def _without_zero_fraction(text: str, schema: JsonSchema) -> str:
    """Write a whole number like `1.0` as `1` for an integer schema, since many servers read it as an integer."""
    types = parameter_types(schema)
    if "integer" not in types or "number" in types or "string" in types:
        return text
    number = coerce_wire_string(text, ["number"])
    return str(int(number)) if isinstance(number, float) and number.is_integer() else text


def _query_object_members_read_as_valid(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    definition = parameter.definition
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    members = _member_schemas(parameter)
    style = definition.get("style", "form")
    if style == "deepObject":
        names = _nested_names(parameter.name, query)
    elif definition.get("explode", style == "form"):
        # Undeclared members are sent as top-level query parameters, which servers read like any other extra one.
        names = set()
    else:
        text = str(query.get(parameter.name) or "")
        parts = text.split(",") if text else []
        if len(parts) % 2:
            return False
        names = set(parts[::2])
    if _has_forbidden_member(schema, members, names):
        return False
    for name, value in sent_member_texts(parameter, query).items():
        member = members[name]
        if not _allows_container_type(member) and not _member_reads_as_valid(parameter, member, value):
            return False
    return True


def _member_reads_as_valid(parameter: OpenApiParameter, schema: JsonSchema, value: object) -> bool:
    """Whether a server gets a valid value for an object member sent as `value`; `True` if that is unknown."""
    validator = try_make_validator(schema, parameter.adapter.jsonschema_validator_cls)
    texts = [_without_zero_fraction(text, schema) for text in _query_texts(value)]
    # Servers may read any of the repeated values.
    return validator is None or any(
        sent_text_is_valid(text, validator.is_valid, parameter_types(schema)) for text in texts
    )


def _member_is_valid_on_wire(query: Mapping[str, object], member: QueryObjectMember) -> bool:
    """Whether the text sent for an object member satisfies the member schema."""
    sent = sent_member_texts(member.parameter, query)
    # A member that is not sent has no value to be invalid.
    return member.name not in sent or _member_reads_as_valid(member.parameter, member.schema, sent[member.name])


def _path_container_becomes_valid_after_serialization(case: Case) -> bool:
    """Whether path parameters, an array or object among them, read as valid from the URL, e.g. `"hello,world"`."""
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter

    meta = case.meta
    assert meta is not None

    if not meta.is_negative_at(ParameterLocation.PATH):
        return False

    # If other locations are also negative, the acceptance can't be attributed to the path round-trip.
    if _has_other_negated_location(case, ParameterLocation.PATH):
        return False

    container = case.path_parameters or {}
    operation_container = case.operation.path_parameters
    has_container = False
    for param_name, value in container.items():
        parameter = operation_container.get(param_name)
        if not isinstance(parameter, OpenApiParameter):
            continue
        if isinstance(value, str) and _allows_container_type(parameter.validation_schema):
            has_container = True
        if not _path_text_reads_as_valid(parameter, _decoded_path_text(value)):
            return False

    return has_container


def _path_text_reads_as_valid(parameter: OpenApiParameter, text: str) -> bool:
    """Whether a server reading `text`, sent for a path parameter in its declared style, gets a valid value."""
    definition = parameter.definition
    schema = parameter.validation_schema
    types = parameter_types(schema)
    try:
        is_valid = parameter.get_validator().is_valid
    except Exception:
        return True
    if media_types.is_json_lenient(parameter.content_media_type):
        return is_valid(_parse_json_or_text(text))
    style = definition.get("style", "simple")
    explode = definition.get("explode", False)
    prefix, separator = path_array_delimiters(definition)
    if text.startswith(prefix):
        unprefixed = text[len(prefix) :]
        if sent_text_is_valid(unprefixed, is_valid, types):
            return True
        if (
            "array" in types
            and separator is not None
            and _items_read_as_valid(parameter, unprefixed.split(separator), is_valid)
        ):
            return True
    if style == "matrix" and explode:
        # Members of an exploded object take the place of the parameter name.
        prefix = separator = ";"
    if "object" not in types or "schema" not in definition or separator is None or not text.startswith(prefix):
        return False
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    return is_valid(_object_from_text(text[len(prefix) :], resolved, explode=explode, separator=separator))


def _declares_type(schema: JsonSchema, name: str) -> bool:
    return isinstance(schema, dict) and declares_type(resolve_ref_in_own_bundle(schema), name)


def _url_sent_to_operation(response: Response, case: Case) -> ParseResult | None:
    """The URL the response came from, or `None` if it is not this case's operation, e.g. after a redirect."""
    request_url = urlparse(response.request.url)
    try:
        expected_path = _get_openapi_schema(case).get_full_path(prepare_path(case.path, case.path_parameters))
    except InvalidSchema:
        # Path parameters are missing, so the request could not have been sent to this operation.
        return None
    if request_url.path != expected_path:
        return None
    return request_url


def _sent_query_values(response: Response, case: Case) -> dict[str, list[str]] | None:
    """Parse the query sent, or `None` if the request did not go to this case's operation."""
    request_url = _url_sent_to_operation(response, case)
    if request_url is None:
        return None
    return parse_qs(request_url.query, keep_blank_values=True)


def _query_as_sent(
    response: Response,
    case: Case,
    query: Mapping[str, object],
    container_schema: dict[str, Any],
) -> dict[str, object] | None:
    """Replace generated query values with the sent text wherever the server reads that text as is."""
    sent_values = _sent_query_values(response, case)
    if sent_values is None:
        return None
    properties = property_schemas(container_schema)
    required: list[str] = container_schema.get("required", [])
    sent: dict[str, object] = {}
    # Iterating the generated query skips keys added outside of generation, e.g. query-based auth.
    for name, value in query.items():
        # Values like `[]` or `None` are not sent at all.
        if name not in sent_values:
            continue
        texts = sent_values[name]
        if name not in properties:
            # Undeclared names, e.g. `deepObject` members, are read as the text sent.
            sent[name] = texts[0] if len(texts) == 1 else texts
            continue
        # Other types keep their generated value, as the server parses the text back into it.
        schema = properties[name]
        is_string = _declares_type(schema, "string") or parameter_types(schema) == ["string"]
        # Frameworks read a blank non-string value as an absent one, which an optional parameter allows.
        if texts == [""] and not is_string and name not in required:
            continue
        if texts == [""] or is_string:
            sent[name] = texts[0] if len(texts) == 1 else texts
        elif len(texts) == 1 and _declares_type(schema, "boolean"):
            sent[name] = string_to_boolean(texts[0])
        else:
            sent[name] = value
    validator_cls = _get_openapi_schema(case).adapter.jsonschema_validator_cls
    querystring = next(
        (parameter.name for parameter in case.operation.query if parameter.definition.get("in") == "querystring"), None
    )
    if querystring is not None:
        # The whole query is the one `querystring` parameter, read as a form.
        form = properties.get(querystring)
        bundle = container_schema.get(BUNDLE_STORAGE_KEY)
        inner = resolve_bundled_ref(form, bundle).get("properties", {}) if isinstance(form, dict) else {}
        return {querystring: _merge_bracketed_names(sent, inner, validator_cls, container_schema)}
    return _merge_bracketed_names(sent, properties, validator_cls, container_schema)


def _merge_bracketed_names(
    values: dict[str, object],
    properties: Mapping[str, JsonSchema],
    validator_cls: type[jsonschema_rs.Validator],
    root_schema: JsonSchema,
) -> dict[str, object]:
    """Read `name[key]` back into the object property `name`, as `deepObject` sends each member under such a name."""
    merged: dict[str, object] = {}
    for wire_name, value in values.items():
        member = _deep_object_member(wire_name, properties)
        if member is not None:
            name, key = member
            members = merged.setdefault(name, {})
            if isinstance(members, dict):
                if isinstance(value, list):
                    # Servers read one of the repeated values.
                    validator = make_validator(schema_with_bundle(properties[name], root_schema), validator_cls)
                    # A value valid alone goes first: `anyOf` reports a bad member at the object, not at the member.
                    fitting = [item for item in value if validator.is_valid({key: item})] or [
                        item for item in value if not _has_errors_at(validator, {key: item}, key)
                    ]
                    value = fitting[0] if fitting else value
                members[key] = value
                continue
        merged[wire_name] = value
    return merged


def _deep_object_member(wire_name: str, properties: Mapping[str, JsonSchema]) -> tuple[str, str] | None:
    """The declared object property and member key that a `deepObject` name like `name[key]` is sent under."""
    name, bracket, rest = wire_name.partition("[")
    if bracket and rest.endswith("]") and wire_name not in properties and name in properties:
        return name, rest[:-1]
    return None


def _headers_as_read(headers: Mapping[str, object], operation: APIOperation) -> dict[str, object]:
    """Headers as the application reads them: names ignore case, spaces and tabs around each value are dropped."""
    return {
        name: value.strip(" \t") if isinstance(value, str) else value
        for name, value in with_declared_header_names(headers, operation).items()
    }


def _decoded_path_text(value: object) -> str:
    # Only text is stored percent-encoded, and `unquote` keeps `str` subclasses, which the validator rejects.
    return unquote(str(value)) if isinstance(value, str) else to_wire_text(value)


def _path_text(parameter: OpenApiParameter, value: object) -> str:
    """A path value as the server reads it, without the text its style puts in front."""
    prefix, _ = path_array_delimiters(parameter.definition)
    return _decoded_path_text(value).removeprefix(prefix)


def _path_values_as_read(values: Mapping[str, object], container: OpenApiParameterSet) -> dict[str, object]:
    """Path values as the text a server reads, or as a boolean where the schema allows it."""
    read = dict(values)
    for name, value in values.items():
        parameter = container.get(name)
        if parameter is not None and (isinstance(value, str) or not parameter.is_valid(value)):
            read[name] = _boolean_from_wire_text(
                _path_text(parameter, value),
                parameter.validation_schema,
                parameter.adapter.jsonschema_validator_cls,
            )
    return read


def _non_body_negative_values_match_schema(response: Response, case: Case) -> bool:
    """Whether every negative non-body value still matches its original schema."""
    meta = case.meta
    assert meta is not None

    # If body is also negative, this guard does not apply.
    if meta.is_negative_at(ParameterLocation.BODY):
        return False

    has_negative = False

    for location in NAMED_PARAMETER_LOCATIONS:
        if not meta.is_negative_at(location):
            continue

        value = case.get_container(location)
        if not isinstance(value, Mapping):
            continue

        has_negative = True
        container = case.operation.get_parameter_set(location)
        if not container:
            continue
        if location == ParameterLocation.QUERY:
            sent = _query_as_sent(response, case, value, container.schema)
            if sent is not None:
                value = sent
        v = dict(value) if location == ParameterLocation.HEADER else value
        if isinstance(v, dict):
            v = plain_str_values(v)
        if location == ParameterLocation.HEADER:
            v = _headers_as_read(v, case.operation)
        try:
            if location == ParameterLocation.PATH:
                v = _path_values_as_read(v, container)
            if not container.get_strict_validator().is_valid(v):
                # At least one parameter is invalid
                return False
        except Exception:
            # The validator rejects the schema (e.g. `{,3}`), so validity is unknown; skip this location
            continue

    return has_negative


def _negative_body_replaced_by_caller(ctx: CheckContext, case: Case) -> bool:
    """Whether the caller sent its own body, so the only invalid part of the case never reached the server."""
    transport_kwargs = ctx.internals.transport_kwargs
    if not transport_kwargs or not replaces_body(transport_kwargs):
        return False
    meta = case.meta
    assert meta is not None
    return not any(
        component.mode.is_negative
        for location, component in meta.components.items()
        if location != ParameterLocation.BODY
    )


@schemathesis.check
def negative_data_rejection(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    return case.operation.schema.evaluate_negative_data(ctx, response, case)


@skips_request_shape_probes
@requires_case_meta
def _openapi_negative_data_rejection(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    meta = case.meta
    assert meta is not None

    config = ctx.config.negative_data_rejection

    if (
        meta.generation.mode.is_negative
        # A link value is data the API produced or the user wrote, not a deliberate violation.
        and not meta.is_negative_only_through_links()
        and not case.operation.schema.is_response_status_expected(response, config.expected_statuses or [])
        and not has_only_additional_properties_in_non_body_parameters(case)
        and not _body_negation_becomes_valid_after_serialization(response, case)
        and not _body_negation_is_only_forbidden_property(case)
        and not _query_negation_becomes_valid_after_serialization(response, case)
        and not _type_mutations_become_valid_after_serialization(case)
        and not _path_container_becomes_valid_after_serialization(case)
        and not _non_body_negative_values_match_schema(response, case)
        and not _negative_body_replaced_by_caller(ctx, case)
    ):
        extra_info = ""
        phase = meta.phase
        if phase.data.description:
            parts: list[str] = []
            # Special case: CoveragePhaseData descriptions for "Missing" scenarios are already complete
            if isinstance(phase.data, CoveragePhaseData) and phase.data.scenario in (
                CoverageScenario.MISSING_PARAMETER,
                CoverageScenario.OBJECT_MISSING_REQUIRED_PROPERTY,
            ):
                extra_info = f"\nInvalid component: {phase.data.description}"
            else:
                # "parameter `name` in location - description"; a body omits the name, which is its media type
                location = phase.data.parameter_location
                if phase.data.parameter:
                    names = [phase.data.parameter]
                elif location is None:
                    # Each rendered line shows its own location, so a flat list of names would mislead.
                    names = []
                else:
                    names = list(dict.fromkeys(m.parameter for m in phase.data.mutations if m.parameter))
                if location != ParameterLocation.BODY and names:
                    label = "parameter" if len(names) == 1 else "parameters"
                    parts.append(f"{label} " + ", ".join(f"`{name}`" for name in names))
                if location:
                    parts.append(f"in {location.name.lower()}")
                if len(phase.data.mutations) > 1:
                    # Render each mutation on its own indented bullet under the header.
                    header = " ".join(parts)
                    body = "\n".join(f"  - {line}" for line in render_mutations(phase.data.mutations))
                    extra_info = f"\nInvalid component: {header}\n{body}" if header else f"\nInvalid component:\n{body}"
                else:
                    # Lowercase first letter of description for consistency
                    description = phase.data.description[0].lower() + phase.data.description[1:]
                    parts.append(f"- {description}" if parts else description)
                    extra_info = "\nInvalid component: " + " ".join(parts)
        extra_info += _accepted_negative_data_hint(case) or ""
        raise AcceptedNegativeData(
            operation=case.operation.label,
            message=f"Invalid data should have been rejected\nExpected: {', '.join(config.expected_statuses)}{extra_info}",
            status_code=response.status_code,
            expected_statuses=config.expected_statuses,
        )
    return None


def _collect_declared_properties(
    schema: JsonSchema, bundle: dict[str, JsonSchema], visited: set[str]
) -> tuple[set[str], bool]:
    """Property names declared anywhere in the schema, plus whether extras are already forbidden."""
    if not isinstance(schema, dict):
        return set(), False
    reference = schema.get("$ref")
    if isinstance(reference, str):
        target = resolve_bundled_ref(schema, bundle)
        if reference in visited or target is schema:
            return set(), False
        return _collect_declared_properties(target, bundle, visited | {reference})
    properties = schema.get("properties")
    declared = set(properties) if isinstance(properties, dict) else set()
    forbids_extras = schema.get("additionalProperties") is False
    for branch in iter_branches(schema, ("allOf", "anyOf", "oneOf")):
        branch_declared, branch_forbids = _collect_declared_properties(branch, bundle, visited)
        declared |= branch_declared
        forbids_extras = forbids_extras or branch_forbids
    return declared, forbids_extras


def _blamed_body_properties(case: Case, response: Response) -> set[str]:
    """Top-level body property names the server's own error message pinned the rejection on."""
    from schemathesis.core.error_feedback.collector import parse_observations

    names: set[str] = set()
    for observation in parse_observations(operation=case.operation, case=case, response=response):
        path = observation.parameter_path
        if observation.location is ParameterLocation.BODY and path and isinstance(path[0], str):
            names.add(path[0])
    return names


def _contains_nul(value: object) -> bool:
    """Whether any string key or value in a JSON-shaped value holds a NUL character."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _declared_body_properties(alternative: OpenApiBody) -> tuple[set[str], bool] | None:
    """Top-level property names the body schema declares, plus whether extras are already forbidden."""
    raw = alternative.raw_schema
    if not isinstance(raw, dict):
        return None
    return _collect_declared_properties(raw, raw.get(BUNDLE_STORAGE_KEY) or {}, set())


def _body_is_valid(case: Case, alternative: OpenApiBody, body: dict[str, Any]) -> bool:
    """Whether `body` matches the request body schema; `False` when that is unknown."""
    # `format: binary` fields hold raw bytes the JSON Schema validator cannot accept.
    if contains_binary(body):
        return False
    validator_cls = _get_openapi_schema(case).adapter.jsonschema_validator_cls
    validator = try_make_validator(alternative.optimized_schema, validator_cls)
    return validator is not None and validator.is_valid(body)


def _additional_properties_hint(case: Case, response: Response) -> str | None:
    """Return a hint if extra body properties are the likely cause of server rejection."""
    if not isinstance(case.body, dict):
        return None

    alternative = case.operation.get_body_for_media_type(case.media_type)
    if alternative is None:
        return None
    collected = _declared_body_properties(alternative)
    if collected is None:
        return None
    declared, forbids_extras = collected
    if forbids_extras:
        return None

    extra = set(case.body.keys()) - declared
    if not extra:
        return None
    # Many servers reject any string with a NUL character, so the extras are not the only plausible cause.
    if _contains_nul(case.body):
        return None

    # Without a readable schema there is no telling whether the declared properties alone are valid.
    if not _body_is_valid(case, alternative, {k: v for k, v in case.body.items() if k not in extra}):
        return None

    # The server named a declared field and none of the extras, so the extras did not cause the rejection.
    blamed = _blamed_body_properties(case, response)
    if blamed & declared and not blamed & extra:
        return None

    count = len(extra)
    examples = ", ".join(f"`{k}`" for k in sorted(extra)[:3])
    if count > 3:
        examples += f" and {count - 3} more"
    noun = "property" if count == 1 else "properties"
    return (
        f"\nHint: The request body contains {count} additional {noun} not defined in the schema "
        f"({examples}). The server appears to reject properties the schema allows. "
        "Declare `additionalProperties: false` if extras are not accepted, or make the server ignore unknown fields."
    )


# Strings that lax parsers read as a number of the declared type.
NUMERIC_STRING_PATTERNS = {"integer": re.compile(r"-?[0-9]+"), "number": re.compile(r"-?[0-9]+(\.[0-9]+)?")}


def _converts_to_declared_type(value: object, declared_types: set[str]) -> bool:
    """Whether a type-converting parser reads `value` as one of the declared numeric types."""
    if isinstance(value, bool):
        return bool(declared_types & {"integer", "number"})
    if isinstance(value, str):
        return any(
            type_name in declared_types and NUMERIC_STRING_PATTERNS[type_name].fullmatch(value)
            for type_name in ("integer", "number")
        )
    return False


def _declared_type_at(alternative: OpenApiBody, location: str) -> tuple[list[str], str] | None:
    """Body path and declared `type` for a schema location made of nested `properties`, e.g. `/properties/price/type`."""
    segments = location.split("/")[1:]
    if len(segments) < 3 or segments[-1] != "type" or any(segment != "properties" for segment in segments[:-1:2]):
        return None
    schema: object = alternative.raw_schema
    bundle = schema.get(BUNDLE_STORAGE_KEY) if isinstance(schema, dict) else None
    path = segments[1:-1:2]
    for name in path:
        properties = resolve_bundled_ref(schema, bundle).get("properties") if isinstance(schema, dict) else None
        schema = properties.get(name) if isinstance(properties, dict) else None
    declared = resolve_bundled_ref(schema, bundle).get("type") if isinstance(schema, dict) else None
    if isinstance(declared, list):
        declared = " | ".join(map(str, declared))
    return (path, declared) if isinstance(declared, str) else None


def _ignored_extra_properties_hint(case: Case, alternative: OpenApiBody, body: dict[str, Any]) -> str | None:
    collected = _declared_body_properties(alternative)
    extra = set(body) - collected[0] if collected else set()
    if not extra or not _body_is_valid(case, alternative, {k: v for k, v in body.items() if k not in extra}):
        return None
    return (
        "\nHint: The server accepted properties the schema forbids. "
        "If it ignores unknown properties on purpose, stop sending them:\n"
        "    [generation]\n"
        "    allow-extra-parameters = false"
    )


def _type_conversion_hint(case: Case, value: object, declared: str) -> str:
    return (
        f"\nHint: The server accepted `{json.dumps(value)}` "
        f"where the schema declares `{declared}`, "
        "so it appears to convert types instead of rejecting them. "
        "Turn off lax type conversion in the server, or allow it for this operation:\n"
        "    [[operations]]\n"
        f"    include-name = {json.dumps(case.operation.label)}\n"
        "    checks.negative_data_rejection.enabled = false"
    )


def _accepted_negative_data_hint(case: Case) -> str | None:
    """Return a hint naming the config remedy when the accepted body looks like lenient parsing."""
    meta = case.meta
    assert meta is not None
    body = case.body
    if not isinstance(body, dict) or _has_other_negated_location(case, ParameterLocation.BODY):
        return None
    alternative = case.operation.get_body_for_media_type(case.media_type)
    if alternative is None:
        return None
    data = meta.phase.data
    if isinstance(data, CoveragePhaseData):
        if data.scenario == CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES:
            return _ignored_extra_properties_hint(case, alternative, body)
        declared = _declared_type_at(alternative, data.location or "")
        if data.scenario != CoverageScenario.INCORRECT_TYPE or declared is None:
            return None
        path, declared_type = declared
        value = resolve_path(body, path)
        if not _converts_to_declared_type(value, set(declared_type.split(" | "))):
            return None
        return _type_conversion_hint(case, value, declared_type)
    mutations = data.mutations
    if not mutations or any(mutation.parameter_location != ParameterLocation.BODY for mutation in mutations):
        return None
    if all(
        mutation.operator == OperatorKind.NEGATE_CONSTRAINTS and "additionalProperties" in mutation.keywords
        for mutation in mutations
    ):
        return _ignored_extra_properties_hint(case, alternative, body)
    for mutation in mutations:
        if (
            mutation.operator != OperatorKind.CHANGE_TYPE
            or not isinstance(mutation.original_value, str)
            or not _converts_to_declared_type(
                resolve_path(body, mutation.path), set(mutation.original_value.split(" | "))
            )
        ):
            return None
    first = mutations[0]
    return _type_conversion_hint(case, resolve_path(body, first.path), str(first.original_value))


# Statuses a credential-granting operation may return for a well-formed request with credentials that do not exist.
CREDENTIAL_REJECTION_STATUSES = frozenset({400, 422})


def _token_urls(operation: APIOperation) -> Iterator[str]:
    for definition in operation.schema.security.security_definitions.values():
        # Swagger 2.0 puts `tokenUrl` on the scheme; Open API 3 nests it under each flow.
        token_url = definition.get("tokenUrl")
        if isinstance(token_url, str):
            yield token_url
        flows = definition.get("flows")
        if isinstance(flows, Mapping):
            for flow in flows.values():
                token_url = flow.get("tokenUrl") if isinstance(flow, Mapping) else None
                if isinstance(token_url, str):
                    yield token_url
    for scheme in operation.schema.config.auth.dynamic.schemes.values():
        yield scheme.path


def _grants_credentials(operation: APIOperation) -> bool:
    """Whether this operation issues credentials, per the schema's own `tokenUrl` or a configured dynamic-auth path."""
    for token_url in _token_urls(operation):
        path = urlparse(token_url).path
        # An empty token URL yields no path, which would otherwise normalize to "/" and match a root operation.
        if not path:
            continue
        if not path.startswith("/"):
            path = f"/{path}"
        # `operation.path` does not include `basePath`, so a prefixed token URL matches on a segment boundary.
        if path == operation.path or path.endswith(f"/{operation.path.lstrip('/')}"):
            return True
    return False


@schemathesis.check
def positive_data_acceptance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    return case.operation.schema.evaluate_positive_data(ctx, response, case)


@skips_request_shape_probes
@requires_case_meta
def _openapi_positive_data_acceptance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    meta = case.meta
    assert meta is not None

    config = ctx.config.positive_data_acceptance

    if meta.generation.mode.is_positive and not case.operation.schema.is_response_status_expected(
        response, config.expected_statuses or []
    ):
        # A schema promises which requests are well formed, not which credentials exist.
        if response.status_code in CREDENTIAL_REJECTION_STATUSES and _grants_credentials(case.operation):
            return None
        if dispatch_classify_call_outcome(case.operation.schema, case, response) in (
            CallOutcome.UNREACHABLE,
            CallOutcome.CONFLICT,
        ):
            return None
        # The generated value never reaches the server, which reads an empty form instead.
        if _is_unnamed_form_body(case):
            return None
        if _has_misread_array(case) or _has_form_array_misread_by_splitting(response, case):
            return None
        message = f"Valid data should have been accepted\nExpected: {', '.join(config.expected_statuses)}"
        hint = _additional_properties_hint(case, response)
        if hint:
            message += hint
        raise RejectedPositiveData(
            operation=case.operation.label,
            message=message,
            status_code=response.status_code,
            allowed_statuses=config.expected_statuses,
        )
    return None


@schemathesis.check
@requires_openapi_schema
def missing_required_header(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    meta = case.meta
    if meta is None:
        return None
    data = meta.phase.data
    if not isinstance(data, CoveragePhaseData) or is_request_shape_probe(case):
        return None
    if (
        data.parameter
        and data.parameter_location == ParameterLocation.HEADER
        and data.scenario == CoverageScenario.MISSING_PARAMETER
    ):
        # A hook can set the header again before the request is sent.
        if has_header(response.request.headers, data.parameter):
            return None
        if data.parameter.lower() == "authorization":
            expected_statuses = frozenset({401})
            is_expected = response.status_code in expected_statuses
        else:
            config = ctx.config.missing_required_header
            expected_statuses = expand_status_codes(config.expected_statuses or [])
            is_expected = case.operation.schema.is_response_status_expected(response, config.expected_statuses or [])
        if not is_expected:
            # A drawn identifier rarely exists, so the server can reject the request before reading headers.
            if response.status_code == 404 and _targets_generated_resource(ctx, case.operation):
                return None
            sorted_statuses = sorted(expected_statuses)
            allowed = ", ".join(map(str, sorted_statuses))
            raise MissingHeaderNotRejected(
                operation=f"{case.method} {case.path}",
                header_name=data.parameter,
                status_code=response.status_code,
                expected_statuses=sorted_statuses,
                message=f"Got {response.status_code} when missing required '{data.parameter}' header, expected {allowed}",
            )
    return None


def _targets_generated_resource(ctx: CheckContext, operation: APIOperation) -> bool:
    """Whether the resource this request targets was drawn rather than provided by the user."""
    if "{" not in operation.path:
        return False
    pinned = ctx.internals.override.path_parameters if ctx.internals.override is not None else {}
    return any(
        parameter.name not in pinned
        for parameter in operation.iter_parameters()
        if parameter.location == ParameterLocation.PATH
    )


@schemathesis.check
@requires_openapi_schema
@requires_case_meta
def unsupported_method(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    meta = case.meta
    assert meta is not None
    if not isinstance(meta.phase.data, CoveragePhaseData) or response.request.method == "OPTIONS":
        return None
    data = meta.phase.data
    if data.scenario == CoverageScenario.UNSPECIFIED_HTTP_METHOD:
        if response.status_code != 405:
            # Drawn path ids rarely exist, and routing returns 404 before method dispatch can return 405.
            if response.status_code == 404 and _targets_generated_resource(ctx, case.operation):
                return None
            from schemathesis.specs.openapi.adapter.security import declares_security

            # Most frameworks authenticate before method dispatch, so protected operations return 401/403 instead.
            if response.status_code in AUTH_REJECTION_STATUSES and declares_security(case.operation):
                return None
            # Rate limiters usually run as middleware ahead of routing and throttle every method alike.
            if response.status_code == 429:
                return None
            # Routers that check path parameters after routing hand the request to the sibling, which rejects it.
            if 400 <= response.status_code < 500 and sibling_template_declares(
                case.operation, case.formatted_path, case.method
            ):
                return None
            raise UnsupportedMethodResponse(
                operation=case.operation.label,
                method=cast(str, response.request.method),
                status_code=response.status_code,
                failure_reason="wrong_status",
                message=f"Unsupported method {response.request.method} returned {response.status_code}, expected 405 Method Not Allowed\n\nReturn 405 for methods not listed in the OpenAPI spec",
            )

        allow_header = response.headers.get("allow")
        if not allow_header:
            raise UnsupportedMethodResponse(
                operation=case.operation.label,
                method=cast(str, response.request.method),
                status_code=response.status_code,
                allow_header_present=False,
                failure_reason="missing_allow_header",
                message=f"{response.request.method} returned 405 without required `Allow` header\n\nAdd `Allow` header listing supported methods (required by RFC 9110)",
            )
    return None


# `HEAD` and `OPTIONS` are commonly handled by the HTTP framework rather than declared in the schema.
IMPLICIT_METHODS = frozenset({"head", "options"})


@schemathesis.check
@requires_openapi_schema
def allow_header_conformance(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    if response.request.method != "OPTIONS":
        return None
    advertised = _advertised_methods(response)
    if not advertised:
        return None
    allow_header = ", ".join(response.headers["allow"])
    declared = {method.lower() for method in case.operation.schema[case.operation.path]}
    # Templated paths matching the same URL may add methods, but a router that prefers the exact path need not list them.
    routed = declared | declared_methods(case.operation, case.formatted_path)
    # A 405 means `OPTIONS` itself is unsupported, and routers then list only the methods of the first matching route.
    missing = [] if response.status_code == 405 else sorted(declared - advertised - IMPLICIT_METHODS)
    undocumented = sorted(advertised - routed - IMPLICIT_METHODS)
    if not missing and not undocumented:
        return None
    parts = []
    if missing:
        parts.append(f"Missing documented methods: {', '.join(method.upper() for method in missing)}")
    if undocumented:
        parts.append(f"Undocumented methods advertised: {', '.join(method.upper() for method in undocumented)}")
    raise AllowHeaderMismatch(
        operation=case.operation.label,
        allow_header=allow_header,
        missing_methods=[method.upper() for method in missing],
        undocumented_methods=[method.upper() for method in undocumented],
        message=f"`Allow: {allow_header}` does not match the schema. {'. '.join(parts)}\n\nList exactly the methods this resource supports in `Allow`",
    )


def _advertised_methods(response: Response) -> set[str]:
    values = response.headers.get("allow", [])
    return {method.strip().lower() for value in values for method in value.split(",") if method.strip()}


def has_only_additional_properties_in_non_body_parameters(case: Case) -> bool:
    # Whether the only negation is extra query, header or cookie properties, which apps often ignore for compatibility
    from schemathesis.specs.openapi.schemas import OpenApiSchema

    meta = case.meta
    if meta is None or not isinstance(case.operation.schema, OpenApiSchema):
        # Ignore manually created cases
        return False
    # Component modes turn negative on any negation attempt, even one that fell back to positive; mutations are exact.
    phase_data = meta.phase.data
    if isinstance(phase_data, FuzzingPhaseData) and phase_data.mutations:
        targeted = {phase_data.parameter_location, *(mutation.parameter_location for mutation in phase_data.mutations)}
        if ParameterLocation.BODY in targeted or ParameterLocation.PATH in targeted:
            return False
    elif meta.is_negative_at(ParameterLocation.BODY) or meta.is_negative_at(ParameterLocation.PATH):
        # Body or path negations always imply other negations
        return False
    validator_cls = case.operation.schema.adapter.jsonschema_validator_cls
    for location in (ParameterLocation.QUERY, ParameterLocation.HEADER, ParameterLocation.COOKIE):
        meta_for_location = meta.components.get(location)
        value = case.get_container(location)
        if isinstance(value, Mapping) and location == ParameterLocation.HEADER:
            value = _headers_as_read(value, case.operation)
        if isinstance(value, Mapping) and meta_for_location is not None and meta_for_location.mode.is_negative:
            container = case.operation.get_parameter_set(location)
            schema = container.schema
            properties = property_schemas(schema)

            if _has_serialization_sensitive_types(properties, container):
                # No header or cookie value reads as absent, while an empty query array or object is sent as nothing.
                if location != ParameterLocation.QUERY and any(
                    parameter.is_required
                    and not (
                        has_header(value, parameter.name)
                        if location == ParameterLocation.HEADER
                        else parameter.name in value
                    )
                    for parameter in container
                ):
                    return False
                if location != ParameterLocation.QUERY and any(
                    not _sent_text_reads_as_valid(parameter, text)
                    for parameter in container
                    if _allows_container_type(properties.get(parameter.name, {}))
                    and isinstance(text := _sent_value(value, parameter.name, location), str)
                ):
                    return False
                if any(_query_object_misses_required_member(parameter, value) for parameter in container):
                    return False
                if location == ParameterLocation.QUERY and any(
                    _is_required_query_parameter_absent(parameter, value, container) for parameter in container
                ):
                    return False
                # Joined text is ambiguous when items hold the separator, so only negated parameters are read back.
                if location == ParameterLocation.QUERY and any(
                    not _query_parameter_reads_as_valid(parameter, value)
                    for parameter in container
                    if _allows_container_type(properties.get(parameter.name, {}))
                    and (
                        _is_negated_query_parameter(phase_data, parameter.name)
                        or _is_required_array_missing(parameter, value)
                    )
                ):
                    return False
                # Wire-serialized arrays and objects can't be re-validated, so only mutation metadata can tell.
                if isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)) and any(
                    _negates_declared_parameter(mutation, location, properties, container)
                    for mutation in phase_data.mutations
                ):
                    return False
                # Coverage negates one parameter at a time; a scalar one reaches the wire as generated.
                if (
                    isinstance(phase_data, CoveragePhaseData)
                    and phase_data.parameter_location == location
                    and phase_data.parameter is not None
                    and phase_data.parameter in container
                    and not _allows_container_type(properties.get(phase_data.parameter, {}))
                ):
                    return False
                continue

            try:
                value_without_additional_properties = _declared_values(value, container, properties, validator_cls)
                # Nulls and numbers are sent as text, but in a mutated parameter that text may be a negated string.
                if isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)):
                    mutated = {
                        mutation.parameter
                        for mutation in phase_data.mutations
                        if mutation.parameter_location == location
                    }
                else:
                    mutated = {phase_data.parameter} if phase_data.parameter_location == location else set()
                for name, item in value_without_additional_properties.items():
                    if name in mutated or not isinstance(item, str):
                        continue
                    parameter_schema = properties.get(name, {})
                    is_valid_value = make_validator(parameter_schema, validator_cls).is_valid
                    if isinstance(phase_data, (FuzzingPhaseData, StatefulPhaseData)) and reads_as_null(
                        item, is_valid_value
                    ):
                        value_without_additional_properties[name] = None
                    elif not is_valid_value(item):
                        number = coerce_wire_string(item, parameter_types(parameter_schema))
                        if number is not None:
                            value_without_additional_properties[name] = number
                is_valid = make_validator(schema, validator_cls).is_valid(value_without_additional_properties)
            except Exception:
                # A pattern valid in Python but not in ECMA 262 leaves validity unknown; skip this location
                continue
            if not is_valid:
                # Other types of negation found
                return False
    # Only additional properties are added
    return True


def _negates_declared_parameter(
    mutation: Mutation,
    location: ParameterLocation,
    properties: Mapping[str, JsonSchema],
    container: OpenApiParameterSet,
) -> bool:
    """Whether `mutation` invalidates a declared parameter in a way that survives wire serialization."""
    if mutation.parameter_location != location or mutation.parameter is None:
        return False
    if mutation.keywords == ("additionalProperties",):
        parameter = container.get(mutation.parameter)
        # Undeclared members are sent as top-level query parameters, which servers read like any other extra one
        if parameter is not None and sends_members_as_query_parameters(parameter.definition):
            return False
    member = _query_object_member(mutation, container)
    schema = member.schema if member is not None else properties.get(mutation.parameter, {})
    if not _allows_container_type(schema):
        return True
    # Other types arrive as a string that reads as a one-element array, and an empty value is sent as no value.
    return mutation.operator != OperatorKind.CHANGE_TYPE and "required" not in mutation.keywords


def _sent_value(container: Mapping[str, object], name: str, location: ParameterLocation) -> object:
    if location == ParameterLocation.HEADER:
        return find_header(container.items(), name)
    return container.get(name)


def parameter_reads_as_valid(parameter: OpenApiParameter, container: Mapping[str, object]) -> bool:
    """Whether servers read what is sent for a parameter as a valid value; `False` if that is unknown or disputed."""
    schema = parameter.validation_schema
    if "content" in parameter.definition:
        return False
    try:
        is_valid = parameter.get_validator().is_valid
    except Exception:
        return False
    if parameter.location == ParameterLocation.QUERY:
        return _query_reads_as_valid(parameter, container, is_valid)
    text = str(_sent_value(container, parameter.name, parameter.location))
    if parameter.location == ParameterLocation.PATH:
        text = unquote(text)
        if is_valid(None) and not is_valid(text):
            # Not every server reads a null from a path.
            return False
    if not _has_top_level_type(schema):
        # The item and property schemas are unknown, so only the text as a whole tells.
        return sent_text_is_valid(text, is_valid, parameter_types(schema))
    if parameter.location == ParameterLocation.PATH:
        return _path_text_reads_as_valid(parameter, text)
    # Servers read a blank array as no items or as one blank item.
    if not text and "array" in parameter_types(schema) and not is_valid([""]):
        return False
    return _sent_text_reads_as_valid(parameter, text)


def _query_reads_as_valid(
    parameter: OpenApiParameter, query: Mapping[str, object], is_valid: Callable[[object], bool]
) -> bool:
    definition = parameter.definition
    schema = parameter.validation_schema
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    types = parameter_types(schema)
    sends_members_apart = sends_members_as_query_parameters(definition)
    texts = _query_texts(query.get(parameter.name, []))
    if not _has_top_level_type(schema):
        return any(sent_text_is_valid(text, is_valid, types) for text in texts)
    if not texts and "object" in types:
        if sends_members_apart:
            # Other names belong to other parameters, unless the object is a map of them.
            if isinstance(resolved.get("additionalProperties"), dict):
                return False
            members = sent_member_texts(parameter, query)
        else:
            prefix = f"{parameter.name}["
            members = {key[len(prefix) : -1]: value for key, value in query.items() if key.startswith(prefix)}
        pairs = [[name, text] for name, value in members.items() for text in _query_texts(value)]
        if pairs:
            return "][" not in "".join(members) and is_valid(_object_from_pairs(pairs, resolved))
    if not texts:
        return not parameter.is_required
    if any(sent_text_is_valid(text, is_valid, types) for text in texts):
        return True
    separator = array_separator(definition, ParameterLocation.QUERY)
    if "array" in types:
        items = texts[0].split(separator) if separator is not None and len(texts) == 1 else texts
        # Servers read a blank text as no items or as one blank item.
        if (texts != [""] or is_valid([])) and _items_read_as_valid(parameter, items, is_valid):
            return True
    if "object" not in types or sends_members_apart:
        return False
    parsed = _object_from_text(texts[0], resolved, explode=False, separator=separator or ",")
    return parsed is not None and is_valid(parsed)


def _query_texts(value: object) -> list[str]:
    return [str(to_wire_text(item)) for item in (value if isinstance(value, list) else [value])]


def _sent_text_reads_as_valid(parameter: OpenApiParameter, text: str) -> bool:
    """Whether a server splitting `text`, sent for a header or cookie that allows arrays or objects, gets a valid value."""
    # Serialized values keep their wire form alongside the text; the validator takes only plain strings.
    text = str(text)
    schema = parameter.validation_schema
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    types = parameter_types(schema)
    try:
        is_valid = parameter.get_validator().is_valid
    except Exception:
        return True
    if media_types.is_json_lenient(parameter.content_media_type):
        return is_valid(_parse_json_or_text(text))
    if not _has_top_level_type(schema) or sent_text_is_valid(text, is_valid, types):
        return True
    style = parameter.definition.get("style", "form" if parameter.location == ParameterLocation.COOKIE else "simple")
    explode = parameter.definition.get("explode", style == "form")
    separator = array_separator(parameter.definition, parameter.location)
    if "array" in types and separator is not None:
        if _items_read_as_valid(parameter, text.split(separator) if text else [], is_valid):
            return True
        # Exploded `form` arrays have no separator inside a cookie, so servers may read the text as the only item.
        if style == "form" and explode and is_valid([text]):
            return True
    if "object" not in types:
        return False
    parsed = _object_from_text(text, resolved, explode=explode)
    return parsed is not None and is_valid(parsed)


def _object_from_text(
    text: str, schema: dict[str, Any], *, explode: bool, separator: str = ","
) -> dict[str, object] | None:
    """An object sent as one text, as a server reads it."""
    if not text:
        return {}
    pairs = _object_pairs_from_text(text, explode=explode, separator=separator)
    return None if pairs is None else _object_from_pairs(pairs, schema)


def _object_from_pairs(pairs: list[list[str]], schema: dict[str, Any]) -> dict[str, object]:
    properties = property_schemas(schema)
    additional = schema.get("additionalProperties")
    fallback = schema_with_bundle(additional, schema) if isinstance(additional, dict) else {}
    parsed: dict[str, object] = {}
    for key, item in pairs:
        types = parameter_types(properties.get(key, fallback))
        coerced = None if "string" in types else coerce_wire_string(item, types)
        parsed[key] = item if coerced is None else coerced
    return parsed


def _boolean_from_wire_text(value: object, schema: JsonSchema, validator_cls: type[jsonschema_rs.Validator]) -> object:
    """Booleans reach the check as the text the wire sends, so read text like `true`, `0`, or `yes` back."""
    # A schema that allows strings may also allow booleans, e.g. through `allowEmptyValue`; a valid string stays one.
    if (
        isinstance(value, str)
        and "boolean" in get_types(schema)
        and not make_validator(schema, validator_cls).is_valid(value)
    ):
        return string_to_boolean(value)
    return value


def _declared_values(
    value: Mapping[str, Any],
    container: OpenApiParameterSet,
    properties: Mapping[str, JsonSchema],
    validator_cls: type[jsonschema_rs.Validator],
) -> dict[str, object]:
    """Values of the parameters `container` declares, with booleans read back from their text."""
    return {
        name: _boolean_from_wire_text(item, properties.get(name, {}), validator_cls)
        for name, item in value.items()
        if name in container
    }


def _has_serialization_sensitive_types(properties: Mapping[str, JsonSchema], container: OpenApiParameterSet) -> bool:
    """Whether a declared parameter allows arrays or objects, which are sent as strings the original schema rejects."""
    return any(
        _allows_container_type(prop_schema) for prop_name, prop_schema in properties.items() if prop_name in container
    )


def _allows_container_type(schema: JsonSchema) -> bool:
    """Whether a parameter schema allows arrays or objects."""
    types = parameter_types(schema)
    return "array" in types or "object" in types


# Methods that read, modify in place or remove, so cannot re-create a resource; POST, PUT and custom verbs can.
_NON_CREATION_METHODS = frozenset(("get", "head", "options", "query", "delete", "patch"))


def _resource_recreated_after_delete(
    ctx: CheckContext,
    *,
    delete_case_id: str,
    current_case_id: str,
    delete_path: ResourcePath,
) -> bool:
    """Whether a successful creation on a prefix of the DELETE path ran between the DELETE and the current case.

    Covers every recorded case in order, so circular links (DELETE then POST) and root POSTs reusing an id count.
    """
    found_delete = False
    for case in ctx.internals.find_earlier_cases(case_id=current_case_id):
        if case.id == delete_case_id:
            found_delete = True
            continue
        if not found_delete:
            continue
        response = ctx.internals.find_response(case_id=case.id)
        if (
            case.operation.method.lower() not in _NON_CREATION_METHODS
            and response is not None
            and is_success_status(response.status_code)
            and _is_prefix_operation(
                ResourcePath(case.path, case.path_parameters or {}),
                delete_path,
            )
        ):
            return True
    return False


def _find_creating_parent(scenario: CheckInternals | RecordedScenario, case: Case) -> Case | None:
    """The request right before `case`, if it is a successful POST that created exactly what `case` addresses."""
    parent = scenario.find_parent(case_id=case.id)
    if parent is None:
        return None
    parent_response = scenario.find_response(case_id=parent.id)
    if (
        parent_response is not None
        and parent.operation.method.upper() == "POST"
        and 200 <= parent_response.status_code < 400
        and _is_prefix_operation(
            ResourcePath(parent.path, parent.path_parameters or {}),
            ResourcePath(case.path, case.path_parameters or {}),
        )
        and _created_a_resource(parent=parent, parent_response=parent_response, case=case)
        and _takes_all_values_from_links(case)
    ):
        return parent
    return None


def _takes_all_values_from_links(case: Case) -> bool:
    overrides = case._override
    for parameter in case.operation.iter_parameters():
        if parameter.name not in getattr(overrides, parameter.location.container_name, {}):
            return False
    # A generated body field can name what is missing, e.g. ids of children to delete
    body = case.body
    return body is NOT_SET or (isinstance(body, Mapping) and body.keys() <= overrides.body.keys())


def _created_a_resource(*, parent: Case, parent_response: Response, case: Case) -> bool:
    """Whether a successful POST created the resource the follow-up reads.

    A POST to a collection does; one to the item URI may be a rename or an action, so it needs 201 or `Location`.
    """
    if len(parent.path.rstrip("/").split("/")) < len(case.path.rstrip("/").split("/")):
        return True
    return parent_response.status_code == 201 or "location" in parent_response.headers


def _stale_cache_hint(response: Response) -> str:
    # A shared cache can keep serving the pre-write state, so the failure may belong to the intermediary, not the API.
    age = response.headers.get("age", [""])[0]
    if age.isascii() and age.isdigit() and int(age) > 0:
        return f"\n\nThe response came from a cache (`Age: {age}`) and may be stale"
    x_cache = response.headers.get("x-cache", [""])[0]
    if "HIT" in x_cache.upper():
        return f"\n\nThe response came from a cache (`X-Cache: {x_cache}`) and may be stale"
    return ""


@schemathesis.check
@requires_openapi_schema
@skips_request_shape_probes
def use_after_free(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    # Another scenario may have created the resource again under the same id
    if ctx.internals.has_concurrent_scenarios:
        return None

    # Only 2xx and 3xx show a successful read; other statuses are request issues or server errors
    if not (200 <= response.status_code < 400):
        return None

    # DELETE is idempotent (RFC 7231, sections 4.2.2 and 4.3.5): a repeated DELETE may return 200/204, not 404.
    if case.operation.method.lower() == "delete":
        return None

    # PUT, POST and other creating verbs re-create the resource, so success is no use-after-free.
    if case.operation.method.lower() not in _NON_CREATION_METHODS:
        return None

    for related_case in ctx.internals.find_related(case_id=case.id):
        parent = ctx.internals.find_parent(case_id=related_case.id)
        if not parent:
            continue

        parent_response = ctx.internals.find_response(case_id=parent.id)

        # Only a successful DELETE frees the resource; a 5xx or 404 leaves it intact.
        delete_response = ctx.internals.find_response(case_id=related_case.id)
        if (
            related_case.operation.method.lower() == "delete"
            and parent_response is not None
            and is_success_status(parent_response.status_code)
            and delete_response is not None
            and is_success_status(delete_response.status_code)
            and related_case.path_parameters
        ):
            # A DELETE without path parameters targets a collection, so a later read on that path is a list read.
            delete_path = ResourcePath(related_case.path, related_case.path_parameters or {})
            if _is_prefix_operation(
                delete_path,
                ResourcePath(case.path, case.path_parameters or {}),
            ):
                recreated = _resource_recreated_after_delete(
                    ctx,
                    delete_case_id=related_case.id,
                    current_case_id=case.id,
                    delete_path=delete_path,
                )
                if recreated:
                    continue
                free = f"{related_case.operation.method.upper()} {prepare_path(related_case.path, related_case.path_parameters)}"
                usage = f"{case.operation.method.upper()} {prepare_path(case.path, case.path_parameters)}"
                reason = reason_phrase(response.status_code)
                raise UseAfterFree(
                    operation=related_case.operation.label,
                    message=(
                        "The API did not return a `HTTP 404 Not Found` response "
                        f"(got `HTTP {response.status_code} {reason}`) for a resource that was previously deleted.\n\nThe resource was deleted with `{free}`"
                        f"{_stale_cache_hint(response)}"
                    ),
                    free=free,
                    usage=usage,
                    deleted_case_id=related_case.id,
                )

    return None


@schemathesis.check
@requires_openapi_schema
@skips_request_shape_probes
def ensure_resource_availability(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    # Another scenario may have deleted the resource
    if ctx.internals.has_concurrent_scenarios:
        return None

    # Only 404 signals a missing resource; 400/422 are validation, 401/403 auth and 409 conflict errors
    if response.status_code != 404:
        return None

    parent = _find_creating_parent(ctx.internals, case)
    if parent is None:
        return None

    # Any successful DELETE of this resource counts, not only those under the current root
    if ctx.internals.recorder is not None and resource_was_deleted(ctx.internals.recorder, case, created_by=parent.id):
        # The resource was deleted, so 404 is expected
        return None

    created_with = parent.operation.label
    not_available_with = case.operation.label
    reason = reason_phrase(response.status_code)
    raise EnsureResourceAvailability(
        operation=created_with,
        message=(
            f"The API returned `{response.status_code} {reason}` for a resource that was just created.\n\n"
            f"Created with      : `{created_with}`\n"
            f"Not available with: `{not_available_with}`"
            f"{_stale_cache_hint(response)}"
        ),
        created_with=created_with,
        not_available_with=not_available_with,
    )


class AuthKind(enum.StrEnum):
    EXPLICIT = "explicit"
    GENERATED = "generated"


@schemathesis.check
def ignored_auth(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    """Check if an operation declares authentication as a requirement but does not enforce it."""
    return case.operation.schema.evaluate_auth(ctx, response, case)


@skips_request_shape_probes
def _openapi_ignored_auth(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    from schemathesis.specs.openapi.adapter.security import has_effective_optional_auth

    operation = case.operation
    if has_effective_optional_auth(operation, operation.schema.raw_schema):
        return True
    # An invalid path parameter can miss the operation's route entirely, so the response says nothing about its auth.
    if case.meta is not None and case.meta.is_negative_at(ParameterLocation.PATH):
        return None
    security_parameters = get_security_parameters(case.operation)
    if security_parameters and is_success_status(response.status_code):
        # Probes can't remove credentials the schema doesn't declare, so their outcome proves nothing
        if _has_undeclared_explicit_authorization(ctx, response, security_parameters):
            return None
        auth = _request_auth_kind(ctx, case, response, security_parameters)
        # Without valid credentials, a redirect elsewhere (e.g. to a sign-in page) is how the server refuses.
        if auth != AuthKind.EXPLICIT and _url_sent_to_operation(response, case) is None:
            return None
        if auth == AuthKind.EXPLICIT:
            enforced = ctx.auth_enforced_operations
            # Enforcement is a property of the operation, so one confirmation per run is enough.
            if enforced is not None and case.operation.label in enforced:
                return None
            # Explicit auth should be valid, so send the request without it and with invalid values
            no_auth_response = ctx.send(case, auth=None, label="without credentials")
            if not _enforces_auth(no_auth_response, response):
                _raise_ignored_auth(no_auth_response, ctx.internals.sent[-1].case, AuthScenario.NO_AUTH)
            for parameter in security_parameters:
                invalid_auth_case = without_credentials(case)
                set_invalid_auth(invalid_auth_case, parameter)
                invalid_auth_response = ctx.send(
                    case,
                    auth=None,
                    headers=invalid_auth_case.headers,
                    query=invalid_auth_case.query,
                    cookies=invalid_auth_case.cookies,
                    label="invalid credentials",
                )
                if not _enforces_auth(invalid_auth_response, response):
                    _raise_ignored_auth(invalid_auth_response, ctx.internals.sent[-1].case, AuthScenario.INVALID_AUTH)
            if enforced is not None:
                enforced.add(case.operation.label)
        elif auth == AuthKind.GENERATED:
            # Generated auth is likely invalid, so this request should have failed
            _raise_ignored_auth(response, case, AuthScenario.GENERATED_AUTH)
        else:
            # Successful response when there is no auth
            _raise_ignored_auth(response, case, AuthScenario.NO_AUTH)
    return None


@schemathesis.check
@requires_openapi_schema
def object_level_authorization(ctx: CheckContext, response: Response, case: Case) -> bool | None:
    """Check that one identity cannot read an object another identity created."""
    from schemathesis.specs.openapi.object_authorization import check_object_level_authorization

    check_object_level_authorization(ctx, response, case)
    return None


def _has_undeclared_explicit_authorization(
    ctx: CheckContext, response: Response, security_parameters: list[SecurityParameter]
) -> bool:
    if declares_authorization_header(security_parameters):
        return False
    return any(has_header(headers, "Authorization") for headers in _explicit_headers(ctx, response))


def _explicit_headers(ctx: CheckContext, response: Response) -> list[Mapping[str, Any]]:
    """Headers passed by the user: globally, through overrides, or to the call itself."""
    override = ctx.internals.override
    sources = (
        ctx.internals.headers,
        override.headers if override else None,
        response._override.headers if response._override else None,
    )
    return [headers for headers in sources if headers is not None]


def _enforces_auth(response: Response, authenticated: Response) -> bool:
    if response.status_code in AUTH_REJECTION_STATUSES or 300 <= response.status_code < 400:
        return True
    # Session-based auth redirects to a sign-in page; a followed redirect ends on a different path.
    return urlparse(response.request.url).path != urlparse(authenticated.request.url).path


def _raise_ignored_auth(response: Response, case: Case, auth: AuthScenario) -> NoReturn:
    reason = reason_phrase(response.status_code)
    accepted = is_success_status(response.status_code)

    if auth == AuthScenario.NO_AUTH:
        title = (
            "API accepts requests without authentication"
            if accepted
            else "Unexpected response to a request without authentication"
        )
        detail = None
    elif auth == AuthScenario.INVALID_AUTH:
        title = "API accepts invalid authentication" if accepted else "Unexpected response to invalid authentication"
        detail = "invalid credentials provided"
    else:
        title = "API accepts invalid authentication"
        detail = "generated auth likely invalid"

    message = f"Expected 401 or 403, got `{response.status_code} {reason}` for `{case.operation.label}`"
    if detail is not None:
        message = f"{message} ({detail})"

    raise IgnoredAuth(
        operation=case.operation.label,
        message=message,
        scenario=auth,
        title=title,
        case_id=case.id,
        accepted=accepted,
    )


def _request_auth_kind(
    ctx: CheckContext, case: Case, response: Response, security_parameters: list[SecurityParameter]
) -> AuthKind | None:
    """Where the authentication the request contains comes from; `None` without authentication."""
    from requests.cookies import RequestsCookieJar

    internals = ctx.internals
    # Auth from the `auth` option, a custom auth, or passed to the call (`auth` or `session.auth`) is always explicit
    if internals.auth is not None or case._has_explicit_auth or response._explicit_auth:
        return AuthKind.EXPLICIT
    request = response.request
    parsed = urlparse(request.url)
    query = parse_qs(parsed.query)  # type: ignore[type-var]
    # Load the `Cookie` header separately, because it is possible that `request._cookies` and the header are out of sync
    raw_cookie = request.headers.get("Cookie")
    # Generated values may render a header the stdlib parser rejects; fall back to the cookie jar.
    header_cookies = parse_cookie_header(raw_cookie) if raw_cookie is not None else None

    def has_parameter_header(p: SecurityParameter) -> bool:
        return p.location == ParameterLocation.HEADER and p.name in request.headers

    def has_query(p: SecurityParameter) -> bool:
        return p.location == ParameterLocation.QUERY and p.name in query

    def has_cookie(p: SecurityParameter) -> bool:
        cookies = cast(RequestsCookieJar, request._cookies)  # type: ignore[attr-defined]
        return p.location == ParameterLocation.COOKIE and (
            p.name in cookies or (header_cookies is not None and p.name in header_cookies)
        )

    def is_explicit_cookie(name: str) -> bool:
        for headers in _explicit_headers(ctx, response):
            if "Cookie" in headers:
                parsed = parse_cookie_header(headers["Cookie"])
                if parsed is not None and name in parsed:
                    return True
        return bool(
            (internals.override and name in internals.override.cookies)
            or (response._override and name in response._override.cookies)
        )

    # One explicit credential is enough: the others may belong to an alternative security requirement.
    found = None
    for parameter in security_parameters:
        name = parameter.name
        if has_parameter_header(parameter):
            is_explicit = any(has_header(headers, name) for headers in _explicit_headers(ctx, response)) or (
                # A login in the URL or netrc replaces the generated one.
                name.lower() == "authorization" and case._get_header(name) != request.headers[name]
            )
        elif has_cookie(parameter):
            is_explicit = is_explicit_cookie(name)
        elif has_query(parameter):
            transport_params = params_by_name((internals.transport_kwargs or {}).get("params"))
            is_explicit = bool(
                (internals.override and name in internals.override.query)
                or (response._override and name in response._override.query)
                or name in transport_params
            )
        else:
            continue
        if is_explicit:
            return AuthKind.EXPLICIT
        found = AuthKind.GENERATED

    return found


@dataclass
class ResourcePath:
    """A path to a resource with variables."""

    value: str
    variables: dict[str, str]

    __slots__ = ("value", "variables")

    def render(self, segment: str) -> str:
        # Segments may mix variables with literal text, like `{id}:cancel` or `{name}.{ext}`.
        return _PATH_VARIABLE.sub(lambda match: str(self.variables[match.group(1)]), segment)


_PATH_VARIABLE = re.compile(r"\{([^{}]+)\}")


def _is_prefix_operation(prefix: ResourcePath, path: ResourcePath) -> bool:
    prefix_parts = prefix.value.rstrip("/").split("/")
    path_parts = path.value.rstrip("/").split("/")

    if len(prefix_parts) > len(path_parts):
        return False

    for prefix_part, path_part in zip(prefix_parts, path_parts, strict=False):
        if "{" in prefix_part and "{" in path_part:
            resource = prefix.render(prefix_part)
            target = path.render(path_part)
            # A custom method like `{id}:cancel` acts on the resource named before the colon.
            if target != resource and not target.startswith(f"{resource}:"):
                return False
        elif prefix_part != path_part and prefix_part.rstrip("s") != path_part.rstrip("s"):
            return False

    return True


def resource_was_deleted(recorder: RecordedScenario, case: Case, *, created_by: str | None = None) -> bool:
    """Whether a successful earlier request in the scenario removed this case's resource.

    A DELETE covers paths below its target; other unsafe verbs count only on the resource URI, never its creator.
    """
    case_path = ResourcePath(case.path, case.path_parameters or {})
    for prior_case in recorder.find_earlier_cases(case_id=case.id):
        if prior_case.id == created_by:
            continue
        method = prior_case.operation.method.upper()
        if method in SAFE_METHODS:
            continue
        prior_response = recorder.find_response(case_id=prior_case.id)
        if prior_response is None or not is_success_status(prior_response.status_code):
            continue
        prior_path = ResourcePath(prior_case.path, prior_case.path_parameters or {})
        if method == "DELETE":
            if _is_prefix_operation(prior_path, case_path):
                return True
        elif prior_case.path == case.path and _is_prefix_operation(prior_path, case_path):
            return True
    return False


def shows_failure_is_fixed(check_name: str, case: Case, response: Response, scenario: RecordedScenario) -> bool:
    """Whether a pass of the check on `response` means that its failure is gone.

    Checks also pass on responses that say nothing about the failure, e.g. a 401 sent before the data is validated.
    """
    status_code = response.status_code
    if check_name == "positive_data_acceptance":
        return _shows_accepted_data(case, response)
    if check_name == "unsupported_method":
        return status_code == 405
    if check_name == "allow_header_conformance":
        return response.request.method == "OPTIONS" and bool(_advertised_methods(response))
    if check_name == "ignored_auth":
        return status_code < 400 or status_code in AUTH_REJECTION_STATUSES
    if check_name == "use_after_free":
        # Only a request that follows another one can read what an earlier request deleted.
        return (
            status_code in (404, 410)
            and scenario.find_parent(case_id=case.id) is not None
            and resource_was_deleted(scenario, case)
        )
    if check_name == "ensure_resource_availability":
        return is_success_status(status_code) and _find_creating_parent(scenario, case) is not None
    return case.operation.schema.documents_checked_part(check_name, case.operation, response)


def _shows_accepted_data(case: Case, response: Response) -> bool:
    # Such responses are sent before the data is validated, or instead of validating it.
    if response.status_code in AUTH_REJECTION_STATUSES or response.status_code == 429 or response.status_code >= 500:
        return False
    schema = case.operation.schema
    config = schema.config.checks_config_for(operation=case.operation).positive_data_acceptance
    return schema.is_response_status_expected(response, config.expected_statuses or [])
