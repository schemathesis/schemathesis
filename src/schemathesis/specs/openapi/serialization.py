from __future__ import annotations

import json
from collections.abc import Callable, Generator, Mapping
from functools import partial
from typing import Any
from urllib.parse import quote

import jsonschema_rs

from schemathesis.core import media_types
from schemathesis.core.jsonschema import (
    maybe_resolve_bundled,
    resolve_bundled_root,
    resolve_with_root_bundle,
    schema_with_bundle,
)
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, DelimitedValue, RawQueryString
from schemathesis.core.transforms import to_wire_text
from schemathesis.transport.serialization import Binary, encode_cookie_text

Generated = dict[str, Any]
Definition = dict[str, Any]
DefinitionList = list[Definition]
MapFunction = Callable[[Generated], Generated]

COLLECTION_FORMAT_DELIMITERS = {
    "csv": ",",
    "ssv": " ",
    "tsv": "\t",
    "pipes": "|",
}

# Reserved characters `allowReserved` sends unencoded; `#&=+` would end the query or split the value, so stay encoded.
RESERVED_KEPT_IN_QUERY = ":/?@[]!$'()*,;"


def make_serializer(
    func: Callable[[DefinitionList], Generator[Callable | None, None, None]],
) -> Callable[[DefinitionList], Callable | None]:
    def _wrapper(definitions: DefinitionList) -> Callable | None:
        return _compose(list(func(definitions)))

    return _wrapper


def _compose(functions: list[Callable | None]) -> Callable | None:
    if not functions:
        return None

    def composed(x: Any) -> Any:
        result = x
        for func in reversed(functions):
            if func is not None:
                result = func(result)
        return result

    return composed


def name_as_written(name: object) -> str:
    """A parameter name as the document writes it, in JSON."""
    # YAML 1.1 turns `on` into `true` and numeric names into numbers
    if not isinstance(name, str):
        return jsonschema_rs.canonical.json.to_string(name)
    return name


def _serialize_openapi3(definitions: DefinitionList) -> Generator[Callable | None, None, None]:
    for definition in definitions:
        name = name_as_written(definition["name"])
        if "content" in definition:
            if definition["in"] == "querystring":
                yield from _serialize_querystring_openapi3(name, definition["content"])
            else:
                # https://swagger.io/docs/specification/describing-parameters/#schema-vs-content
                options = iter(definition["content"].keys())
                media_type = next(options, None)
                if media_types.is_json_lenient(media_type):
                    yield to_json(name)
        else:
            location = definition["in"]
            style = definition.get("style")
            explode = definition.get("explode")
            schema = definition.get("schema", {})
            # Only a bare top-level `$ref` makes the default flat extraction ambiguous; inline schemas keep it.
            schema_was_top_ref = False
            if isinstance(schema, dict):
                schema_was_top_ref = isinstance(schema.get("$ref"), str)
                schema = resolve_bundled_root(schema)
                type_ = schema.get("type")
            else:
                type_ = None
            # OpenAPI 3 defaults: `simple` style for path and header, `form` otherwise; `form` and `cookie` explode.
            if style is None:
                style = "simple" if location in ("path", "header") else "form"
            if explode is None:
                explode = style in ("form", "cookie")
            serialize = partial(
                _serialize_location_openapi3,
                name,
                location,
                style=style,
                explode=explode,
                schema=schema,
                schema_was_top_ref=schema_was_top_ref,
                allow_reserved=definition.get("allowReserved") is True,
            )
            container_types = [] if isinstance(type_, str) else _container_types(schema)
            if container_types:
                # The schema allows a container and other values, so the generated value picks the style.
                yield _by_value_shape(
                    name,
                    [(_PYTHON_TYPES[kind], _compose(list(serialize(kind)))) for kind in container_types],
                    _compose(list(serialize(None))),
                )
            else:
                yield from serialize(type_)


_PYTHON_TYPES = {"object": dict, "array": list}


def _container_types(schema: object) -> list[str]:
    """Return container types a schema allows through a `type` list or, without `type`, through its keywords."""
    if not isinstance(schema, dict):
        return []
    type_ = schema.get("type")
    if isinstance(type_, list):
        return [kind for kind in ("object", "array") if kind in type_]
    if type_ is not None:
        return []
    kinds = []
    if "properties" in schema or "additionalProperties" in schema:
        kinds.append("object")
    if "items" in schema or "prefixItems" in schema:
        kinds.append("array")
    return kinds


