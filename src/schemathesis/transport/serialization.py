from __future__ import annotations

import json
import re
from collections.abc import Mapping
from io import StringIO
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from schemathesis.core import Body
from schemathesis.core.deserialization import SSE_LINE_RE
from schemathesis.core.errors import UnboundPrefix
from schemathesis.core.jsonschema import (
    BUNDLE_STORAGE_KEY,
    merge_ref_siblings,
    passes_validator,
    schema_with_bundle,
    try_make_validator,
)
from schemathesis.core.jsonschema.resolver import Resolver, make_root_resolver, resolve_reference_with_uri
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, get_types
from schemathesis.core.parameters import DelimitedValue, EncodedPath
from schemathesis.core.text import XML_FORBIDDEN_CHARACTERS_RE
from schemathesis.core.transforms import decimals_as_numbers, to_wire_string, to_wire_text, transform

# RFC 6265 cookie-octets, minus `%` so an encoded value decodes back unambiguously.
COOKIE_SAFE_CHARACTERS = "".join(chr(code) for code in range(0x21, 0x7F) if chr(code) not in '",;\\%')
# Characters outside RFC 6265 cookie-octets that servers read as a delimiter or drop the cookie over.
_COOKIE_UNSAFE_CHARACTER = re.compile(r'[\x00-\x20\x7f";\\]')


def encode_cookie_text(value: str) -> str:
    """Percent-encode `value` if it holds a character that would split or drop the cookie."""
    if isinstance(value, DelimitedValue):
        return value.encoded
    if _COOKIE_UNSAFE_CHARACTER.search(value):
        # `,` stays: a `form`-style value may hold items joined by it
        return quote(value, safe=COOKIE_SAFE_CHARACTERS + ",")
    return value


def encode_generated_cookies(
    cookies: dict[str, Any],
    *,
    listed: Mapping[str, Collection[str]],
    unescaped: Collection[str],
    entries: Collection[str],
) -> dict[str, Any]:
    """Percent-encode generated cookie text that a server would decode to another value, e.g. `a%3Bb` to `a;b`.

    Strings `listed` for a cookie and dictionary `entries` may be written percent-encoded, so they are sent as written.
    Cookies named in `unescaped` have no escaping.
    """
    encoded = {}
    for name, value in cookies.items():
        if name not in unescaped:
            as_written = (listed.get(name, ()), entries)
            if isinstance(value, list):
                value = [_encode_percent_escapes(item, as_written) for item in value]
            elif isinstance(value, dict):
                value = {key: _encode_percent_escapes(item, as_written) for key, item in value.items()}
            else:
                value = _encode_percent_escapes(value, as_written)
        encoded[name] = value
    return encoded


def _encode_percent_escapes(value: object, as_written: Iterable[Collection[str]]) -> object:
    if not isinstance(value, str) or unquote(value) == value or any(value in strings for strings in as_written):
        return value
    # Lone surrogates cannot be sent; the header filter drops them later.
    return DelimitedValue(value, quote(value, safe=COOKIE_SAFE_CHARACTERS + ",", errors="surrogatepass"))


def quote_path_segment(value: str) -> str:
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
            parameters[key] = quote_path_segment(unquote(value) if value in listed.get(key, ()) else value)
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
            parameters[key] = quote_path_segment(unquote(value))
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


def urlencoded_data(value: object) -> object:
    """What is passed to `requests` as `data` for an urlencoded form."""
    if value is None or isinstance(value, (Mapping, str, bytes)):
        return value
    # Out-of-spec non-object bodies (e.g. top-level arrays) ship as JSON-encoded bytes
    # so the request still reaches the server instead of aborting locally.
    return json.dumps(value).encode("utf-8")


def encode_urlencoded(value: object) -> str | bytes | None:
    """The body `requests` sends for an urlencoded form."""
    import requests

    prepared = requests.PreparedRequest()
    prepared.prepare_headers(None)
    prepared.prepare_body(urlencoded_data(value), None)
    return prepared.body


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


