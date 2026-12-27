from __future__ import annotations

import string
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from schemathesis.core.media_types import is_form_parts, is_json_sequence_parts, is_xml_parts
from schemathesis.core.parameters import HEADER_LOCATIONS, DelimitedValue, ParameterLocation
from schemathesis.core.transforms import jsonify_python_specific_types, to_wire_string
from schemathesis.core.validation import has_invalid_characters, is_latin_1_encodable
from schemathesis.openapi.generation.filters import is_invalid_path_parameter
from schemathesis.transport.serialization import encode_cookie_text


def stringify_value(value: Any, container_name: str) -> Any:
    if isinstance(value, dict):
        # Skip the recursive call for string values, the common case.
        return {key: sub if type(sub) is str else stringify_value(sub, container_name) for key, sub in value.items()}
    if value is None or isinstance(value, (int, float, bool)):
        return to_wire_string(value)
    if isinstance(value, list):
        if container_name == "query":
            # A list repeats the query parameter once per item.
            return [stringify_value(item, container_name) for item in value]
        items = [stringify_value(sub, container_name) for sub in value]
        texts = [item if isinstance(item, str) else str(item) for item in items]
        joined = ",".join(texts)
        if container_name == "cookies" and any(isinstance(text, DelimitedValue) for text in texts):
            return DelimitedValue(joined, ",".join(encode_cookie_text(text) for text in texts))
        return joined
    return value


def stringify_items(value: Any, container_name: str, levels: int) -> Any:
    """Turn `value` into text, keeping its `levels` outer lists for the serializer to join."""
    if levels and isinstance(value, list):
        return [stringify_items(item, container_name, levels - 1) for item in value]
    return stringify_value(value, container_name)


def quote_path_parameter(value: Any) -> str:
    if isinstance(value, str):
        if value == ".":
            return "%2E"
        elif value == "..":
            return "%2E%2E"
        else:
            # Encode spaces as "%20": "+" is literal in a path.
            return quote(value, safe="")
    if isinstance(value, list):
        return ",".join(map(str, value))
    return str(value)


# Characters header schemas allow; a pattern requiring anything else is unsatisfiable for headers.
HEADER_ALLOWED_CHARS = string.ascii_letters + string.digits


def _not_schema(schema: dict[str, Any]) -> dict[str, Any]:
    not_schema = schema.get("not", {})
    if isinstance(not_schema, dict):
        return not_schema.copy()
    return {}


def ensure_valid_path_parameter_schema(schema: dict[str, Any]) -> dict[str, Any]:
    # Non-empty, and free of characters the URL treats specially.
    not_ = _not_schema(schema)
    not_["pattern"] = r"[/{}]"
    min_length = max(schema.get("minLength", 0), 1)
    return {**schema, "minLength": min_length, "not": not_}


def ensure_valid_headers_schema(schema: dict[str, Any]) -> dict[str, Any]:
    # Alphanumeric only, for simplicity.
    not_ = _not_schema(schema)
    not_["pattern"] = r"[^A-Za-z0-9]"
    return {**schema, "not": not_}


