from __future__ import annotations

import re
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any

import jsonschema_rs

from schemathesis.core import deserialization, media_types
from schemathesis.core.errors import DefinitionKind, InvalidSchema, SchemaLocation, TooDeeplyNested
from schemathesis.core.failures import Failure, FailureGroup, MalformedJson, as_reported_failure
from schemathesis.core.jsonschema import bundled_name
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY, unbundle_path
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject
from schemathesis.core.transport import Response, never_has_body, response_content_type
from schemathesis.openapi.checks import (
    ContentDeserializationError,
    DiscriminatorMismatch,
    JsonSchemaError,
    MissingContentType,
)
from schemathesis.specs.openapi.adapter.security import has_effective_optional_auth
from schemathesis.specs.openapi.content_keywords import ContentSchemaViolation
from schemathesis.specs.openapi.converter import branch_discriminator_values
from schemathesis.specs.openapi.discriminator import get_implicit_discriminator_value

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.responses import ResolvedSchema
    from schemathesis.specs.openapi.schemas import OpenApiSchema


_SURROGATE_ESCAPE_RE = re.compile(r"\\u[Dd][89a-fA-F][0-9a-fA-F]{2}")


def documents_checked_part(schema: OpenApiSchema, check_name: str, operation: APIOperation, response: Response) -> bool:
    """Whether the schema documents what the check compares `response` with; `True` for checks that need nothing."""
    if check_name == "ignored_auth":
        return not has_effective_optional_auth(operation, schema.raw_schema)
    if check_name == "content_type_conformance":
        return bool(schema.get_content_types(operation, response))
    if check_name not in ("response_headers_conformance", "response_schema_conformance"):
        return True
    definition = operation.responses.find_by_status_code(response.status_code)
    if definition is None:
        return False
    if check_name == "response_headers_conformance":
        return bool(definition.headers)
    if never_has_body(operation.method, response.status_code):
        return False
    resolved = definition.get_schema(response_content_type(response))
    return resolved.schema is not None or definition.get_stream_schema(resolved.media_type).schema is not None