def binary_as_text(value: JsonValue) -> JsonValue:
    """Copy the value with each binary payload as text of the same length, one character per byte."""
    if isinstance(value, Binary):
        return value.data.decode("latin-1")
    if isinstance(value, dict):
        return {key: binary_as_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [binary_as_text(item) for item in value]
    return value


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
    return {"json": decimals_as_numbers(value)}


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
# Name characters from the fourth edition of XML 1.0. The fifth edition allows more, but widely used parsers reject
# the whole document over them.
_XML_NAME_START_CHARACTERS = (
    r"A-Z_a-z"
    r"\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u0131\u0134-\u013e\u0141-\u0148\u014a-\u017e\u0180-\u01c3\u01cd-\u01f0"
    r"\u01f4\u01f5\u01fa-\u0217\u0250-\u02a8\u02bb-\u02c1\u0386\u0388-\u038a\u038c\u038e-\u03a1\u03a3-\u03ce"
    r"\u03d0-\u03d6\u03da\u03dc\u03de\u03e0\u03e2-\u03f3\u0401-\u040c\u040e-\u044f\u0451-\u045c\u045e-\u0481"
    r"\u0490-\u04c4\u04c7\u04c8\u04cb\u04cc\u04d0-\u04eb\u04ee-\u04f5\u04f8\u04f9\u0531-\u0556\u0559\u0561-\u0586"
    r"\u05d0-\u05ea\u05f0-\u05f2\u0621-\u063a\u0641-\u064a\u0671-\u06b7\u06ba-\u06be\u06c0-\u06ce\u06d0-\u06d3\u06d5"
    r"\u06e5\u06e6\u0905-\u0939\u093d\u0958-\u0961\u0985-\u098c\u098f\u0990\u0993-\u09a8\u09aa-\u09b0\u09b2"
    r"\u09b6-\u09b9\u09dc\u09dd\u09df-\u09e1\u09f0\u09f1\u0a05-\u0a0a\u0a0f\u0a10\u0a13-\u0a28\u0a2a-\u0a30\u0a32\u0a33"
    r"\u0a35\u0a36\u0a38\u0a39\u0a59-\u0a5c\u0a5e\u0a72-\u0a74\u0a85-\u0a8b\u0a8d\u0a8f-\u0a91\u0a93-\u0aa8"
    r"\u0aaa-\u0ab0\u0ab2\u0ab3\u0ab5-\u0ab9\u0abd\u0ae0\u0b05-\u0b0c\u0b0f\u0b10\u0b13-\u0b28\u0b2a-\u0b30\u0b32\u0b33"
    r"\u0b36-\u0b39\u0b3d\u0b5c\u0b5d\u0b5f-\u0b61\u0b85-\u0b8a\u0b8e-\u0b90\u0b92-\u0b95\u0b99\u0b9a\u0b9c\u0b9e\u0b9f"
    r"\u0ba3\u0ba4\u0ba8-\u0baa\u0bae-\u0bb5\u0bb7-\u0bb9\u0c05-\u0c0c\u0c0e-\u0c10\u0c12-\u0c28\u0c2a-\u0c33"
    r"\u0c35-\u0c39\u0c60\u0c61\u0c85-\u0c8c\u0c8e-\u0c90\u0c92-\u0ca8\u0caa-\u0cb3\u0cb5-\u0cb9\u0cde\u0ce0\u0ce1"
    r"\u0d05-\u0d0c\u0d0e-\u0d10\u0d12-\u0d28\u0d2a-\u0d39\u0d60\u0d61\u0e01-\u0e2e\u0e30\u0e32\u0e33\u0e40-\u0e45"
    r"\u0e81\u0e82\u0e84\u0e87\u0e88\u0e8a\u0e8d\u0e94-\u0e97\u0e99-\u0e9f\u0ea1-\u0ea3\u0ea5\u0ea7\u0eaa\u0eab"
    r"\u0ead\u0eae\u0eb0\u0eb2\u0eb3\u0ebd\u0ec0-\u0ec4\u0f40-\u0f47\u0f49-\u0f69\u10a0-\u10c5\u10d0-\u10f6\u1100"
    r"\u1102\u1103\u1105-\u1107\u1109\u110b\u110c\u110e-\u1112\u113c\u113e\u1140\u114c\u114e\u1150\u1154\u1155\u1159"
    r"\u115f-\u1161\u1163\u1165\u1167\u1169\u116d\u116e\u1172\u1173\u1175\u119e\u11a8\u11ab\u11ae\u11af\u11b7\u11b8"
    r"\u11ba\u11bc-\u11c2\u11eb\u11f0\u11f9\u1e00-\u1e9b\u1ea0-\u1ef9\u1f00-\u1f15\u1f18-\u1f1d\u1f20-\u1f45"
    r"\u1f48-\u1f4d\u1f50-\u1f57\u1f59\u1f5b\u1f5d\u1f5f-\u1f7d\u1f80-\u1fb4\u1fb6-\u1fbc\u1fbe\u1fc2-\u1fc4"
    r"\u1fc6-\u1fcc\u1fd0-\u1fd3\u1fd6-\u1fdb\u1fe0-\u1fec\u1ff2-\u1ff4\u1ff6-\u1ffc\u2126\u212a\u212b\u212e"
    r"\u2180-\u2182\u3007\u3021-\u3029\u3041-\u3094\u30a1-\u30fa\u3105-\u312c\u4e00-\u9fa5\uac00-\ud7a3"
)
_XML_NAME_OTHER_CHARACTERS = (
    r"0-9.\-"
    r"\u00b7\u02d0\u02d1\u0300-\u0345\u0360\u0361\u0387\u0483-\u0486\u0591-\u05a1\u05a3-\u05b9\u05bb-\u05bd\u05bf"
    r"\u05c1\u05c2\u05c4\u0640\u064b-\u0652\u0660-\u0669\u0670\u06d6-\u06e4\u06e7\u06e8\u06ea-\u06ed\u06f0-\u06f9"
    r"\u0901-\u0903\u093c\u093e-\u094d\u0951-\u0954\u0962\u0963\u0966-\u096f\u0981-\u0983\u09bc\u09be-\u09c4"
    r"\u09c7\u09c8\u09cb-\u09cd\u09d7\u09e2\u09e3\u09e6-\u09ef\u0a02\u0a3c\u0a3e-\u0a42\u0a47\u0a48\u0a4b-\u0a4d"
    r"\u0a66-\u0a71\u0a81-\u0a83\u0abc\u0abe-\u0ac5\u0ac7-\u0ac9\u0acb-\u0acd\u0ae6-\u0aef\u0b01-\u0b03\u0b3c"
    r"\u0b3e-\u0b43\u0b47\u0b48\u0b4b-\u0b4d\u0b56\u0b57\u0b66-\u0b6f\u0b82\u0b83\u0bbe-\u0bc2\u0bc6-\u0bc8"
    r"\u0bca-\u0bcd\u0bd7\u0be7-\u0bef\u0c01-\u0c03\u0c3e-\u0c44\u0c46-\u0c48\u0c4a-\u0c4d\u0c55\u0c56\u0c66-\u0c6f"
    r"\u0c82\u0c83\u0cbe-\u0cc4\u0cc6-\u0cc8\u0cca-\u0ccd\u0cd5\u0cd6\u0ce6-\u0cef\u0d02\u0d03\u0d3e-\u0d43"
    r"\u0d46-\u0d48\u0d4a-\u0d4d\u0d57\u0d66-\u0d6f\u0e31\u0e34-\u0e3a\u0e46-\u0e4e\u0e50-\u0e59\u0eb1\u0eb4-\u0eb9"
    r"\u0ebb\u0ebc\u0ec6\u0ec8-\u0ecd\u0ed0-\u0ed9\u0f18\u0f19\u0f20-\u0f29\u0f35\u0f37\u0f39\u0f3e\u0f3f\u0f71-\u0f84"
    r"\u0f86-\u0f8b\u0f90-\u0f95\u0f97\u0f99-\u0fad\u0fb1-\u0fb7\u0fb9\u20d0-\u20dc\u20e1\u3005\u302a-\u302f"
    r"\u3031-\u3035\u3099\u309a\u309d\u309e\u30fc-\u30fe"
)
_XML_NAME_START = re.compile(f"[{_XML_NAME_START_CHARACTERS}]")
# `:` would read as a namespace prefix
_INVALID_XML_NAME_CHARACTER = re.compile(f"[^{_XML_NAME_START_CHARACTERS}{_XML_NAME_OTHER_CHARACTERS}]")
XML_SCHEMA_INSTANCE_NAMESPACE = "http://www.w3.org/2001/XMLSchema-instance"


def serialize_xml(case: Case, value: Body) -> dict[str, Any]:
    # An encoded body is sent as is, whatever kind of schema the operation belongs to.
    if isinstance(value, bytes):
        return {"data": value}
    media_type = case.media_type

    assert media_type is not None

    body = case.operation.get_body_for_media_type(media_type)
    validator_cls = case.operation.schema.adapter.jsonschema_validator_cls
    if body is None:
        return serialize_xml_with_schema(value, {}, resource_name=None, validator_cls=validator_cls)
    return serialize_xml_with_schema(
        value, body.optimized_schema, resource_name=body.resource_name, validator_cls=validator_cls
    )


def serialize_xml_with_schema(
    value: Any, schema: JsonSchema, resource_name: str | None, validator_cls: type
) -> dict[str, Any]:
    """Serialize a generated Python object as an XML string.

    Schemas may contain additional information for fine-tuned XML serialization.
    """
    # A body written as a boolean has no XML metadata.
    definition: dict[str, Any] = schema if isinstance(schema, dict) else {}
    resolver = make_root_resolver(definition)
    if "$ref" in definition:
        resolver, definition = _resolve_xml_schema(resolver, definition)
    if not COMPOSITION_KEYWORDS.isdisjoint(definition):
        definition = _compose_xml_schema(resolver, definition, value, validator_cls)
    if isinstance(value, ((Binary, str))) and definition.get("format") in ("binary", "file"):
        # Opaque payloads are already the wire representation and have no XML structure to wrap.
        return {"data": value.data if isinstance(value, Binary) else value}
    # A payload schema without a reference has no name to infer
    tag = resource_name if resource_name is not None else DEFAULT_TAG_NAME
    buffer = StringIO()
    # Collect all namespaces to ensure that all child nodes with prefixes have proper namespaces in their parent nodes
    namespace_stack: list[str] = []
    _write_xml(buffer, value, tag, definition, namespace_stack, resolver, validator_cls)
    data = buffer.getvalue()
    return {"data": data.encode("utf8")}


def _resolve_xml_schema(
    resolver: Resolver, schema: dict[str, Any], seen: set[str] | None = None
) -> tuple[Resolver, dict[str, Any]]:
    """Follow a `$ref` chain to the schema it ends at, keeping the keywords declared along the way."""
    # A hint declared closer to the referencing schema overrides the same hint further down the chain
    xml: dict[str, Any] = {}
    seen = set() if seen is None else seen
    references = []
    while "$ref" in schema:
        hints = schema.get("xml", {})
        # Next to `$ref`, `nodeType: none` is the default and leaves the node type to the referenced schema
        if hints.get("nodeType") == "none":
            hints = {key: value for key, value in hints.items() if key != "nodeType"}
        xml = {**hints, **xml}
        uri, target_resolver, target = resolve_reference_with_uri(resolver, schema["$ref"])
        # A chain that loops back or reaches a boolean schema ends at the last schema before it
        if uri in seen or not isinstance(target, dict):
            break
        seen.add(uri)
        references.append({key: value for key, value in schema.items() if key not in (BUNDLE_STORAGE_KEY, "xml")})
        resolver, schema = target_resolver, target
    for reference in reversed(references):
        schema = merge_ref_siblings(reference, schema)
    return resolver, {**schema, "xml": {**schema.get("xml", {}), **xml}}


COMPOSITION_KEYWORDS = frozenset(("allOf", "anyOf", "oneOf"))


def _compose_xml_schema(
    resolver: Resolver,
    schema: dict[str, Any],
    value: JsonValue,
    validator_cls: type,
    seen: set[str] | None = None,
) -> dict[str, Any]:
    """Add `type`, `xml`, `properties`, `items` and `prefixItems` from the branches that apply to `value`.

    The schema's own settings win over the ones in its branches, and an earlier branch wins over a later one.
    """
    # References already followed for this value, so a branch that leads back to its own schema is skipped
    seen = set() if seen is None else seen
    layers = [schema]
    for branch in _applicable_branches(resolver, schema, value, validator_cls):
        if "$ref" in branch:
            # Every reference points into the bundle at the root, so all branches share one resolver
            _, branch = _resolve_xml_schema(resolver, branch, seen)
        if not COMPOSITION_KEYWORDS.isdisjoint(branch):
            branch = _compose_xml_schema(resolver, branch, value, validator_cls, seen)
        layers.append(branch)
    xml: dict[str, Any] = {}
    properties: dict[str, list[dict[str, Any]]] = {}
    items = []
    types: set[str] = set()
    for layer in layers:
        xml = {**(layer.get("xml") or {}), **xml}
        if "type" in layer:
            types.update(get_types(layer))
        for name, subschema in layer.get("properties", {}).items():
            if isinstance(subschema, dict):
                properties.setdefault(name, []).append(subschema)
        if isinstance(layer.get("items"), dict):
            items.append(layer["items"])
    composed = {
        **schema,
        "xml": xml,
        "properties": {name: _all_of(declarations) for name, declarations in properties.items()},
    }
    if items:
        composed["items"] = _all_of(items)
    if types:
        composed["type"] = sorted(types)
    for layer in layers:
        if "prefixItems" in layer:
            composed["prefixItems"] = layer["prefixItems"]
            break
    return composed


def _applicable_branches(
    resolver: Resolver, schema: dict[str, Any], value: JsonValue, validator_cls: type
) -> list[dict[str, Any]]:
    """All `allOf` branches, and the `anyOf` / `oneOf` branches that accept `value`, or all of them if none does."""
    applicable = []
    for keyword in ("allOf", "anyOf", "oneOf"):
        # A nullable schema keeps its settings when the value is null, so the null branch is not an alternative
        branches = [
            branch for branch in schema.get(keyword, []) if isinstance(branch, dict) and branch != {"type": "null"}
        ]
        if keyword != "allOf" and len(branches) > 1:
            accepting = [
                branch
                for branch in branches
                if passes_validator(
                    value, try_make_validator(schema_with_bundle(branch, resolver.schema), validator_cls)
                )
            ]
            branches = accepting or branches
        applicable.extend(branches)
    return applicable


def _all_of(schemas: list[dict[str, Any]]) -> dict[str, Any]:
    return schemas[0] if len(schemas) == 1 else {"allOf": schemas}


def _write_xml(
    buffer: StringIO,
    value: JsonValue,
    tag: str,
    schema: dict[str, Any] | None,
    namespace_stack: list[str],
    resolver: Resolver,
    validator_cls: type,
) -> None:
    # `tag` is the inferred name; an array's `xml.name` names only its wrapping element, so arrays apply it themselves
    if isinstance(value, list):
        _write_array(buffer, value, tag, schema, namespace_stack, resolver, validator_cls)
        return
    tag = (schema or {}).get("xml", {}).get("name", tag)
    if isinstance(value, dict):
        _write_object(buffer, value, tag, schema, namespace_stack, resolver, validator_cls)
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


def _open_tag(buffer: StringIO, name: str, options: dict[str, Any]) -> str:
    """Write an element's opening tag up to its attributes and return the tag name as written."""
    tag = sanitize_xml_name(name)
    if options.get("prefix"):
        tag = f"{options['prefix']}:{tag}"
    buffer.write(f"<{tag}")
    if "namespace" in options:
        _write_namespace(buffer, options)
    return tag


def _write_object(
    buffer: StringIO,
    obj: dict[str, JsonValue],
    tag: str,
    schema: dict[str, Any] | None,
    stack: list[str],
    resolver: Resolver,
    validator_cls: type,
) -> None:
    options = (schema or {}).get("xml", {})
    push_namespace_if_any(stack, options)
    tag = _open_tag(buffer, tag, options)

    namespaces: dict[str, str] = {}
    attributes = {}
    children_buffer = StringIO()
    # Attribute and `nodeType: none` namespaces are declared on this element, so they stay bound only until it closes.
    depth = len(stack)
    # Elements go out after every attribute is read, so they can use any attribute's prefix regardless of order.
    elements = []
    for child_name, value, property_schema, child_resolver in _iter_child_nodes(
        obj, schema, resolver, validator_cls, stack, namespaces
    ):
        child_options = property_schema.get("xml", {})
        child_tag = child_options.get("name", child_name)

        if child_options.get("attribute", False) or child_options.get("nodeType") == "attribute":
            push_namespace_if_any(stack, child_options)
            if child_options.get("prefix") and child_options.get("namespace"):
                _validate_prefix(child_options, stack)
                prefix = child_options["prefix"]
                attr_name = f"{prefix}:{sanitize_xml_name(child_tag)}"
                # Store namespace declaration
                namespaces[prefix] = child_options["namespace"]
            else:
                attr_name = sanitize_xml_name(child_tag)

            # An attribute cannot hold a null, so it is left out
            if value is not None and attr_name not in attributes:  # Only keep first occurrence
                attributes[attr_name] = f'{attr_name}="{escape_xml_attribute(value)}"'
            continue

        elements.append((child_name, value, property_schema, child_options, child_resolver))

    for child_name, value, property_schema, child_options, child_resolver in elements:
        # An array without a wrapper has no element of its own to mark as null
        if value is None and _is_unwrapped_array(property_schema):
            continue
        if _write_text_node(children_buffer, value, child_options):
            continue
        push_namespace_if_any(stack, child_options)
        _validate_prefix(child_options, stack)
        _write_xml(children_buffer, value, child_name, property_schema, stack, child_resolver, validator_cls)
        pop_namespace_if_any(stack, child_options)

    # Write namespace declarations for attributes and `nodeType: none` objects
    for prefix, namespace in namespaces.items():
        buffer.write(f' xmlns:{prefix}="{escape_xml(namespace)}"')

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
    validator_cls: type,
    stack: list[str],
    namespaces: dict[str, str],
) -> Iterator[tuple[str, JsonValue, JsonSchemaObject, Resolver]]:
    properties = (schema or {}).get("properties", {})
    for child_name, value in obj.items():
        property_schema = properties.get(child_name, {})
        child_resolver = resolver
        if "$ref" in property_schema:
            child_resolver, property_schema = _resolve_xml_schema(resolver, property_schema)
        if not COMPOSITION_KEYWORDS.isdisjoint(property_schema):
            property_schema = _compose_xml_schema(child_resolver, property_schema, value, validator_cls)
        options = property_schema.get("xml", {})
        # An object with `nodeType: none` has no element of its own; its nodes belong to the enclosing element
        if options.get("nodeType") == "none" and isinstance(value, dict):
            # Its children may use its prefix, so the enclosing element binds it unless that prefix is already bound
            if "namespace" in options and options.get("prefix") and options["prefix"] not in stack:
                stack.append(options["prefix"])
                namespaces[options["prefix"]] = options["namespace"]
            yield from _iter_child_nodes(value, property_schema, child_resolver, validator_cls, stack, namespaces)
        else:
            yield child_name, value, property_schema, child_resolver


