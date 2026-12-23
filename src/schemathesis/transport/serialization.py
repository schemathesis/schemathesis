from __future__ import annotations

import json
import re
from io import StringIO
from typing import TYPE_CHECKING, Any
from unicodedata import normalize
from urllib.parse import quote, unquote

from schemathesis.core import Body
from schemathesis.core.deserialization import SSE_LINE_RE
from schemathesis.core.errors import UnboundPrefix
from schemathesis.core.jsonschema.resolver import Resolver, make_root_resolver, resolve_reference_with_uri
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue
from schemathesis.core.parameters import DelimitedValue, EncodedPath
from schemathesis.core.transforms import to_wire_string, to_wire_text, transform

# RFC 6265 cookie-octets, minus `%` so an encoded value decodes back unambiguously.
COOKIE_SAFE_CHARACTERS = "".join(chr(code) for code in range(0x21, 0x7F) if chr(code) not in '",;\\%')
# Characters outside RFC 6265 cookie-octets that servers read as a delimiter or drop the cookie over.
_COOKIE_UNSAFE_CHARACTER = re.compile(r'[\x00-\x20\x7f";\\]')


def encode_cookie_text(value: str) -> str:
    """Percent-encode `value` if it holds a character that would split or drop the cookie."""
    if _COOKIE_UNSAFE_CHARACTER.search(value):
        # `,` stays: a `form`-style value may hold items joined by it
        return quote(value, safe=COOKIE_SAFE_CHARACTERS + ",")
    return value


def _quote_path_segment(value: str) -> str:
    if value == ".":
        return "%2E"
    if value == "..":
        return "%2E%2E"
    # Percent-encode for path segments (space -> "%20"); "+" is literal in a path, not a space.
    return quote(value, safe="")


def quote_generated(parameters: dict[str, Any], listed: Mapping[str, Collection[str]]) -> dict[str, Any]:
    """Percent-encode generated path values with `%` kept literal: `a%41` reaches the server as `a%41`, not `aA`.

    Values the schema lists, like examples or `enum` members, may be written percent-encoded, so they are unquoted
    first, as in `quote_all`. A later `quote_all` pass leaves the result unchanged.
    """
    for key, value in parameters.items():
        if isinstance(value, DelimitedValue):
            parameters[key] = EncodedPath(value.encoded)
        elif isinstance(value, str):
            parameters[key] = _quote_path_segment(unquote(value) if value in listed.get(key, ()) else value)
    return parameters


def quote_all(parameters: dict[str, Any]) -> dict[str, Any]:
    """Apply URL quotation for all values in a dictionary."""
    # Even though, "." is an unreserved character, it has a special meaning in "." and ".." strings.
    # It will change the path:
    #   - http://localhost/foo/./ -> http://localhost/foo/
    #   - http://localhost/foo/../ -> http://localhost/
    # Which is not desired as we need to test precisely the original path structure.

    for key, value in parameters.items():
        if isinstance(value, EncodedPath):
            # Already fully encoded by a prior pass; re-quoting would collapse delimiters.
            continue
        if isinstance(value, DelimitedValue):
            # Items are already percent-encoded; the delimiter must stay literal.
            parameters[key] = EncodedPath(value.encoded)
        elif isinstance(value, str):
            # Unquote first to keep quoting idempotent for already-escaped inputs.
            # E.g. "%2E" should stay escaped and not become a raw "."
            parameters[key] = _quote_path_segment(unquote(value))
    return parameters


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping

    from schemathesis.generation.case import Case


class Binary(str):
    """A wrapper around `bytes` to resolve OpenAPI and JSON Schema `format` discrepancies.

    Treat `bytes` as a valid type, allowing generation of bytes for OpenAPI `format` values like `binary` or `file`
    that JSON Schema expects to be strings.
    """

    __slots__ = ("data",)

    def __new__(cls, data: bytes) -> Binary:
        return super().__new__(cls)

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __hash__(self) -> int:
        return hash(self.data)

    def __repr__(self) -> str:
        return f"Binary(data={self.data!r})"


# Leaf types that can never hold a binary payload; matched by exact type so subclasses take the full checks.
_SCALAR_TYPES = frozenset({str, int, float, bool, type(None)})