def _by_value_shape(
    name: str, serializers: list[tuple[type, Callable | None]], fallback: Callable | None
) -> Callable[[Generated], Generated]:
    def _map(item: Generated) -> Generated:
        value = item.get(name)
        for python_type, serializer in serializers:
            if isinstance(value, python_type):
                return serializer(item) if serializer is not None else item
        return fallback(item) if fallback is not None else item

    return _map


def _serialize_location_openapi3(
    name: str,
    location: str,
    type_: str | None,
    *,
    style: str | None,
    explode: bool | None,
    schema: dict[str, Any] | None,
    schema_was_top_ref: bool,
    allow_reserved: bool,
) -> Generator[Callable | None, None, None]:
    if location == "path":
        yield from _serialize_path_openapi3(name, type_, style, explode)
    elif location == "query":
        yield from _serialize_query_openapi3(name, type_, style, explode, schema, schema_was_top_ref, allow_reserved)
    elif location == "header":
        yield from _serialize_header_openapi3(name, type_, explode)
    elif location == "cookie":
        yield from _serialize_cookie_openapi3(name, type_, style, explode)


def _serialize_querystring_openapi3(
    name: str, content: Mapping[str, Any]
) -> Generator[Callable[[Generated], Generated], None, None]:
    options = iter(content.items())
    media_type, media_type_object = next(options, (None, None))
    if media_type is None:
        return

    if media_types.is_form_urlencoded(media_type):
        yield _serialize_querystring_urlencoded(name, media_type_object)
    else:
        yield _serialize_querystring_other_media_type(name, media_type)


def _serialize_querystring_urlencoded(name: str, media_type_object: Any) -> Callable[[Generated], Generated]:
    serializer = _build_urlencoded_serializer(media_type_object)

    def _map(item: Generated) -> Generated:
        payload = item.pop(name, None)
        if payload is None:
            return item
        if isinstance(payload, Mapping):
            serialized = serializer(dict(payload))
            item.update(serialized)
        else:
            _append_raw_query_string(item, str(payload))
        return item

    return _map


def _serialize_querystring_other_media_type(name: str, media_type: str) -> Callable[[Generated], Generated]:
    def _map(item: Generated) -> Generated:
        payload = item.pop(name, None)
        if payload is None:
            return item

        serialized: str | bytes
        if media_types.is_json_lenient(media_type):
            serialized = json.dumps(payload, separators=(",", ":"))
        elif isinstance(payload, Binary):
            serialized = payload.data
        elif isinstance(payload, bytes):
            serialized = payload
        else:
            serialized = str(payload)

        _append_raw_query_string(item, quote(serialized, safe=""))
        return item

    return _map


def _build_urlencoded_serializer(media_type_object: Any) -> Callable[[Generated], Generated]:
    # The adapter package imports this module while it initializes.
    from schemathesis.specs.openapi.adapter.parameters import collect_object_properties

    schema = media_type_object.get("schema", {}) if isinstance(media_type_object, Mapping) else {}
    properties = collect_object_properties(maybe_resolve_bundled(schema))[0] if isinstance(schema, dict) else {}
    encoding = media_type_object.get("encoding", {}) if isinstance(media_type_object, Mapping) else {}
    definitions = []
    if isinstance(properties, Mapping):
        for property_name, property_schema in properties.items():
            definition: dict[str, Any] = {
                "name": property_name,
                "in": "query",
                "schema": schema_with_bundle(property_schema, schema),
            }
            property_encoding = encoding.get(property_name) if isinstance(encoding, Mapping) else None
            if isinstance(property_encoding, Mapping):
                style = property_encoding.get("style", "form")
                definition["style"] = style
                definition["explode"] = property_encoding.get("explode", style == "form")
                definition["allowReserved"] = property_encoding.get("allowReserved", False)
            else:
                definition["style"] = "form"
                definition["explode"] = True
            definitions.append(definition)
    serializer = serialize_openapi3_parameters(definitions)
    return serializer or (lambda x: x)