def _write_array(
    buffer: StringIO,
    obj: list[JsonValue],
    tag: str,
    schema: dict[str, Any] | None,
    stack: list[str],
    resolver: Resolver,
    validator_cls: type,
) -> None:
    options = (schema or {}).get("xml", {})
    push_namespace_if_any(stack, options)
    wrapped = is_wrapped_xml_array(options)
    # Items of an unwrapped array keep the inferred name, as the array has no element for its own `xml.name`
    if wrapped:
        tag = options.get("name", tag)
    tag = sanitize_xml_name(tag)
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
        is_composed = not COMPOSITION_KEYWORDS.isdisjoint(items)
        if not is_composed:
            items = _with_array_namespace(items, options, stack, is_namespace_specified)
        item_schemas.append((items, items_resolver, is_composed))
    for index, item in enumerate(obj):
        items, items_resolver, is_composed = item_schemas[min(index, len(item_schemas) - 1)]
        if is_composed:
            # The branches that apply differ between items
            items = _compose_xml_schema(items_resolver, items, item, validator_cls)
            items = _with_array_namespace(items, options, stack, is_namespace_specified)
        if not _write_text_node(buffer, item, items["xml"]):
            _write_xml(buffer, item, child_tag, items, stack, items_resolver, validator_cls)
    if wrapped:
        buffer.write(f"</{tag}>")
    pop_namespace_if_any(stack, options)