def contains_binary(value: object) -> bool:
    """Check if the value contains any binary payload jsonschema-rs cannot validate."""
    if type(value) in _SCALAR_TYPES:
        return False
    stack = [value]
    while stack:
        item = stack.pop()
        children: Iterable[object]
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            if isinstance(item, (Binary, bytes)):
                return True
            continue
        for child in children:
            if type(child) in _SCALAR_TYPES:
                continue
            if isinstance(child, (dict, list)):
                stack.append(child)
            elif isinstance(child, (Binary, bytes)):
                return True
    return False


def serialize_json(value: Body) -> dict[str, Any]:
    if isinstance(value, bytes):
        # Possible to get via explicit examples, e.g. `externalValue`
        return {"data": value}
    if isinstance(value, Binary):
        # Raw bytes are not JSON; send the same string a nested binary value serializes to.
        return {"json": str(value)}
    if value is None:
        # If the body is `None`, then the app expects `null`, but `None` is also the default value for the `json`
        # argument in `requests.request` and `werkzeug.Client.open` which makes these cases indistinguishable.
        # Therefore we explicitly create such payload
        return {"data": b"null"}
    return {"json": value}


def serialize_json_sequence(value: Body, record_start: str) -> bytes:
    """Encode a list as one compact JSON record per item, and any other value as a single record."""
    if isinstance(value, bytes):
        # Possible to get via explicit examples, e.g. `externalValue`
        return value
    records = value if isinstance(value, list) else [value]
    return "".join(f"{record_start}{json.dumps(record, separators=(',', ':'))}\n" for record in records).encode()


def serialize_event_stream(value: Body) -> bytes:
    """Encode a list as one server-sent event per item and a mapping as a single event; send other values as text."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, dict):
        return _serialize_event(value).encode()
    if isinstance(value, list):
        return "".join(_serialize_event(item) for item in value).encode()
    return to_wire_text(value).encode()


def _serialize_event(event: object) -> str:
    # An item that is not a mapping of fields travels as the event's payload
    fields = event.items() if isinstance(event, dict) else [("data", event)]
    # One line per line of a value: readers join repeated `data` lines with line feeds
    lines = [f"{name}: {line}\n" for name, value in fields for line in SSE_LINE_RE.split(to_wire_text(value))]
    return "".join(lines) + "\n"


def json_sequence_readings(value: object) -> list[object]:
    """Values a server may read from a JSON sequence body: a non-array value is also a one-item array."""
    return [value] if isinstance(value, list) else [value, [value]]


def _replace_binary(value: dict) -> dict:
    return {key: value.data if isinstance(value, Binary) else value for key, value in value.items()}


def serialize_binary(value: Body) -> bytes:
    """Convert the input value to bytes and ignore any conversion errors."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, Binary):
        return value.data
    # Non-bytes values use their JSON text rather than Python's, e.g. `true` and `null`.
    try:
        text = to_wire_text(value)
    except TypeError:
        # Containers holding raw bytes have no JSON text form
        text = str(value)
    return text.encode(errors="ignore")


def serialize_yaml(value: Body) -> dict[str, Any]:
    import yaml

    try:
        from yaml import CSafeDumper as SafeDumper
    except ImportError:
        from yaml import SafeDumper  # type: ignore[assignment]

    if isinstance(value, bytes):
        return {"data": value}
    if isinstance(value, Binary):
        return {"data": value.data}
    if isinstance(value, ((list, dict))):
        value = transform(value, _replace_binary)
    return {"data": yaml.dump(value, Dumper=SafeDumper)}


Primitive = str | int | float | bool | None
DEFAULT_TAG_NAME = "data"


def serialize_xml(case: Case, value: Body) -> dict[str, Any]:
    media_type = case.media_type

    assert media_type is not None

    body = case.operation.get_body_for_media_type(media_type)
    if body is None:
        return serialize_xml_with_schema(value, {}, resource_name=None)
    return serialize_xml_with_schema(value, body.optimized_schema, resource_name=body.resource_name)


