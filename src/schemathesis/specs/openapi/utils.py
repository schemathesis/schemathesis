from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeGuard
from urllib.parse import quote, unquote

from packaging import version

from schemathesis.core import media_types, string_to_boolean
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    make_validator,
    resolve_bundled_ref,
    resolve_ref_keeping_bundle,
    resolve_ref_with_siblings,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.types import (
    ALL_TYPES,
    JsonSchema,
    JsonSchemaObject,
    JsonValue,
    as_object_schema,
    get_types,
    to_json_type_name,
)
from schemathesis.core.parameters import DelimitedValue, ParameterLocation
from schemathesis.core.validation import contains_lone_surrogate
from schemathesis.specs.openapi.serialization import (
    COLLECTION_FORMAT_DELIMITERS,
    WIRE_DELIMITERS,
    inner_array_separator,
)
from schemathesis.transport.serialization import is_wrapped_xml_array

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation, APIOperationMap
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter

_NUMERIC_PREFIX = re.compile(r"\d+(?:\.\d+)*")
_PATH_PARAMETER = re.compile(r"\{([^{}]+)\}")
# Sorts below every known spec version, so unrecognized values fall back to the oldest handling.
_UNKNOWN_VERSION = version.parse("0")


def parse_spec_version(value: str) -> version.Version:
    """Parse the numeric part of a spec version, ignoring any suffix the spec allows."""
    match = _NUMERIC_PREFIX.match(value)
    if match is None:
        return _UNKNOWN_VERSION
    return version.parse(match.group())


def parameter_types(schema: JsonSchema) -> list[str]:
    """Types a parameter schema allows, reading wrappers like `nullable` and references into its bundle through."""
    if isinstance(schema, dict) and "type" not in schema:
        return _allowed_types(schema, schema.get(BUNDLE_STORAGE_KEY), frozenset())
    return get_types(schema)


def allows_container_type(schema: JsonSchema) -> bool:
    """Whether a parameter schema allows arrays or objects."""
    types = parameter_types(schema)
    return "array" in types or "object" in types


def _allowed_types(schema: JsonSchema, bundled: object, references: frozenset[str]) -> list[str]:
    if isinstance(schema, dict) and "type" not in schema:
        if "enum" in schema:
            return [to_json_type_name(value) for value in schema["enum"]]
        if "const" in schema:
            return [to_json_type_name(schema["const"])]
        reference = schema.get("$ref")
        # A reference seen before is a cycle, which allows whatever the keywords next to it allow.
        if isinstance(reference, str) and reference not in references:
            target = resolve_ref_with_siblings(schema, bundled)
            if target is not schema:
                return _allowed_types(target, bundled, references | {reference})
        branches = [*schema.get("anyOf", []), *schema.get("oneOf", [])]
        if branches:
            return [name for branch in branches for name in _allowed_types(branch, bundled, references)]
        all_of = schema.get("allOf", [])
        if all_of:
            # A value matches every branch, so only the types all of them allow remain; numbers include integers.
            remaining = ALL_TYPES
            for branch in all_of:
                types = _allowed_types(branch, bundled, references)
                remaining = [name for name in remaining if name in types or (name == "integer" and "number" in types)]
            return remaining
    return get_types(schema)


def coerce_wire_string(value: str, expected_types: list[str]) -> int | float | bool | None:
    """Coerce `value` to a numeric or boolean type in `expected_types`, or `None` if it parses as none."""
    # Python's number parsing also accepts `1_0`, ` 5`, or non-ASCII digits, which servers do not.
    if not value.isascii() or "_" in value or value != value.strip():
        return None
    if "integer" in expected_types:
        try:
            return int(value)
        except (ValueError, TypeError):
            pass
    if "number" in expected_types:
        try:
            return float(value)
        except (ValueError, TypeError):
            pass
    if "boolean" in expected_types:
        # Text values such as `0`, `yes`, or `True` are read as booleans by most frameworks.
        coerced = string_to_boolean(value)
        if isinstance(coerced, bool):
            return coerced
    return None