def _append_raw_query_string(item: Generated, value: str) -> None:
    chunk = value.lstrip("?")
    if not chunk:
        return
    current = item.get(RAW_QUERY_STRING_KEY)
    if isinstance(current, RawQueryString):
        item[RAW_QUERY_STRING_KEY] = RawQueryString(f"{current}&{chunk}")
    else:
        item[RAW_QUERY_STRING_KEY] = RawQueryString(chunk)


def _serialize_path_openapi3(
    name: str, type_: str | None, style: str | None, explode: bool | None
) -> Generator[Callable | None, None, None]:
    if style == "simple":
        if type_ == "object":
            yield simple_object(name, explode=explode)
        if type_ == "array":
            yield delimited_encoded(name, delimiter=",")
    if style == "label":
        if type_ == "object":
            yield label_object(name, explode=explode)
        elif type_ == "array":
            yield label_array(name, explode=explode)
        else:
            yield label_primitive(name)
    if style == "matrix":
        if type_ == "object":
            yield matrix_object(name, explode=explode)
        elif type_ == "array":
            yield matrix_array(name, explode=explode)
        else:
            yield matrix_primitive(name)


def _serialize_query_openapi3(
    name: str,
    type_: str | None,
    style: str | None,
    explode: bool | None,
    schema: dict[str, Any] | None = None,
    schema_was_top_ref: bool = False,
    allow_reserved: bool = False,
) -> Generator[Callable | None, None, None]:
    safe = RESERVED_KEPT_IN_QUERY if allow_reserved else ""
    if type_ == "object":
        yield from _query_object_conversions(name, style, explode, schema, schema_was_top_ref)
    elif type_ is None and _has_object_branch(schema):
        # A branch keeps the type unknown until the value exists, so the value decides.
        for func in _query_object_conversions(name, style, explode, schema, schema_was_top_ref):
            yield _only_for_objects(func, name)
    elif type_ == "array" and explode is False:
        if style == "pipeDelimited":
            yield delimited_encoded(name, delimiter="|", safe=safe)
        if style == "spaceDelimited":
            yield delimited_encoded(name, delimiter=" ", safe=safe)
        if style is None or style == "form":  # "form" is the default style
            yield delimited_encoded(name, delimiter=",", safe=safe)
    elif allow_reserved:
        yield reserved_kept(name)


def _only_for_objects(map_function: Callable, name: str) -> Callable:
    def _map(item: Generated) -> Generated:
        return map_function(item) if isinstance(item.get(name), dict) else item

    return _map


def _has_object_branch(schema: dict[str, Any] | None) -> bool:
    """Return True when `anyOf`/`oneOf`/`allOf` offers an object shape."""
    if not isinstance(schema, dict):
        return False
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword) or []:
            if not isinstance(branch, dict):
                continue
            resolved = resolve_with_root_bundle(branch, schema)
            branch_type = resolved.get("type")
            if branch_type == "object" or (isinstance(branch_type, list) and "object" in branch_type):
                return True
            if "properties" in resolved:
                return True
    return False


def _query_object_conversions(
    name: str,
    style: str | None,
    explode: bool | None,
    schema: dict[str, Any] | None,
    schema_was_top_ref: bool,
) -> Generator[Callable, None, None]:
    is_nested = _is_nested_object(schema, schema_was_top_ref)
    if style == "deepObject":
        if is_nested:
            yield nested_object(name)
        else:
            yield deep_object(name)
    if style is None or style == "form":
        if explode is False:
            yield comma_delimited_object(name)
        if explode:
            if is_nested:
                yield nested_object(name)
            else:
                yield extracted_object(name)


def sends_members_as_query_parameters(definition: Mapping[str, Any]) -> bool:
    """Whether a query object parameter is sent as one top-level parameter per member."""
    schema = definition.get("schema")
    return (
        definition.get("in") == "query"
        and definition.get("style", "form") == "form"
        and definition.get("explode", True) is True
        # `content` parameters have no `schema` and are sent as one encoded value
        and isinstance(schema, dict)
        and not _is_nested_object(resolve_bundled_root(schema), isinstance(schema.get("$ref"), str))
    )


def _is_nested_object(schema: dict[str, Any] | None, schema_was_top_ref: bool) -> bool:
    # OpenAPI defines no style for nested objects, so only a bare top-level `$ref` gets recursive brackets.
    return schema_was_top_ref and _schema_has_nested_object_properties(schema)