def _with_array_namespace(
    items: dict[str, Any], options: dict[str, Any], stack: list[str], is_namespace_specified: bool
) -> dict[str, Any]:
    """Add the array's namespace and prefix to its items schema, unless the items declare their own."""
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
    return items


def _write_text_node(buffer: StringIO, value: JsonValue, options: dict[str, Any]) -> bool:
    """Write a scalar with `nodeType: text` or `cdata` as its parent's content, with no tag of its own."""
    node_type = options.get("nodeType")
    if node_type not in ("text", "cdata") or isinstance(value, (dict, list)):
        return False
    # Text cannot hold a null, so it is left out
    if value is not None:
        buffer.write(escape_xml(value) if node_type == "text" else _cdata_section(value))
    return True


def _write_primitive(
    buffer: StringIO, obj: Primitive, tag: str, schema: dict[str, Any] | None, namespace_stack: list[str]
) -> None:
    xml_options = (schema or {}).get("xml", {})
    # There is no need for modifying the namespace stack, as we know that this function is terminal - it do not recurse
    # and this element don't have any children. Therefore, checking the prefix is enough, unless the element binds it
    if "namespace" not in xml_options:
        _validate_prefix(xml_options, namespace_stack)
    tag = _open_tag(buffer, tag, xml_options)
    if obj is None:
        # The element's own name may already use `xsi` for another namespace
        prefix = "nil" if xml_options.get("prefix") == "xsi" else "xsi"
        buffer.write(f' xmlns:{prefix}="{XML_SCHEMA_INSTANCE_NAMESPACE}" {prefix}:nil="true"></{tag}>')
    else:
        buffer.write(f">{escape_xml(obj)}</{tag}>")