def serialize_xml_with_schema(value: Any, schema: JsonSchema, resource_name: str | None) -> dict[str, Any]:
    """Serialize a generated Python object as an XML string.

    Schemas may contain additional information for fine-tuned XML serialization.
    """
    if isinstance(value, bytes):
        return {"data": value}
    # A body written as a boolean has no XML metadata.
    definition: dict[str, Any] = schema if isinstance(schema, dict) else {}
    resolver = make_root_resolver(definition)
    if "$ref" in definition:
        resolver, definition = _resolve_xml_schema(resolver, definition)
    if isinstance(value, ((Binary, str))) and definition.get("format") in ("binary", "file"):
        # Opaque payloads are already the wire representation and have no XML structure to wrap.
        return {"data": value.data if isinstance(value, Binary) else value}
    # A payload schema without a reference has no name to infer
    tag = resource_name if resource_name is not None else DEFAULT_TAG_NAME
    buffer = StringIO()
    # Collect all namespaces to ensure that all child nodes with prefixes have proper namespaces in their parent nodes
    namespace_stack: list[str] = []
    _write_xml(buffer, value, tag, definition, namespace_stack, resolver)
    data = buffer.getvalue()
    return {"data": data.encode("utf8")}


def _resolve_xml_schema(resolver: Resolver, schema: dict[str, Any]) -> tuple[Resolver, dict[str, Any]]:
    """Follow a `$ref` chain to the schema it ends at, keeping the `xml` hints declared along the way."""
    # A hint declared closer to the referencing schema overrides the same hint further down the chain
    xml: dict[str, Any] = {}
    seen: set[str] = set()
    while "$ref" in schema:
        hints = schema.get("xml", {})
        # Next to `$ref`, `nodeType: none` is the default and leaves the node type to the referenced schema
        if hints.get("nodeType") == "none":
            hints = {key: value for key, value in hints.items() if key != "nodeType"}
        xml = {**hints, **xml}
        uri, target_resolver, target = resolve_reference_with_uri(resolver, schema["$ref"])
        # A chain that loops back ends at the last schema before the loop
        if uri in seen:
            break
        seen.add(uri)
        resolver, schema = target_resolver, target
    return resolver, {**schema, "xml": {**schema.get("xml", {}), **xml}}


def _write_xml(
    buffer: StringIO,
    value: JsonValue,
    tag: str,
    schema: dict[str, Any] | None,
    namespace_stack: list[str],
    resolver: Resolver,
) -> None:
    # `tag` is the inferred name; an array's `xml.name` names only its wrapping element, so arrays apply it themselves
    if isinstance(value, list):
        _write_array(buffer, value, tag, schema, namespace_stack, resolver)
        return
    tag = (schema or {}).get("xml", {}).get("name", tag)
    if isinstance(value, dict):
        _write_object(buffer, value, tag, schema, namespace_stack, resolver)
    else:
        _write_primitive(buffer, value, tag, schema, namespace_stack)


def _validate_prefix(options: dict[str, Any], namespace_stack: list[str]) -> None:
    prefix = options.get("prefix")
    # An empty `xml.prefix` means no prefix
    if prefix and prefix not in namespace_stack:
        raise UnboundPrefix(prefix)


def push_namespace_if_any(namespace_stack: list[str], options: dict[str, Any]) -> None:
    if "namespace" in options and "prefix" in options:
        namespace_stack.append(options["prefix"])


def pop_namespace_if_any(namespace_stack: list[str], options: dict[str, Any]) -> None:
    if "namespace" in options and "prefix" in options:
        namespace_stack.pop()