def _schema_has_nested_object_properties(schema: dict[str, Any] | None) -> bool:
    """Return True when at least one property in `schema` resolves to a nested object."""
    if not isinstance(schema, dict):
        return False
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return False
    for property_schema in properties.values():
        if not isinstance(property_schema, dict):
            continue
        resolved = resolve_with_root_bundle(property_schema, schema)
        property_type = resolved.get("type")
        if property_type == "object":
            return True
        if isinstance(property_type, list) and "object" in property_type:
            return True
        if isinstance(resolved, dict) and "properties" in resolved:
            return True
    return False


def _serialize_header_openapi3(
    name: str, type_: str | None, explode: bool | None
) -> Generator[Callable | None, None, None]:
    # Header values become strings so they can be validated later
    yield to_string(name)
    # Headers always use the comma-separated `simple` style
    if type_ == "array":
        yield delimited(name, delimiter=",")
    if type_ == "object":
        if explode is False:
            yield comma_delimited_object(name)
        if explode:
            yield delimited_object(name)


def _serialize_cookie_openapi3(
    name: str, type_: str | None, style: str | None, explode: bool | None
) -> Generator[Callable | None, None, None]:
    if type_ == "array":
        # An exploded `cookie`-style array repeats the cookie for each item
        yield cookie_array(name, delimiter=f"; {name}=" if style == "cookie" and explode else ",")
    elif type_ == "object":
        if style == "cookie" and explode:
            yield extracted_object(name, stringify=True)
        else:
            yield simple_object(name, explode=explode, encode=encode_cookie_text)
    else:
        yield to_string(name)


def inner_array_separator(definition: Mapping[str, Any]) -> str | None:
    """The text joining items of each inner array in a Swagger 2.0 array of arrays, if the parameter is one."""
    items = definition.get("items")
    if isinstance(items, dict) and items.get("type") == "array":
        return COLLECTION_FORMAT_DELIMITERS.get(items.get("collectionFormat", "csv"), ",")
    return None


def _serialize_swagger2(definitions: DefinitionList) -> Generator[Callable | None, None, None]:
    for definition in definitions:
        name = name_as_written(definition["name"])
        location = definition["in"]
        collection_format = definition.get("collectionFormat", "csv")
        type_ = definition.get("type")
        if location == "header":
            # Header values become strings so they can be validated later
            yield to_string(name)
        if type_ in ("array", "object"):
            outer = COLLECTION_FORMAT_DELIMITERS.get(collection_format)
            inner = inner_array_separator(definition)
            if inner is not None and (outer is not None or location == "formData"):
                yield delimited_nested(name, outer=outer, inner=inner)
            elif outer is None:
                continue
            elif location in ("query", "path"):
                yield delimited_encoded(name, delimiter=outer)
            else:
                yield delimited(name, delimiter=outer)


serialize_openapi3_parameters = make_serializer(_serialize_openapi3)
serialize_swagger2_parameters = make_serializer(_serialize_swagger2)


def conversion(func: Callable[..., None]) -> Callable:
    def _wrapper(name: str, **kwargs: Any) -> MapFunction:
        def _map(item: Generated) -> Generated:
            if name in (item or {}):
                func(item, name, **kwargs)
            return item

        return _map

    return _wrapper


def make_delimited(data: dict[str, Any] | None) -> str:
    return ",".join(f"{key}={to_wire_text(value)}" for key, value in force_dict(data or {}).items())


def force_iterable(value: object) -> list | tuple:
    """Wrap a scalar in a list; negative tests may put one where a collection is declared."""
    if isinstance(value, (tuple, list)):
        return value
    return [value]


def force_dict(value: object) -> dict:
    """Wrap a non-dict value under an empty key; negative tests may put one where an object is declared."""
    if isinstance(value, dict):
        return value
    return {"": value}


@conversion
def to_json(item: Generated, name: str) -> None:
    item[name] = json.dumps(item[name])


@conversion
def delimited(item: Generated, name: str, delimiter: str) -> None:
    values = force_iterable(item[name] if item[name] is not None else ())
    item[name] = delimiter.join(to_wire_text(value) for value in values)


# Comma and pipe stay literal in URLs; whitespace delimiters need percent-encoding.
_WIRE_DELIMITERS = {",": ",", "|": "|", " ": "%20", "\t": "%09"}