@dataclass(frozen=True, slots=True)
class WireSemantics:
    """How values travel for one parameter location and media type."""

    location: ParameterLocation
    media_type: tuple[str, str] | None
    is_required: bool
    # Characters the user excluded from header values.
    excluded_characters: str = ""

    def representable(self, value: Any, *, declared: bool = False) -> bool:
        """Whether this location can hold the value.

        A `declared` value comes verbatim from the schema; its `/` means `%2F`, so paths check its encoded form.
        """
        if self.location in HEADER_LOCATIONS:
            if isinstance(value, str):
                return not value or (
                    is_latin_1_encodable(value)
                    and not has_invalid_characters("A", value)
                    and not any(character in value for character in self.excluded_characters)
                )
            if value is None or isinstance(value, (bool, int, float)):
                return self.representable(to_wire_string(value))
            # Containers travel as keys and items joined by commas, so each piece and the comma must fit a header.
            if isinstance(value, list):
                return (len(value) < 2 or "," not in self.excluded_characters) and all(
                    self.representable(item) for item in value
                )
            if isinstance(value, dict):
                return (not value or "," not in self.excluded_characters) and all(
                    self.representable(key) and self.representable(item) for key, item in value.items()
                )
            return True
        elif self.location == "path":
            if declared and isinstance(value, str):
                return not is_invalid_path_parameter(quote_path_parameter(value), allow_encoded_slash=True)
            return not is_invalid_path_parameter(value)
        return True

    def leads_to_negative_test_case(self, value: Any) -> bool:
        if self.location == "query" and isinstance(value, list) and not self.is_required:
            # Empty `{}` / `[]` items vanish from the query string, and an absent optional parameter is valid.
            return any(item not in [{}, []] for item in value)
        return True

    def is_form_body(self) -> bool:
        return self.location == ParameterLocation.BODY and is_form_parts(self.media_type)

    def is_xml_body(self) -> bool:
        return self.location == ParameterLocation.BODY and self.media_type is not None and is_xml_parts(self.media_type)

    def is_json_sequence_body(self) -> bool:
        return (
            self.location == ParameterLocation.BODY
            and self.media_type is not None
            and is_json_sequence_parts(self.media_type)
        )

    def is_required_form_body(self) -> bool:
        # `{}` serializes to no content, which violates a required form body.
        return self.is_required and is_form_parts(self.media_type)

    def xml_string_needs_non_empty(self, schema: dict[str, Any]) -> bool:
        # An empty XML element round-trips as None on common parsers, so a positive string case needs >= 1 character.
        if not self.is_xml_body():
            return False
        if schema.get("minLength") not in (None, 0):
            return False
        max_length = schema.get("maxLength")
        if max_length is not None and max_length < 1:
            return False
        return "enum" not in schema and "const" not in schema

    def is_in_url(self) -> bool:
        """Whether values travel inside the URL, where every rendering collapses to text."""
        # A JSON-encoded parameter keeps its types on the wire.
        return self.location in (ParameterLocation.PATH, ParameterLocation.QUERY) and self.media_type is None

    def is_urlencoded_body(self) -> bool:
        return self.location == ParameterLocation.BODY and self.media_type == ("application", "x-www-form-urlencoded")

    def rendered(self, value: Any) -> Any:
        """The value as this location transmits it, before percent-encoding."""
        if self.location == ParameterLocation.PATH:
            value = jsonify_python_specific_types(value)
            # Request serialization percent-encodes path text; encoding it here too would send `%` literally.
            return value if isinstance(value, str) else quote_path_parameter(value)
        if self.location == ParameterLocation.QUERY:
            return jsonify_python_specific_types(value)
        return value

    def observed(self, value: Any) -> str:
        """What the server parses back once the value is sent as text."""
        # An XML null serializes to an empty element, which reads back as "".
        if self.media_type is not None and is_xml_parts(self.media_type) and value is None:
            return ""
        if self.location in HEADER_LOCATIONS:
            return str(stringify_value(value, self.location))
        return str(value)

    def sent_texts(self, value: Any) -> list[str]:
        """The texts a server reads for a parameter value that is sent as text, one per repeated query item."""
        if self.location == ParameterLocation.BODY or not self.serializes_to_string():
            return []
        if self.location in HEADER_LOCATIONS:
            return [self.observed(value)]
        if self.location == ParameterLocation.PATH and isinstance(value, list):
            return [stringify_value(value, self.location)]
        items = value if self.location == ParameterLocation.QUERY and isinstance(value, list) else [value]
        return [to_wire_string(item) for item in items if not isinstance(item, (dict, list))]

    def serializes_to_string(self) -> bool:
        if self.location in ("query", "path", "header", "cookie"):
            return self.media_type is None
        if self.location == "body" and self.media_type is not None:
            if is_form_parts(self.media_type):
                return True
            if is_xml_parts(self.media_type):
                return True
        return False

    def can_be_negated(self, schema: dict[str, Any]) -> bool:
        # Any value matches an unconstrained schema once serialized to a string.
        if self.serializes_to_string():
            cleaned = {
                k: v
                for k, v in schema.items()
                if not k.startswith("x-") and k not in ["description", "example", "examples"]
            }
            return cleaned not in [{}, {"type": "string"}]
        return True