def _write_object(
    buffer: StringIO,
    obj: dict[str, JsonValue],
    tag: str,
    schema: dict[str, Any] | None,
    stack: list[str],
    resolver: Resolver,
) -> None:
    options = (schema or {}).get("xml", {})
    push_namespace_if_any(stack, options)
    tag = _sanitize_xml_name(tag)
    if options.get("prefix"):
        tag = f"{options['prefix']}:{tag}"
    buffer.write(f"<{tag}")
    if "namespace" in options:
        _write_namespace(buffer, options)

    namespaces: dict[str, str] = {}
    attributes = {}
    children_buffer = StringIO()
    # Attribute and `nodeType: none` namespaces are declared on this element, so they stay bound only until it closes.
    depth = len(stack)
    # Elements go out after every attribute is read, so they can use any attribute's prefix regardless of order.
    elements = []
    for child_name, value, property_schema, child_resolver in _iter_child_nodes(
        obj, schema, resolver, stack, namespaces
    ):
        child_options = property_schema.get("xml", {})
        child_tag = child_options.get("name", child_name)

        if child_options.get("attribute", False) or child_options.get("nodeType") == "attribute":
            push_namespace_if_any(stack, child_options)
            if child_options.get("prefix") and child_options.get("namespace"):
                _validate_prefix(child_options, stack)
                prefix = child_options["prefix"]
                attr_name = f"{prefix}:{_sanitize_xml_name(child_tag)}"
                # Store namespace declaration
                namespaces[prefix] = child_options["namespace"]
            else:
                attr_name = _sanitize_xml_name(child_tag)

            if attr_name not in attributes:  # Only keep first occurrence
                attributes[attr_name] = f'{attr_name}="{_escape_xml(value)}"'
            continue

        elements.append((child_name, value, property_schema, child_options, child_resolver))

    for child_name, value, property_schema, child_options, child_resolver in elements:
        if _write_text_node(children_buffer, value, child_options):
            continue
        push_namespace_if_any(stack, child_options)
        _validate_prefix(child_options, stack)
        _write_xml(children_buffer, value, child_name, property_schema, stack, child_resolver)
        pop_namespace_if_any(stack, child_options)

    # Write namespace declarations for attributes and `nodeType: none` objects
    for prefix, namespace in namespaces.items():
        buffer.write(f' xmlns:{prefix}="{_escape_xml(namespace)}"')

    if attributes:
        buffer.write(f" {' '.join(attributes.values())}")
    buffer.write(">")
    buffer.write(children_buffer.getvalue())
    buffer.write(f"</{tag}>")
    del stack[depth:]
    pop_namespace_if_any(stack, options)


def _iter_child_nodes(
    obj: dict[str, JsonValue],
    schema: JsonSchemaObject | None,
    resolver: Resolver,
    stack: list[str],
    namespaces: dict[str, str],
) -> Iterator[tuple[str, JsonValue, JsonSchemaObject, Resolver]]:
    properties = (schema or {}).get("properties", {})
    for child_name, value in obj.items():
        property_schema = properties.get(child_name, {})
        child_resolver = resolver
        if "$ref" in property_schema:
            child_resolver, property_schema = _resolve_xml_schema(resolver, property_schema)
        options = property_schema.get("xml", {})
        # An object with `nodeType: none` has no element of its own; its nodes belong to the enclosing element
        if options.get("nodeType") == "none" and isinstance(value, dict):
            # Its children may use its prefix, so the enclosing element binds it unless that prefix is already bound
            if "namespace" in options and options.get("prefix") and options["prefix"] not in stack:
                stack.append(options["prefix"])
                namespaces[options["prefix"]] = options["namespace"]
            yield from _iter_child_nodes(value, property_schema, child_resolver, stack, namespaces)
        else:
            yield child_name, value, property_schema, child_resolver