@conversion
def delimited_encoded(item: Generated, name: str, delimiter: str, safe: str = "") -> None:
    """Join query/path items, percent-encoding each but keeping the delimiter literal and splittable."""
    values = [to_wire_text(value) for value in force_iterable(item[name] if item[name] is not None else ())]
    logical = delimiter.join(values)
    wire = _WIRE_DELIMITERS.get(delimiter, quote(delimiter, safe=""))
    encoded = wire.join(quote(value, safe=safe) for value in values)
    item[name] = DelimitedValue(logical, encoded)


def _with_reserved_kept(value: object) -> object:
    # `%` is always encoded, so a generated `%41` reaches the server as itself, not as `A`.
    if isinstance(value, str) and not isinstance(value, DelimitedValue):
        return DelimitedValue(value, quote(value, safe=RESERVED_KEPT_IN_QUERY))
    return value


@conversion
def reserved_kept(item: Generated, name: str) -> None:
    """`allowReserved`: string values, alone or in an exploded array, keep reserved characters unencoded."""
    value = item[name]
    if isinstance(value, list):
        item[name] = [_with_reserved_kept(element) for element in value]
    else:
        item[name] = _with_reserved_kept(value)


def inner_array_text(value: object, separator: str) -> str:
    return separator.join(map(to_wire_text, force_iterable(value)))


@conversion
def delimited_nested(item: Generated, name: str, *, outer: str | None, inner: str) -> None:
    """Join each inner array, then the resulting texts; without `outer` they stay separate values."""
    raw = item[name] if item[name] is not None else ()
    texts = [inner_array_text(element, inner) for element in force_iterable(raw)]
    item[name] = texts if outer is None else outer.join(texts)


@conversion
def deep_object(item: Generated, name: str) -> None:
    """`deepObject` style: `id={"role": "admin"}` becomes `id[role]=admin`."""
    generated = item.pop(name)
    # An empty object expands to nothing, so the parameter is omitted.
    if generated or isinstance(generated, dict):
        for key, value in force_dict(generated).items():
            item.update(expanded_member(f"{name}[{key}]", value))
    else:
        item[name] = ""


@conversion
def comma_delimited_object(item: Generated, name: str) -> None:
    item[name] = ",".join(map(to_wire_text, sum((force_dict(item[name] or {})).items(), ())))


@conversion
def delimited_object(item: Generated, name: str) -> None:
    item[name] = make_delimited(item[name])


@conversion
def extracted_object(item: Generated, name: str, stringify: bool = False) -> None:
    """Merge the object's properties into the parent as separate parameters."""
    generated = item.pop(name)
    # An empty object expands to nothing, so the parameter is omitted.
    if isinstance(generated, dict):
        for key, value in generated.items():
            # A declared parameter of the same name keeps its own value.
            for expanded_key, expanded_value in expanded_member(key, value).items():
                item.setdefault(expanded_key, to_wire_text(expanded_value) if stringify else expanded_value)
    else:
        item[name] = ""


def expanded_member(key: str, value: object) -> dict[str, object]:
    # A nested object has no wire form of its own, so it expands into bracketed keys.
    if isinstance(value, dict) and value:
        flat: dict[str, object] = {}
        _flatten_nested(value, key, flat)
        return flat
    return {key: value}


@conversion
def nested_object(item: Generated, name: str) -> None:
    """Recursive brackets: `request={"pagination": {"page": 1}}` becomes `request[pagination][page]=1`."""
    generated = item.pop(name)
    # An empty object expands to nothing, so the parameter is omitted.
    if generated == {}:
        return
    if not generated:
        item[name] = ""
        return
    if not isinstance(generated, dict):
        item[name] = generated
        return
    flat: dict[str, Any] = {}
    _flatten_nested(generated, name, flat)
    item.update(flat)


