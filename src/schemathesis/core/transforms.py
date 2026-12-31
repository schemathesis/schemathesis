from __future__ import annotations

import json
import marshal
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from decimal import Decimal
from functools import lru_cache
from typing import Any, TypeVar, cast, overload

import jsonschema_rs

from schemathesis.core.jsonschema.types import JsonValue

deepclone = jsonschema_rs.canonical.schema.clone

T = TypeVar("T")


def separate_copy(value: T) -> T:
    """A copy of a container; other values cannot be edited in place."""
    if isinstance(value, (dict, list)):
        return deepclone(value)
    if isinstance(value, tuple):
        return cast("T", tuple(separate_copy(item) for item in value))
    return value


# Any character but braces may appear in a placeholder name, including `.`, `:`, `!` and `[`.
TEMPLATE_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


@lru_cache
def get_template_fields(template: str) -> tuple[str, ...]:
    """Unique placeholder names in order, "/users/{userId}/posts/{postId}" -> ("userId", "postId")."""
    remainder = TEMPLATE_PLACEHOLDER.sub("", template)
    # Malformed templates have no reliable placeholders to inject
    if "{" in remainder or "}" in remainder:
        return ()
    return tuple(dict.fromkeys(TEMPLATE_PLACEHOLDER.findall(template)))


def to_wire_string(value: object) -> str:
    """Render one value as it is written on the wire: JSON scalars, not their Python repr."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def jsonify_python_specific_types(value: Any) -> Any:
    """Write `None` and booleans inside a value as their JSON text, e.g. `True` -> "true".

    Builds a new value: the input may be a spec-declared example that every other case reuses.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return {key: jsonify_python_specific_types(item) for key, item in value.items()}
    if isinstance(value, list):
        return [jsonify_python_specific_types(item) for item in value]
    return value


def to_wire_text(value: object) -> str:
    """Render a whole value as text on the wire: containers as JSON, scalars as their JSON text."""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return to_wire_string(value)


def query_value_as_sent(value: object) -> object:
    """A query value that no style serialized, with objects and nested arrays written as JSON text."""
    if isinstance(value, dict):
        # An empty object goes as an empty value, so the parameter stays in the query string
        return to_wire_text(value) if value else ""
    if isinstance(value, list):
        return [to_wire_text(item) if isinstance(item, (dict, list)) else item for item in value]
    return value


def content_key(value: object) -> str:
    """Text that orders values by content; values that are not JSON compare as `null`."""
    try:
        return jsonschema_rs.canonical.json.to_string(value)
    except (TypeError, ValueError):
        return json.dumps(value, sort_keys=True, default=lambda _: None)


def in_content_order(values: Iterable[Any]) -> list[Any]:
    """`values` sorted by content, so a server listing a collection in a different order each time reads the same."""
    return sorted(values, key=content_key)


