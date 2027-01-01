"""How servers read the text sent for a parameter."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Set
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from schemathesis.core import media_types
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    bundled_target,
    collect_object_properties,
    iter_composed,
    make_validator,
    resolve_ref_keeping_bundle,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.bundler import without_bundle
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, as_object_schema
from schemathesis.core.mutations import Mutation, OperatorKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import query_value_as_sent, to_wire_text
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
    import jsonschema_rs

    from schemathesis.specs.openapi.adapter.parameters import OpenApiParameter


def sent_parameter_reads_as_valid(
    parameter: OpenApiParameter, container: Mapping[str, object], validator: jsonschema_rs.Validator | None = None
) -> bool | None:
    """Whether servers read what is sent for a parameter as a valid value; `None` if that is unknown or disputed.

    `validator` replaces the one of the parameter.
    """
    try:
        is_valid = (validator or parameter.get_validator()).is_valid
    except Exception:
        return None
    if parameter.location == ParameterLocation.QUERY:
        reads_as_valid = _query_parameter_reads_as_valid(parameter, container, is_valid)
        # How servers read `in: querystring` with a `schema` is unknown, so invalid text may still be read as valid.
        return reads_as_valid if parameter.definition.get("in") == "query" else reads_as_valid or None
    schema = parameter.validation_schema
    types = parameter_types(schema)
    has_type = _tells_how_to_read_text(schema)
    has_content = "content" in parameter.definition
    value = _sent_value(container, parameter.name, parameter.location)
    if parameter.location == ParameterLocation.PATH:
        text = _decoded_path_text(value)
        # Not every server reads a null from a path.
        is_disputed = is_valid(None) and not is_valid(text)
    elif value is None:
        if has_type and "object" in types and parameter.definition.get("style") == "cookie":
            return _cookie_members_read_as_valid(parameter, container, is_valid)
        return not parameter.is_required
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


def is_invalid_as_sent(
    parameter: OpenApiParameter,
    container: Mapping[str, object],
    mutations: Iterable[Mutation],
    validator: jsonschema_rs.Validator | None = None,
) -> bool:
    """Whether what is sent for a parameter is invalid however servers read it; `mutations` settle unknown readings."""
    reads_as_valid = sent_parameter_reads_as_valid(parameter, container, validator)
    if reads_as_valid is not None:
        return not reads_as_valid
    # Undeclared members are sent as separate parameters of any text.
    sends_members_apart = _sends_members_apart(parameter)
    # Other types arrive as a string that reads as a one-element array, and an empty value is sent as no value.
    return any(
        changes_parameter(mutation, parameter)
        and mutation.operator != OperatorKind.CHANGE_TYPE
        and "required" not in mutation.keywords
        and not ("additionalProperties" in mutation.keywords and len(mutation.path) == 1 and sends_members_apart)
        for mutation in mutations
    )


def readings_of_any_text(parameter: OpenApiParameter) -> list[JsonSchemaObject]:
    """Values servers may read from any text sent for a parameter.

    A schema that accepts all values of one reading accepts every text.
    """
    definition = parameter.definition
    schema = parameter.validation_schema
    has_type = "type" in resolve_ref_keeping_bundle(as_object_schema(schema))
    if "content" in definition and not (has_type and "string" in parameter_types(schema)):
        # Text in a media type may hold a value of any type; generation never replaces a declared `string` with another.
        return [{}]
    is_path = parameter.location == ParameterLocation.PATH
    # An empty path parameter makes a URL of another operation.
    readings: list[JsonSchemaObject] = [{"type": "string", "minLength": 1 if is_path else 0}]
    separator = path_array_delimiters(definition)[1] if is_path else array_separator(definition, parameter.location)
    # Query arrays without a separator repeat the parameter for each item, so at least one item is sent.
    is_repeated = parameter.location == ParameterLocation.QUERY and separator is None
    if has_type and (separator is not None or is_repeated) and inner_array_separator(definition) is None:
        readings.append({"type": "array", "items": {"type": "string"}, "minItems": 1 if is_path or is_repeated else 0})
    return readings


def changes_parameter(mutation: Mutation, parameter: OpenApiParameter) -> bool:
    # Mutations of an object member are named after it, and their path starts at the parameter that holds it.
    name = mutation.path[0] if mutation.path else mutation.parameter
    return mutation.parameter_location == parameter.location and name == parameter.name


def _query_parameter_reads_as_valid(
    parameter: OpenApiParameter, query: Mapping[str, object], is_valid: Callable[[object], bool]
) -> bool | None:
    definition = parameter.definition
    schema = parameter.validation_schema
    value = query.get(parameter.name)
    texts = query_texts(value)
    if media_types.is_json_lenient(parameter.content_media_type):
        is_readable = any(is_valid(parse_json_or_text(text)) for text in texts) if texts else not parameter.is_required
        return None if is_readable else False
    types = parameter_types(schema)
    if texts == [""] and not allows_container_type(schema) and "string" not in types and not parameter.is_required:
        # Servers read a blank text as an absent value.
        return None
    # Servers pick one of the repeated values for a parameter that is no array.
    reads_one_text = any(sent_text_is_valid(text, is_valid, types) for text in texts)
    if "content" in definition:
        if definition["in"] == "query" and not allows_container_type(schema) and (texts or parameter.is_required):
            return None if reads_one_text else False
        # The whole query is the one `querystring` parameter, so a form in it is read as an object.
        is_form = parameter.content_media_type == "application/x-www-form-urlencoded"
        return True if is_form and is_valid(_bracketed_members(parameter, query, _member_schemas(parameter))) else None
    if reads_one_text and (len(texts) == 1 or "array" not in types or not _tells_how_to_read_text(schema)):
        return True
    if not _tells_how_to_read_text(schema):
        if not texts:
            members = _bracketed_members(parameter, query, {parameter.name: schema}).get(parameter.name)
            if members is not None and is_valid(members):
                return True
        # Declared members apply even without `type: object`, but text under the parameter's name may be of any type.
        return False if not texts and _query_object_reads_as_valid(parameter, query, texts, is_valid) is False else None
    if not texts and "object" not in types and not parameter.is_required:
        return True
    reads_as_object: bool | None = False
    if "object" in types:
        if _has_invalid_nested_member(parameter, query):
            return False
        reads_as_object = _query_object_reads_as_valid(parameter, query, texts, is_valid)
        if reads_as_object is True:
            return True
    reads_as_valid = _query_array_reads_as_valid(parameter, texts, is_valid) if "array" in types else False
    # Members valid on their own may still form an invalid object, e.g. with too many of them.
    if reads_as_valid is False and (
        reads_one_text or (reads_as_object is None and not _query_object_misses_required_member(parameter, query))
    ):
        return None
    return reads_as_valid


def _cookie_members_read_as_valid(
    parameter: OpenApiParameter, cookies: Mapping[str, object], is_valid: Callable[[object], bool]
) -> bool | None:
    """Whether an exploded object sent as one cookie per member is valid."""
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    if isinstance(schema.get("additionalProperties"), dict) or any(
        _nested_names(name, cookies) for name in _member_schemas(parameter)
    ):
        # Any other cookie may be a member, and no style defines how members of members are sent.
        return None
    pairs = [[name, str(text)] for name, text in _sent_member_texts(parameter, cookies).items()]
    return is_valid(_object_from_pairs(pairs, schema)) if pairs else not parameter.is_required


def _bracketed_members(
    parameter: OpenApiParameter, query: Mapping[str, object], properties: Mapping[str, JsonSchema]
) -> dict[str, object]:
    """Query values by name, with `name[key]` read back into the object property `name`."""
    texts = {name: query_texts(value) for name, value in query.items()}
    sent = {name: items[0] if len(items) == 1 else items for name, items in texts.items() if items}
    return merge_bracketed_names(
        sent, properties, parameter.adapter.jsonschema_validator_cls, parameter.validation_schema
    )


def _query_object_reads_as_valid(
    parameter: OpenApiParameter, query: Mapping[str, object], texts: list[str], is_valid: Callable[[object], bool]
) -> bool | None:
    """Whether a server gets a valid object; `None` if only its declared members are known to be valid."""
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    declared = _member_schemas(parameter)
    sent = _sent_members(parameter, query)
    if sent is None:
        return False
    sends_members_apart = _sends_members_apart(parameter)
    # Other names belong to other parameters, unless the object is a map of them.
    is_unknown = sends_members_apart and (bool(texts) or isinstance(schema.get("additionalProperties"), dict))
    pairs = [[name, text] for name, value in sent.items() for text in query_texts(value)]
    if not is_unknown and not pairs and not texts and not parameter.is_required:
        return True
    if (
        not is_unknown
        and (pairs or texts)
        and "][" not in "".join(sent)
        and is_valid(_object_from_pairs(pairs, schema))
    ):
        return True
    if _has_forbidden_member(schema, declared, {name.split("]", 1)[0] for name in sent}):
        return False
    for name, value in sent.items():
        member = declared.get(name)
        if (
            member is not None
            and not allows_container_type(member)
            and not _member_reads_as_valid(parameter, member, value)
        ):
            return False
    return None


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
    if not is_path and not _tells_how_to_read_text(schema):
        # Without any type the text is a plain string.
        return types != parameter_types({}) or sent_text_is_valid(text, is_valid, types)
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


def _member_reads_as_valid(parameter: OpenApiParameter, schema: JsonSchema, value: object) -> bool:
    """Whether a server gets a valid value for an object member sent as `value`; `True` if that is unknown."""
    validator = try_make_validator(schema, parameter.adapter.jsonschema_validator_cls)
    texts = [_without_zero_fraction(text, schema) for text in query_texts(value)]
    # Servers may read any of the repeated values.
    return validator is None or any(
        sent_text_is_valid(text, validator.is_valid, parameter_types(schema)) for text in texts
    )


def _query_object_misses_required_member(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    """Whether a required or sent object query parameter is sent without a required member or a valid nested one."""
    definition = parameter.definition
    schema = parameter.validation_schema
    required = resolve_ref_keeping_bundle(as_object_schema(schema)).get("required")
    if parameter_types(schema) != ["object"] or not isinstance(required, list):
        return False
    if definition.get("style", "form") == "form" and definition.get("explode", True):
        if not _sends_members_apart(parameter):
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
    sent = _sent_member_texts(parameter, query)
    return any(name not in sent for name in required)


def _has_invalid_nested_member(parameter: OpenApiParameter, query: Mapping[str, object]) -> bool:
    """Whether a member sent as one parameter per nested value, like `filter[a][x]`, is invalid."""
    sends_members_apart = _sends_members_apart(parameter)
    for name, schema in _member_schemas(parameter).items():
        key = name if sends_members_apart else f"{parameter.name}[{name}]"
        if (
            allows_container_type(schema)
            and _nested_names(key, query)
            and not _nested_member_is_valid(parameter, key, schema, query)
        ):
            return True
    return False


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
    members = _declared_members(resolved)
    names = _nested_names(key, query)
    if _has_forbidden_member(resolved, members, names):
        return False
    return names.issuperset(resolved.get("required", [])) and all(
        _nested_member_is_valid(parameter, f"{key}[{name}]", members[name], query) for name in names & members.keys()
    )


def _sent_members(parameter: OpenApiParameter, container: Mapping[str, object]) -> dict[str, object] | None:
    """Values sent for an object query or cookie parameter by member name; `None` if its text is no object."""
    definition = parameter.definition
    style = definition.get("style", "form")
    sent: Mapping[str, object]
    if style == "deepObject" and parameter.name not in container:
        prefix = f"{parameter.name}["
        sent = {key[len(prefix) : -1]: value for key, value in container.items() if key.startswith(prefix)}
    elif style in ("form", "cookie") and definition.get("explode", True):
        sent = {name: container[name] for name in _member_schemas(parameter) if name in container}
    else:
        text = next(iter(query_texts(container.get(parameter.name))), "")
        separator = array_separator(definition, ParameterLocation.QUERY) or ","
        pairs = object_pairs_from_text(text, explode=False, separator=separator) if text else []
        if pairs is None:
            return None
        sent = dict(pairs)
    # Repeated names hold list values, and an empty list sends nothing.
    return {
        name: value[0] if isinstance(value, list) and len(value) == 1 else value
        for name, value in sent.items()
        if value != []
    }


def _sends_members_apart(parameter: OpenApiParameter) -> bool:
    return sends_members_as_query_parameters(
        parameter.definition, ref_siblings_apply=parameter.adapter.ref_siblings_apply
    )


def read_object(
    parameter: OpenApiParameter, container: Mapping[str, object], undeclared: Mapping[str, object] | None = None
) -> object:
    """The object a server gets from the members sent for a query parameter and the `undeclared` ones."""
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    members = {}
    for name, value in {**(undeclared or {}), **(_sent_members(parameter, container) or {})}.items():
        items = [_object_from_pairs([[name, text]], schema)[name] for text in query_texts(value)]
        members[f"{parameter.name}[{name}]"] = items[0] if len(items) == 1 else items
    merged = merge_bracketed_names(
        members, {parameter.name: schema}, parameter.adapter.jsonschema_validator_cls, parameter.validation_schema
    )
    return merged.get(parameter.name, {})


def names_of_members(parameter: OpenApiParameter, names: Set[str]) -> set[str]:
    """The `names` that hold members of an object query parameter."""
    if not _sends_members_apart(parameter):
        return {name for name in names if name.startswith(f"{parameter.name}[")}
    members = _member_schemas(parameter)
    return {name for name in names if name.split("[", 1)[0] in members}


def sends_undeclared_members_apart(parameter: OpenApiParameter) -> bool:
    """Whether members an object query parameter does not declare are sent under their own names."""
    schema = resolve_ref_keeping_bundle(as_object_schema(parameter.validation_schema))
    return (
        "object" in parameter_types(schema)
        and schema.get("additionalProperties") is not False
        and _sends_members_apart(parameter)
    )


def _sent_member_texts(parameter: OpenApiParameter, container: Mapping[str, object]) -> dict[str, object]:
    """Values sent for the declared members of an object query or cookie parameter."""
    members = _member_schemas(parameter)
    return {name: value for name, value in (_sent_members(parameter, container) or {}).items() if name in members}


def _member_schemas(parameter: OpenApiParameter) -> dict[str, JsonSchema]:
    return _declared_members(as_object_schema(parameter.validation_schema))


def _declared_members(schema: JsonSchemaObject) -> dict[str, JsonSchema]:
    """Members an object schema declares, `allOf` branches included, each keeping the bundle its references point into."""
    return {name: schema_with_bundle(member, schema) for name, member in collect_object_properties(schema)[0].items()}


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
    properties = _declared_members(schema)
    additional = schema.get("additionalProperties")
    fallback = schema_with_bundle(additional, schema) if isinstance(additional, dict) else {}
    parsed: dict[str, object] = {}
    for key, item in pairs:
        types = parameter_types(properties.get(key, fallback))
        coerced = None if "string" in types else coerce_wire_string(item, types)
        parsed[key] = item if coerced is None else coerced
    return parsed


def query_texts(value: object) -> list[str]:
    sent = query_value_as_sent(value)
    return [str(to_wire_text(item)) for item in (sent if isinstance(sent, list) else [sent]) if item is not None]


def _without_zero_fraction(text: str, schema: JsonSchema) -> str:
    """Write a whole number like `1.0` as `1` for an integer schema, since many servers read it as an integer."""
    types = parameter_types(schema)
    if "integer" not in types or "number" in types or "string" in types:
        return text
    number = coerce_wire_string(text, ["number"])
    return str(int(number)) if isinstance(number, float) and number.is_integer() else text


def _decoded_path_text(value: object) -> str:
    # Only text is stored percent-encoded, and `unquote` keeps `str` subclasses, which the validator rejects.
    return unquote(str(value)) if isinstance(value, str) else to_wire_text(value)


def _sent_value(container: Mapping[str, object], name: str, location: ParameterLocation) -> object:
    if location == ParameterLocation.HEADER:
        return find_header(container.items(), name)
    return container.get(name)


def _tells_how_to_read_text(schema: JsonSchema) -> bool:
    """Whether item and property schemas, if any, are known; under `anyOf` and alike they are not."""
    resolved = resolve_ref_keeping_bundle(as_object_schema(schema))
    if "type" in resolved or not allows_container_type(schema):
        return True
    return parameter_types(schema) == ["object"] and bool(_declared_members(resolved))


def merge_bracketed_names(
    values: Mapping[str, object],
    properties: Mapping[str, JsonSchema],
    validator_cls: type[jsonschema_rs.Validator],
    root_schema: JsonSchema,
) -> dict[str, object]:
    """Read `name[key]` back into the object property `name`, as `deepObject` sends each member under such a name."""
    merged: dict[str, object] = {}
    for wire_name, value in values.items():
        member = deep_object_member(wire_name, properties)
        if member is not None:
            name, key = member
            members = merged.setdefault(name, {})
            if isinstance(members, dict):
                if isinstance(value, list):
                    # Servers read one of the repeated values.
                    schema = as_object_schema(schema_with_bundle(properties[name], root_schema))
                    validator = make_validator(schema, validator_cls)
                    members_validator = make_validator(property_rules(schema), validator_cls)
                    # A value valid alone goes first: `anyOf` may reject members that fit their own schemas.
                    fitting = [item for item in value if validator.is_valid({key: item})] or [
                        item for item in value if members_validator.is_valid({key: item})
                    ]
                    value = fitting[0] if fitting else value
                members[key] = value
                continue
        merged[wire_name] = value
    return merged


def deep_object_member(wire_name: str, properties: Mapping[str, JsonSchema]) -> tuple[str, str] | None:
    """The declared object property and member key that a `deepObject` name like `name[key]` is sent under."""
    name, bracket, rest = wire_name.partition("[")
    if bracket and rest.endswith("]") and wire_name not in properties and name in properties:
        return name, rest[:-1]
    return None


def property_rules(schema: JsonSchemaObject) -> JsonSchemaObject:
    """The part of an object schema that validates property values, whatever other properties are sent.

    Each `allOf` branch is included once, even if many others refer to it.
    """
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    rules: JsonSchemaObject = {
        "allOf": [
            {
                keyword: branch[keyword]
                for keyword in ("properties", "patternProperties", "additionalProperties")
                if keyword in branch
            }
            for branch in iter_composed(schema, bundled, ("allOf",))
        ]
    }
    return rules if bundled is None else {**rules, BUNDLE_STORAGE_KEY: bundled}


def without_property_rules(schema: JsonSchemaObject, names: Collection[str]) -> JsonSchemaObject:
    """`schema` that accepts any value of its declared properties `names`."""
    if not names:
        return schema
    bundled = schema.get(BUNDLE_STORAGE_KEY) or {}
    nodes = list(iter_composed(schema, bundled, ("allOf",)))
    # Copies replace the originals only under `allOf`: other references need the original rules.
    copy_names = {id(node): f"copy{index}" for index, node in enumerate(nodes)}

    def refer_to_copy(node: JsonSchemaObject) -> JsonSchemaObject:
        return {"$ref": f"#/{BUNDLE_STORAGE_KEY}/{copy_names[id(node)]}"}

    copies: dict[str, JsonSchemaObject] = {}
    for node in nodes:
        copy = without_bundle(node)
        if "properties" in node:
            copy["properties"] = {name: {} if name in names else value for name, value in node["properties"].items()}
        if "allOf" in node:
            copy["allOf"] = [refer_to_copy(branch) if isinstance(branch, dict) else branch for branch in node["allOf"]]
        target = bundled_target(node["$ref"], bundled) if "$ref" in node else None
        if isinstance(target, dict):
            copy.update(refer_to_copy(target))
        copies[copy_names[id(node)]] = copy
    return {**refer_to_copy(schema), BUNDLE_STORAGE_KEY: {**bundled, **copies}}