def validate_documented_response(
    schema: OpenApiSchema, operation: APIOperation, response: Response, case: Case | None
) -> bool | None:
    """Validate a response against the schema its operation documents for the status code."""
    __tracebackhide__ = True
    if never_has_body(operation.method, response.status_code):
        return None
    definition = operation.responses.find_by_status_code(response.status_code)
    if definition is None:
        return None

    documented_media_types = schema.get_content_types(operation, response)

    failures: list[Failure] = []

    resolved_content_type = response_content_type(response)

    resolved = definition.get_schema(resolved_content_type)
    stream = definition.get_stream_schema(resolved.media_type)
    # A stream cut short holds only its first events, too few to check constraints like `minItems`
    stream_schema = None if response.stream_cut_short else stream.schema
    if resolved.schema is None and stream_schema is None:
        return None

    sse_validator = None
    stream_validator = None
    validator = None
    try:
        if resolved.schema is not None:
            sse_validator = definition.get_sse_validator(resolved.media_type, resolved.schema)
        if stream_schema is not None:
            stream_validator = definition.get_sse_stream_validator(stream_schema)
    except jsonschema_rs.ValidationError as exc:
        raise InvalidSchema.from_jsonschema_error(
            exc,
            path=operation.path,
            method=operation.method,
            config=schema.config.output,
            location=SchemaLocation.response_schema(schema.specification.version),
        ) from exc
    # Schemas built in Python can hold values no JSON document can (e.g. a `datetime.date`).
    except ValueError as exc:
        raise InvalidSchema(
            f"Invalid response schema for SSE content validation:\n\n  {exc}",
            path=operation.path,
            method=operation.method,
        ) from exc
    if sse_validator is None and stream_validator is None:
        assert resolved.schema is not None
        validate_formats = schema.config.checks_config_for(
            operation=operation
        ).response_schema_conformance.validate_formats
        try:
            validator = definition.get_validator(resolved.media_type, validate_formats=validate_formats)
        except ValueError as exc:
            location = SchemaLocation.response_schema(schema.specification.version)
            raise _invalid_response_schema(operation, exc, location, resolved.name_to_uri) from exc

    if resolved_content_type is None:
        formatted_content_types = [f"\n- `{content_type}`" for content_type in documented_media_types]
        message = f"The following media types are documented in the schema:{''.join(formatted_content_types)}"
        failures.append(
            MissingContentType(operation=operation.label, message=message, media_types=documented_media_types)
        )
        content_type = resolved.media_type or "application/json"
    else:
        content_type = resolved_content_type

    context = deserialization.DeserializationContext(operation=operation, case=case)

    def deserialize_embedded_payload(content_media_type: str, payload: bytes, encoding: str) -> Any:
        embedded_response = Response(
            status_code=response.status_code,
            headers={"content-type": [content_media_type]},
            content=payload,
            request=response.request,
            elapsed=response.elapsed,
            verify=response.verify,
            message=response.message,
            http_version=response.http_version,
            encoding=encoding,
        )
        return deserialization.deserialize_response(embedded_response, content_media_type, context=context)

    is_item_sequence = resolved.media_type is not None and definition.describes_item_sequence(resolved.media_type)

    try:
        if is_item_sequence and media_types.is_positional_multipart(resolved.media_type):
            data = [
                deserialize_embedded_payload(part.content_type, part.content, part.charset or "utf-8")
                for part in deserialization.split_multipart(response.content, content_type)
            ]
        elif is_item_sequence:
            data = deserialization.parse_json_sequence(response.content, resolved.media_type)
        else:
            data = deserialization.deserialize_response(response, content_type, context=context)
    except JSONDecodeError as exc:
        failures.append(MalformedJson.from_exception(operation=operation.label, exc=exc))
        maybe_raise_one_or_more(failures)
        return None
    except NotImplementedError:
        # Expected for media types without a deserializer (images, binary formats).
        return None
    except TooDeeplyNested:
        # The limit is Python's, so it says nothing about the API.
        raise
    except Exception as exc:
        failures.append(
            ContentDeserializationError(
                operation=operation.label,
                message=f"Failed to deserialize response content:\n\n  {exc}",
            )
        )
        maybe_raise_one_or_more(failures)
        return None

    if sse_validator is not None or stream_validator is not None:

        def deserialize_event_payload(content_media_type: str, payload: str) -> Any:
            return deserialize_embedded_payload(content_media_type, payload.encode("utf-8"), "utf-8")

        if sse_validator is not None:
            with sse_validator.with_deserializer(deserialize_event_payload):
                for idx, event_data in enumerate(data):
                    try:
                        sse_validator.validate(event_data)
                    except jsonschema_rs.ValidationError as exc:
                        failure = _sse_failure(operation, exc, resolved, title="SSE event violates schema")
                        failure.message = f"Event #{idx}: {failure.message}"
                        if failure not in failures:
                            failures.append(failure)
        if stream_validator is not None:
            with stream_validator.with_deserializer(deserialize_event_payload):
                try:
                    stream_validator.validate(data)
                except jsonschema_rs.ValidationError as exc:
                    failures.append(_sse_failure(operation, exc, stream, title="SSE stream violates schema"))
    elif validator is not None:
        try:
            response_context = _response_schema_context(definition.status_code, response.status_code)
            seen_schema_paths: set[tuple[str | int, ...]] = set()
            for err in validator.iter_errors(data):
                # Many items of a list can break the same keyword, and only the first one is reported.
                schema_path = tuple(err.schema_path)
                if schema_path in seen_schema_paths:
                    continue
                seen_schema_paths.add(schema_path)
                failure = JsonSchemaError(
                    operation=operation.label,
                    exc=err,
                    root_schema=resolved.schema,
                    config=operation.schema.config.output,
                    name_to_uri=resolved.name_to_uri,
                    context=response_context,
                )
                if failure not in failures:
                    # Records are validated as one array, so the leading index of the path identifies the failing record
                    if is_item_sequence and failure.instance_path and isinstance(failure.instance_path[0], int):
                        failure.message = f"Item #{failure.instance_path[0]}: {failure.message}"
                    failures.append(failure)
        except ValueError as exc:
            # Lone surrogates (e.g. \uDCF3) are invalid JSON per RFC 8259, though Python's `json.loads` accepts them.
            doc = response.content.decode("latin-1")
            position, lineno, colno = _find_surrogate_location(doc)
            failures.append(
                MalformedJson(
                    operation=operation.label,
                    validation_message=str(exc),
                    document=doc,
                    position=position,
                    lineno=lineno,
                    colno=colno,
                    message=f"Response contains invalid JSON (lone Unicode surrogate characters are not valid per RFC 8259):\n\n  {exc}",
                )
            )
    discriminator_failure = _check_discriminator(operation, data, resolved)
    if discriminator_failure is not None:
        failures.append(discriminator_failure)
    maybe_raise_one_or_more(failures)
    return None


