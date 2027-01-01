from __future__ import annotations

import base64
from typing import Any

from schemathesis.core import NOT_SET
from schemathesis.core.parameters import DelimitedValue
from schemathesis.core.text import base64_text
from schemathesis.core.transforms import decimals_as_numbers
from schemathesis.transport.serialization import Binary

_BYTES_TAG = "__schemathesis_bytes__"
# `format: binary` values; serializers write them differently from plain bytes, e.g. inside JSON.
_BINARY_TAG = "__schemathesis_binary__"
# Parameter values with their own wire form, sent as is instead of being percent-encoded by the client.
_DELIMITED_TAG = "__schemathesis_delimited__"
_ESCAPE_TAG = "__schemathesis_escaped__"


def to_json_safe(value: Any) -> Any:
    """Make a generated parameter value JSON-serializable: tagged bytes and wire forms, decimals as numbers."""
    if isinstance(value, Binary):
        return {_BINARY_TAG: base64_text(value.data)}
    if isinstance(value, bytes):
        return {_BYTES_TAG: base64_text(value)}
    if isinstance(value, DelimitedValue):
        return {_DELIMITED_TAG: [str(value), value.encoded]}
    if isinstance(value, dict):
        encoded = {key: to_json_safe(item) for key, item in value.items()}
        # Escape real data that collides with a reserved single-key marker.
        if set(encoded) in ({_BYTES_TAG}, {_BINARY_TAG}, {_DELIMITED_TAG}, {_ESCAPE_TAG}):
            return {_ESCAPE_TAG: encoded}
        return encoded
    if isinstance(value, (list, tuple)):
        return [to_json_safe(item) for item in value]
    return decimals_as_numbers(value)


def from_json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        keys = set(value)
        if keys == {_BYTES_TAG}:
            return base64.b64decode(value[_BYTES_TAG])
        if keys == {_BINARY_TAG}:
            return Binary(base64.b64decode(value[_BINARY_TAG]))
        if keys == {_DELIMITED_TAG}:
            return DelimitedValue(*value[_DELIMITED_TAG])
        if keys == {_ESCAPE_TAG}:
            return {key: from_json_safe(item) for key, item in value[_ESCAPE_TAG].items()}
        return {key: from_json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [from_json_safe(item) for item in value]
    return value


def encode_case_body(body: Any) -> dict[str, Any]:
    if body is NOT_SET:
        return {"encoding": "none"}
    if isinstance(body, bytes):
        return {"encoding": "base64", "value": base64_text(body)}
    return {"encoding": "json", "value": to_json_safe(body)}


def decode_case_body(data: dict[str, Any]) -> Any:
    encoding = data["encoding"]
    if encoding == "none":
        return NOT_SET
    if encoding == "base64":
        return base64.b64decode(data["value"])
    return from_json_safe(data["value"])