def _flatten_nested(value: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(value, dict):
        if not value:
            out[prefix] = ""
            return
        for key, child in value.items():
            _flatten_nested(child, f"{prefix}[{key}]", out)
    elif isinstance(value, (list, tuple)):
        if not value:
            out[prefix] = ""
            return
        for index, child in enumerate(value):
            _flatten_nested(child, f"{prefix}[{index}]", out)
    else:
        out[prefix] = value


def _quote_all(value: str) -> str:
    return quote(value, safe="")


def _styled(tokens: list[tuple[str, str]], encode: Callable[[str], str] = _quote_all) -> DelimitedValue:
    """Render `(delimiter, value)` pairs, keeping each style delimiter literal and encoding each value."""
    logical = "".join(delimiter + value for delimiter, value in tokens)
    encoded = "".join(delimiter + encode(value) for delimiter, value in tokens)
    return DelimitedValue(logical, encoded)


def _joined(
    prefix: str, delimiter: str, values: list[str], encode: Callable[[str], str] = _quote_all
) -> DelimitedValue | str:
    """Join values after `prefix`; an empty collection renders as nothing."""
    if not values:
        return ""
    return _styled([(prefix if index == 0 else delimiter, value) for index, value in enumerate(values)], encode)


def _array_items(value: object) -> list[str]:
    return [to_wire_text(item) for item in force_iterable(value if value is not None else ())]


def _object_pairs(value: object) -> list[tuple[str, str]]:
    return [(str(key), to_wire_text(item)) for key, item in force_dict(value if value is not None else {}).items()]


def _object_flat(value: object) -> list[str]:
    return [part for pair in _object_pairs(value) for part in pair]


def _object_exploded(
    value: object, prefix: str, delimiter: str, encode: Callable[[str], str] = _quote_all
) -> DelimitedValue | str:
    pairs = _object_pairs(value)
    if not pairs:
        return ""
    tokens: list[tuple[str, str]] = []
    for index, (key, item) in enumerate(pairs):
        tokens.append((prefix if index == 0 else delimiter, key))
        tokens.append(("=", item))
    return _styled(tokens, encode)


@conversion
def simple_object(item: Generated, name: str, explode: bool | None, encode: Callable[[str], str] = _quote_all) -> None:
    """`simple` style: `{"role": "admin", "id": 5}` becomes `role=admin,id=5` exploded, `role,admin,id,5` otherwise."""
    if explode:
        item[name] = _object_exploded(item[name], "", ",", encode)
    else:
        item[name] = _joined("", ",", _object_flat(item[name]), encode)


@conversion
def cookie_array(item: Generated, name: str, delimiter: str) -> None:
    item[name] = _joined("", delimiter, _array_items(item[name]), encode_cookie_text)


@conversion
def label_primitive(item: Generated, name: str) -> None:
    """`label` style: `5` becomes `.5`."""
    new = item[name]
    if new is not None:
        item[name] = _styled([(".", to_wire_text(new))])
    else:
        item[name] = ""


@conversion
def label_array(item: Generated, name: str, explode: bool | None) -> None:
    """`label` style: `[3, 4, 5]` becomes `.3.4.5` exploded, `.3,4,5` otherwise."""
    item[name] = _joined(".", "." if explode else ",", _array_items(item[name]))


@conversion
def label_object(item: Generated, name: str, explode: bool | None) -> None:
    """`label` style: `{"role": "admin", "id": 5}` becomes `.role=admin.id=5` exploded, `.role,admin,id,5` otherwise."""
    if explode:
        item[name] = _object_exploded(item[name], ".", ".")
    else:
        item[name] = _joined(".", ",", _object_flat(item[name]))


@conversion
def matrix_primitive(item: Generated, name: str) -> None:
    """`matrix` style: `id=5` becomes `;id=5`."""
    new = item[name]
    if new is not None:
        item[name] = _styled([(f";{name}=", to_wire_text(new))])
    else:
        item[name] = ""


@conversion
def matrix_array(item: Generated, name: str, explode: bool | None) -> None:
    """`matrix` style: `id=[3, 4]` becomes `;id=3;id=4` exploded, `;id=3,4` otherwise."""
    item[name] = _joined(f";{name}=", f";{name}=" if explode else ",", _array_items(item[name]))


@conversion
def matrix_object(item: Generated, name: str, explode: bool | None) -> None:
    """`matrix` style: `id={"role": "admin"}` becomes `;role=admin` exploded, `;id=role,admin` otherwise."""
    if explode:
        item[name] = _object_exploded(item[name], ";", ";")
    else:
        item[name] = _joined(f";{name}=", ",", _object_flat(item[name]))


@conversion
def to_string(item: Generated, name: str) -> None:
    item[name] = to_wire_text(item[name])