def decoded_path_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Path parameters as the server reads them; cases store them percent-encoded."""
    return {name: unquote(value) if isinstance(value, str) else value for name, value in values.items()}


def read_from_wire(operation: APIOperation, location: ParameterLocation, value: Mapping[str, Any]) -> dict[str, Any]:
    """Parameter values as a server parses them from text, e.g. `"5"` for an integer parameter as `5`."""
    container = operation.get_parameter_set(location)
    parsed = dict(value)
    for name, item in value.items():
        parameter = container.get(name)
        if parameter is None or not isinstance(item, str):
            continue
        coerced = coerce_wire_string(item, parameter_types(parameter.validation_schema))
        if coerced is not None:
            parsed[name] = coerced
    return parsed


def with_declared_header_names(headers: Mapping[str, object], operation: APIOperation) -> dict[str, object]:
    """Headers with declared ones named as in the schema: header names are case-insensitive, schema properties are not."""
    declared = {parameter.name.lower(): parameter.name for parameter in operation.headers}
    return {declared.get(name.lower(), name): value for name, value in headers.items()}


def numeric_wire_value_is_valid(coerced: object, is_valid: Callable[[object], bool]) -> bool:
    # Values like `nan` or `1e400` parse as non-finite floats that servers may read as numbers.
    return _has_non_finite_number(coerced) or is_valid(coerced)


def _has_non_finite_number(value: object) -> bool:
    if isinstance(value, list):
        return any(_has_non_finite_number(item) for item in value)
    return isinstance(value, float) and not math.isfinite(value)


def reads_as_null(text: str, is_valid: Callable[[object], bool]) -> bool:
    """Frameworks read the text `null` or a blank one into a nullable parameter as null."""
    return (text.lower() == "null" or not text.strip()) and is_valid(None)


def sent_text_is_valid(text: str, is_valid: Callable[[object], bool], expected_types: list[str]) -> bool:
    """Whether a server reading `text` off the wire gets a value `is_valid` accepts."""
    if is_valid(text) or reads_as_null(text, is_valid):
        return True
    # `1` may break a numeric limit, yet be a valid `true`.
    if "boolean" in expected_types and is_valid(string_to_boolean(text)):
        return True
    coerced = coerce_wire_string(text, expected_types)
    return coerced is not None and numeric_wire_value_is_valid(coerced, is_valid)


def parse_json_or_text(value: str) -> object:
    # A value that is not JSON is validated as text, so the schema reports the mismatch
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    # Python accepts escapes of lone surrogates, which valid JSON can not contain
    return value if contains_lone_surrogate(parsed) else parsed


def object_pairs_from_text(value: str, *, explode: bool, separator: str = ",") -> list[list[str]] | None:
    """Key-value pairs of an object sent as `k=v,k=v` when exploded and `k,v,k,v` otherwise, if they all pair up."""
    if explode:
        pairs = [item.split("=", 1) for item in value.split(separator)]
    else:
        items = value.split(separator)
        pairs = [items[i : i + 2] for i in range(0, len(items), 2)]
    if any(len(pair) != 2 for pair in pairs):
        return None
    return pairs


_QUERY_ARRAY_SEPARATORS = {"form": ",", "pipeDelimited": "|", "spaceDelimited": " "}
_SPLIT_LOCATIONS = (ParameterLocation.QUERY, ParameterLocation.PATH, ParameterLocation.HEADER, ParameterLocation.BODY)


def array_separator(definition: JsonSchemaObject, location: ParameterLocation) -> str | None:
    """The text joining items of an array parameter sent as one value, if any."""
    if "type" in definition:
        # Swagger 2.0 joins items with `collectionFormat`.
        if location in _SPLIT_LOCATIONS:
            return COLLECTION_FORMAT_DELIMITERS.get(definition.get("collectionFormat", "csv"))
        return None
    if media_types.is_json_lenient(next(iter(definition.get("content", {})), None)):
        return None
    if location == ParameterLocation.HEADER:
        return ","
    if location == ParameterLocation.PATH and definition.get("style", "simple") == "simple":
        return ","
    if location == ParameterLocation.COOKIE and "schema" in definition:
        # An exploded `cookie`-style array repeats the cookie for each item.
        if definition.get("style") == "cookie" and definition.get("explode", True):
            return f"; {definition['name']}="
        return ","
    if location == ParameterLocation.QUERY:
        style = definition.get("style", "form")
        if not definition.get("explode", style == "form"):
            return _QUERY_ARRAY_SEPARATORS.get(style)
    return None


def path_array_delimiters(definition: JsonSchemaObject) -> tuple[str, str | None]:
    """The text before the first item of a path array and the one between its items."""
    prefix = {"label": ".", "matrix": f";{definition['name']}="}.get(definition.get("style", "simple"), "")
    if prefix:
        return prefix, prefix if definition.get("explode", False) else ","
    return prefix, array_separator(definition, ParameterLocation.PATH)


def array_items_from_wire(parameter: OpenApiParameter, value: object) -> list | None:
    """Items of an array parameter from the value a case stores for it, or `None` if it is not an array."""
    definition = parameter.definition
    schema = parameter.validation_schema
    if parameter_types(schema) != ["array"] or inner_array_separator(definition) is not None:
        return None
    is_path = parameter.location == ParameterLocation.PATH
    prefix, separator = (
        path_array_delimiters(definition) if is_path else ("", array_separator(definition, parameter.location))
    )
    if isinstance(value, list):
        items = [str(item) if isinstance(item, str) else item for item in value]
    elif separator is None or not isinstance(value, str):
        return None
    elif isinstance(value, DelimitedValue):
        items = [unquote(item) for item in value.encoded.split(WIRE_DELIMITERS.get(separator, quote(separator)))]
    else:
        items = [unquote(item) if is_path else item for item in str(value).removeprefix(prefix).split(separator)]
    coerced = [
        coerce_wire_string(item, types) if isinstance(item, str) and "string" not in types else item
        for item, types in zip(items, _array_item_types(schema, len(items)), strict=True)
    ]
    return [item if number is None else number for item, number in zip(items, coerced, strict=True)]


def wire_items_are_valid(
    items: list[str], is_valid: Callable[[object], bool], schema: JsonSchema, *, inner_separator: str | None
) -> bool:
    """Whether a server reading array items off the wire, split again on `inner_separator`, gets a valid array."""
    if inner_separator is None and is_valid(items):
        return True
    if inner_separator is not None:
        return _inner_arrays_are_valid([item.split(inner_separator) for item in items], is_valid, schema)
    # Items arrive as text, so `18` is the wire form of `[18]` for an integer array.
    coerced = _coerce_items(items, schema)
    return None not in coerced and numeric_wire_value_is_valid(coerced, is_valid)


def _coerce_items(items: list[str], schema: JsonSchema) -> list[object]:
    """Array items as the types at their positions read them, `None` for those that do not fit."""
    coerced: list[object] = []
    for item, types in zip(items, _array_item_types(schema, len(items)), strict=True):
        value = coerce_wire_string(item, types)
        coerced.append(item if value is None and "string" in types else value)
    return coerced


def array_item_schemas(schema: JsonSchema, count: int) -> list[JsonSchema]:
    """The schema of each of the first `count` array items; tuples give each position its own."""
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    prefix_items, items = resolved.get("prefixItems"), resolved.get("items", {})
    if isinstance(prefix_items, list):
        leading, rest = prefix_items, items
    elif isinstance(items, list):
        leading, rest = items, resolved.get("additionalItems", {})
    else:
        leading, rest = [], items
    schemas = [schema_with_bundle(item, resolved) for item in leading[:count]]
    return schemas + [schema_with_bundle(rest, resolved)] * (count - len(schemas))


def _array_item_types(schema: JsonSchema, count: int) -> list[list[str]]:
    """Types allowed for each of the first `count` array items."""
    schemas = array_item_schemas(schema, count)
    # Items usually share one schema, so its types are read once.
    types = {key: parameter_types(item) for key, item in {id(item): item for item in schemas}.items()}
    return [types[id(item)] for item in schemas]


def _inner_arrays_are_valid(arrays: list[list[str]], is_valid: Callable[[object], bool], schema: JsonSchema) -> bool:
    array_schemas = array_item_schemas(schema, len(arrays))
    # An empty text is an array of one blank item or of none.
    for reading in (arrays, [[] if array == [""] else array for array in arrays]):
        coerced = [
            _coerce_items(array, array_schema) for array, array_schema in zip(reading, array_schemas, strict=True)
        ]
        if is_valid(reading) or (
            not any(None in array for array in coerced) and numeric_wire_value_is_valid(coerced, is_valid)
        ):
            return True
    return False


def xml_null_readings(value: JsonValue, schema: JsonSchema) -> list[JsonValue]:
    """Values a server may read from an XML body holding nulls: from `xsi:nil`, or from the empty element alone."""
    if not _contains_null(value):
        return []
    bundled = schema.get(BUNDLE_STORAGE_KEY) if isinstance(schema, dict) else None
    if isinstance(value, list) and len(value) > 1 and "array" not in _allowed_types(schema, bundled, frozenset()):
        # Several root elements are not an XML document.
        return []
    return [_read_xml_nulls(value, schema, bundled, reads_nil=reads_nil) for reads_nil in (True, False)]


def _contains_null(value: JsonValue) -> bool:
    if isinstance(value, dict):
        return any(_contains_null(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_null(item) for item in value)
    return value is None


def _read_xml_nulls(value: JsonValue, schema: JsonSchema, bundled: object, *, reads_nil: bool) -> JsonValue:
    types = _allowed_types(schema, bundled, frozenset())
    if isinstance(value, list) and "array" not in types and _repeats_null(value):
        # The element is repeated, and a server expecting a single one may read the null.
        value = None
    if value is None:
        return None if reads_nil else _empty_xml_element(types)
    parts = _schema_parts(schema, bundled)
    if isinstance(value, list):
        # Positional items are written like items without a schema.
        items: JsonSchema = next((part["items"] for part in parts if isinstance(part.get("items"), dict)), {})
        return [_read_xml_nulls(item, items, bundled, reads_nil=reads_nil) for item in value]
    if isinstance(value, dict):
        output = {}
        for name, item in value.items():
            subschema = _xml_property(parts, name)
            is_required = any(name in part.get("required", []) for part in parts)
            if item is None and not is_required and not _has_xml_element(subschema, bundled):
                # A null is sent the same way as an absent property.
                continue
            output[name] = _read_xml_nulls(item, subschema, bundled, reads_nil=reads_nil)
        return output
    return value


def _repeats_null(items: list[JsonValue]) -> bool:
    # Nested arrays without a wrapper are written as one flat run of elements.
    return any(item is None or (isinstance(item, list) and _repeats_null(item)) for item in items)


def _empty_xml_element(types: list[str]) -> JsonValue:
    """What a server reads from an empty element, or null if no value of the declared types is written that way."""
    if "string" in types:
        return ""
    if "object" in types:
        return {}
    if "array" in types:
        return []
    return None


def _schema_parts(schema: JsonSchema, bundled: object) -> list[JsonSchemaObject]:
    """The schema, its reference target and combinator branches, nearest first."""
    parts: list[JsonSchemaObject] = []
    pending = [schema]
    while pending:
        part = pending.pop(0)
        if not isinstance(part, dict) or any(part is known for known in parts):
            continue
        parts.append(part)
        pending.append(resolve_bundled_ref(part, bundled))
        for keyword in ("allOf", "anyOf", "oneOf"):
            pending.extend(part.get(keyword, []))
    return parts


def _has_xml_element(schema: JsonSchema, bundled: object) -> bool:
    """Whether a property is written as an element of its own, unlike attributes, text and arrays without a wrapper."""
    hints = {
        key: value
        for part in reversed(_schema_parts(schema, bundled))
        for key, value in (part.get("xml") or {}).items()
    }
    if hints.get("attribute", False) or hints.get("nodeType") in ("attribute", "text", "cdata"):
        return False
    return is_wrapped_xml_array(hints) or "array" not in _allowed_types(schema, bundled, frozenset())


def _xml_property(parts: list[JsonSchemaObject], name: str) -> JsonSchema:
    for part in parts:
        if name in part.get("properties", {}):
            return part["properties"][name]
    return next((part["additionalProperties"] for part in parts if "additionalProperties" in part), {})


@dataclass(frozen=True)
class PathTemplate:
    """A templated path and a pattern that matches the concrete paths it routes."""

    path: str
    pattern: re.Pattern[str]
    names: tuple[str, ...]


def compile_path_template(path: str) -> PathTemplate:
    # `re.split` with a capturing group alternates literal text and parameter names.
    parts = _PATH_PARAMETER.split(path)
    pattern = "".join(re.escape(part) if index % 2 == 0 else "([^/]+)" for index, part in enumerate(parts))
    return PathTemplate(path=path, pattern=re.compile(pattern), names=tuple(parts[1::2]))


def declared_methods(operation: APIOperation, sent_path: str) -> set[str]:
    """Lowercase methods the schema routes to the sent URL, including through templated sibling paths."""
    schema = operation.schema
    methods = {method.lower() for method in schema[operation.path]}
    for path_item, values in _matching_sibling_templates(operation, sent_path):
        for method in path_item:
            if method.lower() in methods:
                continue
            try:
                sibling = path_item[method]
            except InvalidSchema:
                continue
            if _segments_fit_parameters(sibling, values):
                methods.add(method.lower())
    return methods


def sibling_template_declares(operation: APIOperation, sent_path: str, method: str) -> bool:
    """Whether a templated sibling path matching the sent URL declares the method, whatever its parameter schemas."""
    return any(
        method.lower() == declared.lower()
        for path_item, _ in _matching_sibling_templates(operation, sent_path)
        for declared in path_item
    )


def _matching_sibling_templates(
    operation: APIOperation, sent_path: str
) -> Iterator[tuple[APIOperationMap, dict[str, str]]]:
    schema = operation.schema
    for template in schema.path_templates:
        if template.path == operation.path:
            continue
        match = template.pattern.fullmatch(sent_path)
        if match is None:
            continue
        # Routers decode path segments before handing them to the handler.
        values = {name: unquote(value) for name, value in zip(template.names, match.groups(), strict=True)}
        yield schema[template.path], values


def _segments_fit_parameters(operation: APIOperation, values: dict[str, str]) -> bool:
    # A segment the parameter schema rejects may still be routed elsewhere, so the method stays undeclared.
    for parameter in operation.path_parameters:
        value = values.get(parameter.name)
        if value is None:
            continue
        schema = parameter.validation_schema
        validator = make_validator(schema, parameter.adapter.jsonschema_validator_cls)
        if not sent_text_is_valid(value, validator.is_valid, parameter_types(schema)):
            return False
    return True


def is_binary_format(schema: object) -> TypeGuard[Mapping[str, Any]]:
    """Whether the schema is a binary format that accepts any bytes."""
    if not isinstance(schema, Mapping):
        return False
    return schema.get("type") == "string" and schema.get("format") in ("binary", "byte")