def is_wrapped_xml_array(options: dict[str, Any]) -> bool:
    """Whether an array with these `xml` hints has an element of its own around its items."""
    return options.get("wrapped", False) or options.get("nodeType") == "element"


def _is_unwrapped_array(schema: JsonSchemaObject) -> bool:
    return set(get_types(schema)) - {"null"} == {"array"} and not is_wrapped_xml_array(schema.get("xml", {}))


def _write_namespace(buffer: StringIO, options: dict[str, Any]) -> None:
    buffer.write(" xmlns")
    if options.get("prefix"):
        buffer.write(f":{options['prefix']}")
    buffer.write(f'="{escape_xml(options["namespace"])}"')


def _drop_invalid_xml_characters(text: str) -> str:
    return XML_FORBIDDEN_CHARACTERS_RE.sub("", text)


def _cdata_section(value: JsonValue) -> str:
    # A CDATA section cannot contain its own terminator, so each `]]>` is split across two sections
    text = _drop_invalid_xml_characters(to_wire_string(value)).replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{text}]]>"


def escape_xml(value: JsonValue) -> str:
    """Escape special characters in XML content."""
    if isinstance(value, (int, float, bool)):
        return to_wire_string(value)

    cleaned = _drop_invalid_xml_characters(str(value))

    replacements = {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&apos;",
        # Parsers read a raw CR, alone or before LF, as LF
        "\r": "&#13;",
    }
    return "".join(replacements.get(c, c) for c in cleaned)


def escape_xml_attribute(value: JsonValue) -> str:
    # Parsers read raw whitespace characters in an attribute value as spaces
    return escape_xml(value).replace("\t", "&#9;").replace("\n", "&#10;")


def sanitize_xml_name(name: str) -> str:
    """Sanitize a string to be a valid XML element name."""
    if not name:
        return "element"

    sanitized = _INVALID_XML_NAME_CHARACTER.sub("_", str(name))

    if not _XML_NAME_START.match(sanitized):
        sanitized = "x_" + sanitized

    return sanitized