def invalid_header_schema(
    operation: APIOperation, exc: ValueError, name: str, name_to_uri: dict[str, str]
) -> InvalidSchema:
    """A response header schema the validator cannot load, as the error to report against the operation."""
    location = SchemaLocation(
        kind=DefinitionKind.SCHEMA,
        hint=f"in `{name}` response header definition",
        version=operation.schema.specification.version,
    )
    return _invalid_response_schema(operation, exc, location, name_to_uri)


def _invalid_response_schema(
    operation: APIOperation, exc: ValueError, location: SchemaLocation, name_to_uri: dict[str, str]
) -> InvalidSchema:
    if isinstance(exc, jsonschema_rs.ValidationError):
        return InvalidSchema.from_jsonschema_error(
            exc,
            path=operation.path,
            method=operation.method,
            config=operation.schema.config.output,
            location=location,
            location_path=unbundle_path(exc.instance_path, name_to_uri),
        )
    # Schemas can hold values no JSON document can, e.g. a lone surrogate or a `datetime.date`.
    return InvalidSchema(
        f"{location.message}\n\nError details:\n    {exc}", path=operation.path, method=operation.method
    )


def _sse_failure(
    operation: APIOperation, exc: jsonschema_rs.ValidationError, resolved: ResolvedSchema, *, title: str
) -> JsonSchemaError:
    cause = exc.__cause__
    if isinstance(cause, ContentSchemaViolation):
        return JsonSchemaError(
            title="SSE event payload violates content schema",
            operation=operation.label,
            exc=cause.original,
            root_schema=cause.content_schema,
            config=operation.schema.config.output,
            name_to_uri=resolved.name_to_uri,
            # The event schema reports the failure at `contentMediaType`, next to the `contentSchema` that failed.
            location=(*exc.schema_path[:-1], "contentSchema"),
        )
    assert resolved.schema is not None
    return JsonSchemaError(
        title=title,
        operation=operation.label,
        exc=exc,
        root_schema=resolved.schema,
        config=operation.schema.config.output,
        name_to_uri=resolved.name_to_uri,
    )


def _find_surrogate_location(doc: str) -> tuple[int, int, int]:
    """Return (position, lineno, colno) of the first lone surrogate escape in a JSON document."""
    match = _SURROGATE_ESCAPE_RE.search(doc)
    if match is None:
        return 0, 1, 1
    pos = match.start()
    text_before = doc[:pos]
    lineno = text_before.count("\n") + 1
    colno = pos - text_before.rfind("\n")
    return pos, lineno, colno


