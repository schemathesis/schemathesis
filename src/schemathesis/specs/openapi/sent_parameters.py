"""How servers read the text sent for a parameter."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from schemathesis.core import media_types
from schemathesis.core.jsonschema import (
    make_validator,
    property_schemas,
    resolve_ref_keeping_bundle,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, as_object_schema
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import to_wire_text
from schemathesis.core.transport import find_header
from schemathesis.specs.openapi.serialization import inner_array_separator, sends_members_as_query_parameters
from schemathesis.specs.openapi.utils import (
    allows_container_type,
    array_item_schemas,
    array_separator,
    coerce_wire_string,
    object_pairs_from_text,
    parameter_types,
    parse_json_or_text,
    path_array_delimiters,
    reads_as_null,
    sent_text_is_valid,
    wire_items_are_valid,
)

if TYPE_CHECKING:
    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter


def sent_parameter_reads_as_valid(parameter: OpenApiParameter, container: Mapping[str, object]) -> bool | None:
    """Whether servers read what is sent for a parameter as a valid value; `None` if that is unknown or disputed."""
    try:
        is_valid = parameter.get_validator().is_valid
    except Exception:
        return None
    if parameter.location == ParameterLocation.QUERY:
        reads_as_valid = _query_parameter_reads_as_valid(parameter, container, is_valid)
        # How servers read `in: querystring` with a `schema` is unknown, so invalid text may still be read as valid.
        return reads_as_valid if parameter.definition.get("in") == "query" else reads_as_valid or None
    schema = parameter.validation_schema
    types = parameter_types(schema)
    has_type = _has_top_level_type(schema)
    has_content = "content" in parameter.definition
    value = sent_value(container, parameter.name, parameter.location)
    if parameter.location == ParameterLocation.PATH:
        text = _decoded_path_text(value)
        # Not every server reads a null from a path.
        is_disputed = is_valid(None) and not is_valid(text)
    else:
        # Serialized values keep their wire form alongside the text; the validator takes only plain strings.
        text = str(value)
        # Servers read a blank array as no items or as one blank item.
        is_disputed = has_type and not text and "array" in types and not is_valid([""])
    # Without a type the item and property schemas are unknown, so only the text as a whole tells.
    if not has_type and not has_content and not is_disputed and sent_text_is_valid(text, is_valid, types):
        return True
    if not _text_reads_as_valid(parameter, text, is_valid):
        return False
    # The text fits, but servers differ in how they read a disputed value, a media type or an undeclared type.
    return None if is_disputed or has_content or not has_type else True


def _query_parameter_reads_as_valid(
    parameter: OpenApiParameter, query: Mapping[str, object], is_valid: Callable[[object], bool]
) -> bool | None:
    definition = parameter.definition
    schema = parameter.validation_schema
    value = query.get(parameter.name)
    texts = _query_texts([item for item in (value if isinstance(value, list) else [value]) if item is not None])
    if media_types.is_json_lenient(parameter.content_media_type):
        is_readable = any(is_valid(parse_json_or_text(text)) for text in texts) if texts else not parameter.is_required
        return None if is_readable else False
    if "content" in definition:
        return None
    types = parameter_types(schema)
    if any(sent_text_is_valid(text, is_valid, types) for text in texts):
        return True
    if not _has_top_level_type(schema):
        # Declared members apply even without `type: object`, but text under the parameter's own name may be of any type.
        return None if texts or _query_object_members_read_as_valid(parameter, query) else False
    if not texts and "object" not in types and not parameter.is_required:
        return True
    if "object" in types and _query_object_reads_as_valid(parameter, query, texts, is_valid):
        return True
    reads_as_valid = _query_array_reads_as_valid(parameter, texts, is_valid) if "array" in types else False
    if reads_as_valid is False and "object" in types and _query_object_members_read_as_valid(parameter, query):
        # Members valid on their own may still form an invalid object, e.g. without a required one.
        return None
    return reads_as_valid


def _query_object_reads_as_valid(
    parameter: OpenApiParameter, query: Mapping[str, object], texts: list[str], is_valid: Callable[[object], bool]
) -> bool:
    """Whether a server gets a valid object; `False` if the members belonging to it are unknown."""
    definition = parameter.definition
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    sends_members_apart = sends_members_as_query_parameters(definition)
    if texts:
        if sends_members_apart:
            return False
        separator = array_separator(definition, ParameterLocation.QUERY) or ","
        parsed = _object_from_text(texts[0], schema, explode=False, separator=separator)
        return parsed is not None and is_valid(parsed)
    if sends_members_apart:
        # Other names belong to other parameters, unless the object is a map of them.
        if isinstance(schema.get("additionalProperties"), dict):
            return False
        members = sent_member_texts(parameter, query)
    else:
        prefix = f"{parameter.name}["
        members = {key[len(prefix) : -1]: value for key, value in query.items() if key.startswith(prefix)}
    pairs = [[name, text] for name, value in members.items() for text in _query_texts(value)]
    if not pairs:
        return not parameter.is_required
    return "][" not in "".join(members) and is_valid(_object_from_pairs(pairs, schema))


def _query_array_reads_as_valid(
    parameter: OpenApiParameter, texts: list[str], is_valid: Callable[[object], bool]
) -> bool | None:
    is_blank = texts in ([], [""])
    if is_blank and (not parameter.is_required or is_valid([])):
        # Servers read a blank text as no items or as one blank item.
        return (texts == [""] and is_valid([]) and items_read_as_valid(parameter, texts, is_valid)) or None
    separator = array_separator(parameter.definition, ParameterLocation.QUERY)
    if separator is not None and len(texts) == 1:
        texts = texts[0].split(separator)
    if items_read_as_valid(parameter, texts, is_valid):
        return None if is_blank else True
    inner_separator = inner_array_separator(parameter.definition)
    item_schemas = array_item_schemas(parameter.validation_schema, len(texts))
    if inner_separator is None and any(allows_container_type(schema) for schema in item_schemas):
        # No style defines how arrays and objects are written inside an array.
        return None
    texts = [_without_zero_fraction(text, schema) for text, schema in zip(texts, item_schemas, strict=True)]
    if items_read_as_valid(parameter, texts, is_valid):
        return None
    items = None if inner_separator is not None else _items_read_one_by_one(parameter, texts, item_schemas)
    return None if items is not None and is_valid(items) else False


def _items_read_one_by_one(
    parameter: OpenApiParameter, texts: list[str], schemas: list[JsonSchema]
) -> list[object] | None:
    """Array items of different types, e.g. `1` and `null` for nullable integers; `None` if some item is invalid."""
    validator_cls = parameter.adapter.jsonschema_validator_cls
    # Items usually share one schema, so its validator and types are read once.
    readers = {
        key: (make_validator(schema, validator_cls).is_valid, parameter_types(schema))
        for key, schema in {id(schema): schema for schema in schemas}.items()
    }
    items: list[object] = []
    for text, schema in zip(texts, schemas, strict=True):
        is_valid, types = readers[id(schema)]
        if is_valid(text):
            items.append(text)
        elif reads_as_null(text, is_valid):
            items.append(None)
        elif (coerced := coerce_wire_string(text, types)) is not None:
            items.append(coerced)
        else:
            return None
    return items


def _text_reads_as_valid(parameter: OpenApiParameter, text: str, is_valid: Callable[[object], bool]) -> bool:
    """Whether a server gets a valid value from the text of a path parameter, header or cookie."""
    if media_types.is_json_lenient(parameter.content_media_type):
        return is_valid(parse_json_or_text(text))
    definition = parameter.definition
    schema = parameter.validation_schema
    types = parameter_types(schema)
    is_path = parameter.location == ParameterLocation.PATH
    if not is_path and not _has_top_level_type(schema):
        return True
    style = definition.get("style", "form" if parameter.location == ParameterLocation.COOKIE else "simple")
    explode = definition.get("explode", style == "form")
    prefix, separator = (
        path_array_delimiters(definition) if is_path else ("", array_separator(definition, parameter.location))
    )
    if text.startswith(prefix):
        unprefixed = text[len(prefix) :]
        if sent_text_is_valid(unprefixed, is_valid, types):
            return True
        if "array" in types and separator is not None:
            items = unprefixed.split(separator) if unprefixed or is_path else []
            # Exploded `form` arrays have no separator inside a cookie, so servers may read the text as the only item.
            if items_read_as_valid(parameter, items, is_valid) or (style == "form" and explode and is_valid([text])):
                return True
    if not is_path:
        separator = ","
    elif style == "matrix" and explode:
        # Members of an exploded object take the place of the parameter name.
        prefix = separator = ";"
    if (
        "object" not in types
        or separator is None
        or not text.startswith(prefix)
        or (is_path and "schema" not in definition)
    ):
        return False
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    parsed = _object_from_text(text[len(prefix) :], resolved, explode=explode, separator=separator)
    # Path text that is no object counts as null, which a nullable schema allows.
    return (is_path or parsed is not None) and is_valid(parsed)


def items_read_as_valid(parameter: OpenApiParameter, items: list[str], is_valid: Callable[[object], bool]) -> bool:
    """Whether a server reading the item texts of an array parameter gets a valid array."""
    return wire_items_are_valid(
        items, is_valid, parameter.validation_schema, inner_separator=inner_array_separator(parameter.definition)
    )


def _query_object_members_read_as_valid(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    definition = parameter.definition
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    members = member_schemas(parameter)
    style = definition.get("style", "form")
    if style == "deepObject":
        names = _nested_names(parameter.name, query)
    elif definition.get("explode", style == "form"):
        # Undeclared members are sent as top-level query parameters, which servers read like any other extra one.
        names = set()
    else:
        text = str(query.get(parameter.name) or "")
        pairs = object_pairs_from_text(text, explode=False) if text else []
        if pairs is None:
            return False
        names = {name for name, _ in pairs}
    if _has_forbidden_member(schema, members, names):
        return False
    for name, value in sent_member_texts(parameter, query).items():
        member = members[name]
        if not allows_container_type(member) and not member_reads_as_valid(parameter, member, value):
            return False
    return True


def member_reads_as_valid(parameter: OpenApiParameter, schema: JsonSchema, value: object) -> bool:
    """Whether a server gets a valid value for an object member sent as `value`; `True` if that is unknown."""
    validator = try_make_validator(schema, parameter.adapter.jsonschema_validator_cls)
    texts = [_without_zero_fraction(text, schema) for text in _query_texts(value)]
    # Servers may read any of the repeated values.
    return validator is None or any(
        sent_text_is_valid(text, validator.is_valid, parameter_types(schema)) for text in texts
    )


def query_object_misses_required_member(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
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
    members = member_schemas(parameter)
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


def sent_member_texts(parameter: OpenApiParameter, query: Mapping[str, object]) -> dict[str, object]:
    """Values sent for the declared members of an object query parameter, by member name, as its style writes them."""
    members = member_schemas(parameter)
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


def member_schemas(parameter: OpenApiParameter) -> dict[str, JsonSchema]:
    schema = parameter.validation_schema
    return property_schemas(resolve_ref_keeping_bundle(schema)) if isinstance(schema, dict) else {}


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


def _object_from_text(
    text: str, schema: dict[str, Any], *, explode: bool, separator: str = ","
) -> dict[str, object] | None:
    """An object sent as one text, as a server reads it."""
    if not text:
        return {}
    pairs = object_pairs_from_text(text, explode=explode, separator=separator)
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


def _query_texts(value: object) -> list[str]:
    return [str(to_wire_text(item)) for item in (value if isinstance(value, list) else [value])]


def _without_zero_fraction(text: str, schema: JsonSchema) -> str:
    """Write a whole number like `1.0` as `1` for an integer schema, since many servers read it as an integer."""
    types = parameter_types(schema)
    if "integer" not in types or "number" in types or "string" in types:
        return text
    number = coerce_wire_string(text, ["number"])
    return str(int(number)) if isinstance(number, float) and number.is_integer() else text


def path_text(parameter: OpenApiParameter, value: object) -> str:
    """A path value as the server reads it, without the text its style puts in front."""
    prefix, _ = path_array_delimiters(parameter.definition)
    return _decoded_path_text(value).removeprefix(prefix)


def _decoded_path_text(value: object) -> str:
    # Only text is stored percent-encoded, and `unquote` keeps `str` subclasses, which the validator rejects.
    return unquote(str(value)) if isinstance(value, str) else to_wire_text(value)


def sent_value(container: Mapping[str, object], name: str, location: ParameterLocation) -> object:
    if location == ParameterLocation.HEADER:
        return find_header(container.items(), name)
    return container.get(name)


def _has_top_level_type(schema: JsonSchema) -> bool:
    """Whether the schema tells how to read a text; under `anyOf` and alike, item and property schemas are unknown."""
    return "type" in resolve_ref_keeping_bundle(as_object_schema(schema))