def whole_float_as_integer(value: object) -> object:
    """`2.0` as `2`: JSON reads both as one integer, but as text, e.g. in a path or query, they differ."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def stringify_keys(document: object) -> None:
    """Write every non-string mapping key in place as it appears on the wire, e.g. a YAML 1.1 `on:` read as `True`."""
    try:
        # Serialization raises on non-string keys and non-JSON objects, and is faster than the walk below.
        jsonschema_rs.canonical.json.to_string(document)
        return
    except ValueError:
        pass
    stack = [document]
    # YAML anchors can make a container its own descendant.
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if id(item) in seen:
                continue
            seen.add(id(item))
            if not all(isinstance(key, str) for key in item):
                items = [(key if isinstance(key, str) else to_wire_string(key), value) for key, value in item.items()]
                item.clear()
                item.update(items)
            stack.extend(item.values())
        elif isinstance(item, list):
            if id(item) in seen:
                continue
            seen.add(id(item))
            stack.extend(item)


def _has_no_decimals(value: object) -> bool:
    try:
        # Raises on `Decimal`, and is faster than looking at every value.
        marshal.dumps(value)  # type: ignore[arg-type]  # Unsupported types are what this call detects
    except ValueError:
        # Other types fail too, so there may still be none.
        return False
    return True


def replace_decimals(document: object) -> None:
    """Write every finite `Decimal` in place as the number read from its JSON text, e.g. `Decimal("1.5")` as `1.5`."""
    if _has_no_decimals(document):
        return
    stack = [document]
    # YAML anchors can make a container its own descendant.
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if not isinstance(item, (dict, list)) or id(item) in seen:
            continue
        seen.add(id(item))
        for key, value in item.items() if isinstance(item, dict) else enumerate(item):
            if isinstance(value, (dict, list)):
                stack.append(value)
            elif isinstance(value, Decimal) and value.is_finite():
                item[key] = _decimal_as_number(value)


def _decimal_as_number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def decimals_as_numbers(value: object) -> object:
    """`value` with every finite `Decimal` as a JSON number, copied if it holds any."""
    if _has_no_decimals(value):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return _decimal_as_number(value)
    if isinstance(value, dict):
        return {key: decimals_as_numbers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [decimals_as_numbers(item) for item in value]
    return value


def diff(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """Entries of `right` that are missing from `left` or differ there."""
    diff = {}
    for key, value in right.items():
        if key not in left or left[key] != value:
            diff[key] = value
    return diff


def merge_at(data: dict[str, Any], data_key: str, new: dict[str, Any]) -> None:
    original = data[data_key] or {}
    for key, value in new.items():
        original[key] = value
    data[data_key] = original


@overload
def transform(
    schema: dict[str, Any], callback: Callable, *args: Any, **kwargs: Any
) -> dict[str, Any]: ...  # pragma: no cover


@overload
def transform(schema: list, callback: Callable, *args: Any, **kwargs: Any) -> list: ...  # pragma: no cover


@overload
def transform(schema: str, callback: Callable, *args: Any, **kwargs: Any) -> str: ...  # pragma: no cover


@overload
def transform(schema: float, callback: Callable, *args: Any, **kwargs: Any) -> float: ...  # pragma: no cover


@overload
def transform(schema: JsonValue, callback: Callable, *args: Any, **kwargs: Any) -> JsonValue: ...  # pragma: no cover


def transform(schema: JsonValue, callback: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> JsonValue:
    if isinstance(schema, dict):
        schema = callback(schema, *args, **kwargs)
        for key, sub_item in schema.items():
            schema[key] = transform(sub_item, callback, *args, **kwargs)
    elif isinstance(schema, list):
        schema = [transform(sub_item, callback, *args, **kwargs) for sub_item in schema]
    return schema


class Unresolvable: ...


UNRESOLVABLE = Unresolvable()


def encode_pointer_segment(segment: str) -> str:
    return segment.replace("~", "~0").replace("/", "~1")


def decode_pointer_segment(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def is_array_index(segment: str) -> bool:
    """Whether a path segment is an array index; non-ASCII digits such as `²` are object keys."""
    return segment.isascii() and segment.isdigit()


def as_index_or_key(segment: str) -> str | int:
    """`"0"` -> 0 for array indices, any other segment unchanged."""
    return int(segment) if is_array_index(segment) else segment


def format_body_key(path: Iterable[str | int]) -> str:
    """`("items", 0, "id")` -> `"items/0/id"`, the key a nested body field is required and captured under."""
    return "/".join(map(str, path))


def split_body_key(key: str) -> list[str]:
    """`"items/0/id"` -> `["items", "0", "id"]`, every segment kept as text."""
    return key.split("/")


def format_body_path(path: Iterable[str]) -> str:
    """`("items", "and/or")` -> `"/items/and~1or"`, the path a body binding or a body draw is recorded under."""
    return "/" + format_body_key(map(encode_pointer_segment, path))


def split_body_path(body_path: str) -> list[str]:
    """`"/items/and~1or"` -> `["items", "and/or"]`, every segment kept as text."""
    return list(iter_decoded_pointer_segments(body_path))


def iter_decoded_pointer_segments(pointer: str) -> Iterator[str]:
    return map(decode_pointer_segment, pointer.split("/")[1:])


def resolve_pointer(document: object, pointer: str) -> object | Unresolvable:
    """Adapted from `serde_json` (https://github.com/serde-rs/json/blob/master/src/value/mod.rs#L751)."""
    if not pointer:
        return document
    if not pointer.startswith("/"):
        return UNRESOLVABLE

    return resolve_path(document, iter_decoded_pointer_segments(pointer))


def resolve_path(document: object, path: Iterable[str | int]) -> object | Unresolvable:
    target: object = document
    for token in path:
        if isinstance(target, dict):
            target = target.get(token, UNRESOLVABLE)
            if target is UNRESOLVABLE:
                return UNRESOLVABLE
        elif isinstance(target, list):
            try:
                target = target[int(token)]
            except (IndexError, ValueError):
                return UNRESOLVABLE
        else:
            return UNRESOLVABLE
    return target


def resolve_pointer_all(document: object, pointer: str) -> list[object] | Unresolvable:
    """Every match of a JSON Pointer whose `*` segments fan out over arrays.

    `UNRESOLVABLE` only when the pointer is malformed or fails before any `*`; later failures drop that branch.
    """
    if not pointer:
        return [document]
    if not pointer.startswith("/"):
        return UNRESOLVABLE
    return _resolve_all(document, list(iter_decoded_pointer_segments(pointer)))


def _resolve_all(target: object, segments: list[str]) -> list[object] | Unresolvable:
    if not segments:
        return [target]
    head, *rest = segments
    if head == "*":
        if not isinstance(target, list):
            return []
        results: list[object] = []
        for item in target:
            sub = _resolve_all(item, rest)
            if isinstance(sub, list):
                results.extend(sub)
        return results
    if isinstance(target, dict):
        if head not in target:
            return UNRESOLVABLE
        return _resolve_all(target[head], rest)
    if isinstance(target, list):
        try:
            return _resolve_all(target[int(head)], rest)
        except (IndexError, ValueError):
            return UNRESOLVABLE
    return UNRESOLVABLE
