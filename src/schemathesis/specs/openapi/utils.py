from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from packaging import version

from schemathesis.core import string_to_boolean
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    make_validator,
    resolve_bundled_ref,
    resolve_bundled_root,
    schema_with_bundle,
)
from schemathesis.core.jsonschema.types import (
    ALL_TYPES,
    JsonSchema,
    JsonSchemaObject,
    as_object_schema,
    get_type,
    to_json_type_name,
)
from schemathesis.core.parameters import ParameterLocation
from schemathesis.specs.openapi.serialization import COLLECTION_FORMAT_DELIMITERS

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation, APIOperationMap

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
    return get_type(schema)


def _allowed_types(schema: JsonSchema, bundled: object, references: frozenset[str]) -> list[str]:
    if isinstance(schema, dict) and "type" not in schema:
        if "enum" in schema:
            return [to_json_type_name(value) for value in schema["enum"]]
        if "const" in schema:
            return [to_json_type_name(schema["const"])]
        reference = schema.get("$ref")
        # A reference seen before is a cycle, which allows whatever the keywords next to it allow.
        if isinstance(reference, str) and reference not in references:
            target = resolve_bundled_ref(schema, bundled)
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
    return get_type(schema)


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


def numeric_wire_value_is_valid(coerced: int | float | list[int | float], is_valid: Callable[[object], bool]) -> bool:
    # Values like `nan` or `1e400` parse as non-finite floats that servers may read as numbers.
    values = coerced if isinstance(coerced, list) else [coerced]
    return any(isinstance(value, float) and not math.isfinite(value) for value in values) or is_valid(coerced)


def reads_as_null(text: str, is_valid: Callable[[object], bool]) -> bool:
    """Frameworks read the text `null` or a blank one into a nullable parameter as null."""
    return (text.lower() == "null" or not text.strip()) and is_valid(None)


def sent_text_is_valid(text: str, is_valid: Callable[[object], bool], expected_types: list[str]) -> bool:
    """Whether a server reading `text` off the wire gets a value `is_valid` accepts."""
    if is_valid(text) or reads_as_null(text, is_valid):
        return True
    coerced = coerce_wire_string(text, expected_types)
    return coerced is not None and numeric_wire_value_is_valid(coerced, is_valid)


_QUERY_ARRAY_SEPARATORS = {"form": ",", "pipeDelimited": "|", "spaceDelimited": " "}
_SPLIT_LOCATIONS = (ParameterLocation.QUERY, ParameterLocation.PATH, ParameterLocation.HEADER)


def array_separator(definition: JsonSchemaObject, location: ParameterLocation) -> str | None:
    """The text joining items of an array parameter sent as one value, if any."""
    if "type" in definition:
        # Swagger 2.0 joins items with `collectionFormat`; nested arrays are split twice.
        items = definition.get("items")
        if location in _SPLIT_LOCATIONS and not (isinstance(items, dict) and items.get("type") == "array"):
            return COLLECTION_FORMAT_DELIMITERS.get(definition.get("collectionFormat", "csv"))
        return None
    if location == ParameterLocation.HEADER:
        return ","
    if location == ParameterLocation.PATH and definition.get("style", "simple") == "simple":
        return ","
    if location == ParameterLocation.QUERY:
        style = definition.get("style", "form")
        if not definition.get("explode", style == "form"):
            return _QUERY_ARRAY_SEPARATORS.get(style)
    return None


def wire_items_are_valid(items: list[str], is_valid: Callable[[object], bool], schema: JsonSchema) -> bool:
    if is_valid(items):
        return True
    # Items arrive as text, so `18` is the wire form of `[18]` for an integer array.
    resolved = resolve_bundled_root(as_object_schema(schema))
    item_types = parameter_types(schema_with_bundle(resolved.get("items", {}), resolved))
    coerced = [coerce_wire_string(item, item_types) for item in items]
    numbers = [value for value in coerced if value is not None]
    return len(numbers) == len(coerced) and numeric_wire_value_is_valid(numbers, is_valid)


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