def _write_array(
    buffer: StringIO,
    obj: list[JsonValue],
    tag: str,
    schema: dict[str, Any] | None,
    stack: list[str],
    resolver: Resolver,
) -> None:
    options = (schema or {}).get("xml", {})
    push_namespace_if_any(stack, options)
    wrapped = options.get("wrapped", False) or options.get("nodeType") == "element"
    # Items of an unwrapped array keep the inferred name, as the array has no element for its own `xml.name`
    if wrapped:
        tag = options.get("name", tag)
    tag = _sanitize_xml_name(tag)
    child_tag = tag
    if options.get("prefix"):
        tag = f"{options['prefix']}:{tag}"
    is_namespace_specified = False
    if wrapped:
        buffer.write(f"<{tag}")
        if "namespace" in options:
            is_namespace_specified = True
            _write_namespace(buffer, options)
        buffer.write(">")
    prefix_items = (schema or {}).get("prefixItems")
    if not isinstance(prefix_items, list):
        prefix_items = []
    # Schemas for the leading items by position, then the one shared by the rest
    entries = [*prefix_items[: len(obj)], (schema or {}).get("items", {})]
    item_schemas = []
    for items in entries:
        # Positional or boolean `items` carry no XML hints, so items are written under the inferred tag
        if not isinstance(items, dict):
            items = {}
        items_resolver = resolver
        if "$ref" in items:
            items_resolver, items = _resolve_xml_schema(resolver, items)
        # The array's namespace and prefix apply to its items only here, not to other arrays sharing the items schema.
        items = dict(items)
        child_options = dict(items.get("xml", {}))
        # Items with their own namespace declare it on every element they write.
        items_bind_prefix = "namespace" in child_options
        if not is_namespace_specified and "namespace" in options:
            child_options.setdefault("namespace", options["namespace"])
        if "prefix" in options:
            child_options.setdefault("prefix", options["prefix"])
        items["xml"] = child_options
        if not items_bind_prefix:
            _validate_prefix(child_options, stack)
        item_schemas.append((items, items_resolver))
    for index, item in enumerate(obj):
        items, items_resolver = item_schemas[min(index, len(item_schemas) - 1)]
        if not _write_text_node(buffer, item, items["xml"]):
            _write_xml(buffer, item, child_tag, items, stack, items_resolver)
    if wrapped:
        buffer.write(f"</{tag}>")
    pop_namespace_if_any(stack, options)


def _write_text_node(buffer: StringIO, value: JsonValue, options: dict[str, Any]) -> bool:
    """Write a scalar with `nodeType: text` or `cdata` as its parent's content, with no tag of its own."""
    node_type = options.get("nodeType")
    if node_type not in ("text", "cdata") or isinstance(value, (dict, list)):
        return False
    buffer.write(_escape_xml(value) if node_type == "text" else _cdata_section(value))
    return True


def _write_primitive(
    buffer: StringIO, obj: Primitive, tag: str, schema: dict[str, Any] | None, namespace_stack: list[str]
) -> None:
    xml_options = (schema or {}).get("xml", {})
    # There is no need for modifying the namespace stack, as we know that this function is terminal - it do not recurse
    # and this element don't have any children. Therefore, checking the prefix is enough, unless the element binds it
    if "namespace" not in xml_options:
        _validate_prefix(xml_options, namespace_stack)
    tag = _sanitize_xml_name(tag)
    if xml_options.get("prefix"):
        tag = f"{xml_options['prefix']}:{tag}"
    buffer.write(f"<{tag}")
    if "namespace" in xml_options:
        _write_namespace(buffer, xml_options)
    buffer.write(f">{_escape_xml(obj)}</{tag}>")


def _write_namespace(buffer: StringIO, options: dict[str, Any]) -> None:
    buffer.write(" xmlns")
    if options.get("prefix"):
        buffer.write(f":{options['prefix']}")
    buffer.write(f'="{_escape_xml(options["namespace"])}"')


def _drop_invalid_xml_characters(text: str) -> str:
    return "".join(
        char
        for char in text
        if (
            char in "\t\n\r"
            or 0x20 <= ord(char) <= 0xD7FF
            or 0xE000 <= ord(char) <= 0xFFFD
            or 0x10000 <= ord(char) <= 0x10FFFF
        )
    )


def _cdata_section(value: JsonValue) -> str:
    # A CDATA section cannot contain its own terminator, so each `]]>` is split across two sections
    text = _drop_invalid_xml_characters(to_wire_string(value)).replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{text}]]>"


def _escape_xml(value: JsonValue) -> str:
    """Escape special characters in XML content."""
    if value is None or isinstance(value, ((int, float, bool))):
        return to_wire_string(value)

    cleaned = _drop_invalid_xml_characters(str(value))

    replacements = {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&apos;",
    }
    return "".join(replacements.get(c, c) for c in cleaned)


def _sanitize_xml_name(name: str) -> str:
    """Sanitize a string to be a valid XML element name."""
    if not name:
        return "element"

    name = normalize("NFKC", str(name))

    name = name.replace(":", "_")
    sanitized = re.sub(r"[^a-zA-Z0-9_\-.]", "_", name)

    if not sanitized[0].isalpha() and sanitized[0] != "_":
        sanitized = "x_" + sanitized

    return sanitized