def _check_discriminator(
    operation: APIOperation,
    data: object,
    resolved: ResolvedSchema,
) -> Failure | None:
    """Return a failure if any discriminator property value is not in its known schema mapping."""
    root = resolved.schema
    # Responses are walked only when some schema behind them declares a discriminator.
    if not resolved.has_discriminator or not isinstance(root, dict):
        return None
    bundle = root.get(BUNDLE_STORAGE_KEY)
    if not isinstance(bundle, dict):
        bundle = {}
    # Walk the schema along the response data, so the cost is bounded by the data, not by the schema size.
    stack: list[tuple[object, object]] = [(root, data)]
    seen: set[tuple[int, int]] = set()
    # Values each discriminator accepts depend only on its schema, so objects sharing a schema reuse them.
    known_values: dict[int, set[str]] = {}
    while stack:
        schema, value = stack.pop()
        if not isinstance(schema, dict) or not isinstance(value, (dict, list)):
            continue
        key = (id(schema), id(value))
        if key in seen:
            continue
        seen.add(key)
        reference = schema.get("$ref")
        target_name = bundled_name(reference)
        if target_name is not None:
            stack.append((bundle.get(target_name), value))
        if isinstance(value, dict):
            failure = _discriminator_failure(operation, schema, value, resolved.name_to_uri, bundle, known_values)
            if failure is not None:
                return failure
            properties = schema.get("properties")
            if isinstance(properties, dict):
                stack.extend((subschema, value[name]) for name, subschema in properties.items() if name in value)
        else:
            items = schema.get("items")
            if isinstance(items, dict):
                stack.extend((items, item) for item in value)
    return None


def _discriminator_failure(
    operation: APIOperation,
    schema: JsonSchemaObject,
    data: dict[str, object],
    name_to_uri: dict[str, str],
    bundle: dict[str, JsonSchema],
    known_values_by_schema: dict[int, set[str]],
) -> Failure | None:
    discriminator = schema.get("discriminator")
    if not isinstance(discriminator, dict):
        return None
    property_name = discriminator.get("propertyName")
    # Unknown values fall back to the `defaultMapping` schema, which the body is already validated against
    if not property_name or "defaultMapping" in discriminator:
        return None
    value = data.get(property_name)
    if not isinstance(value, str):
        return None

    known_values = known_values_by_schema.get(id(schema))
    if known_values is None:
        known_values = _known_discriminator_values(schema, discriminator, property_name, name_to_uri, bundle)
        known_values_by_schema[id(schema)] = known_values
    if not known_values or value in known_values:
        return None

    known = ", ".join(f"'{v}'" for v in sorted(known_values))
    return DiscriminatorMismatch(
        operation=operation.label,
        message=(
            f"Response contains discriminator property '{property_name}' with value {value!r},\n"
            f"which does not match any of the known schema values: {known}"
        ),
    )


def _known_discriminator_values(
    schema: JsonSchemaObject,
    discriminator: dict[str, object],
    property_name: str,
    name_to_uri: dict[str, str],
    bundle: dict[str, JsonSchema],
) -> set[str]:
    """Values that select a branch: mapping keys, branch schema names and every value a branch pins."""
    known_values: set[str] = set()
    explicit_mapping = discriminator.get("mapping")
    if isinstance(explicit_mapping, dict):
        known_values.update(explicit_mapping.keys())
    for keyword in ("anyOf", "oneOf"):
        for item in schema.get(keyword) or []:
            if not isinstance(item, dict):
                continue
            ref = item.get("$ref", "")
            if not isinstance(ref, str) or (name := bundled_name(ref)) is None:
                continue
            known_values.update(_branch_discriminator_values(ref, name, property_name, name_to_uri, bundle))
    return known_values


def _branch_discriminator_values(
    ref: str, name: str, property_name: str, name_to_uri: dict[str, str], bundle: dict[str, JsonSchema]
) -> set[str]:
    """Values that select a bundled branch: its schema name and every value it pins for the property."""
    schema_name = get_implicit_discriminator_value(name_to_uri.get(name, ""))
    tag_values = branch_discriminator_values(ref, property_name, bundle) or set()
    return {value for value in (schema_name, *tag_values) if value}


def _response_schema_context(matched_key: str, status_code: int) -> str:
    """Explain which response definition provided the schema used for validation."""
    if matched_key == str(status_code):
        return f"Validated against the response schema for status code {status_code}."
    if matched_key == "default":
        return f"Validated against the `default` response schema (status code {status_code})."
    return f"Validated against the response schema for `{matched_key}` (status code {status_code})."


def maybe_raise_one_or_more(failures: list[Failure]) -> None:
    if not failures:
        return
    if len(failures) == 1:
        raise failures[0] from None
    group = as_reported_failure(FailureGroup(failures))
    raise group from None
