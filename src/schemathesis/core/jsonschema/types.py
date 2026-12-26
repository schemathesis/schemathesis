from collections.abc import Collection, Iterator, Mapping
from typing import Any

JsonSchemaObject = dict[str, Any]
JsonSchema = JsonSchemaObject | bool

JsonValue = dict[str, "JsonValue"] | list["JsonValue"] | str | int | float | bool | None

ANY_TYPE = ["null", "boolean", "number", "string", "array", "object"]
ALL_TYPES = ["null", "boolean", "integer", "number", "string", "array", "object"]


def iter_objects(value: object) -> Iterator[dict[str, Any]]:
    """Every object nested in a JSON-shaped value, itself included."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def get_types(schema: JsonSchema) -> list[str]:
    if isinstance(schema, bool):
        return ANY_TYPE
    ty = schema.get("type", ANY_TYPE)
    if isinstance(ty, str):
        return [ty]
    if ty is ANY_TYPE or not isinstance(ty, list):
        return list(ANY_TYPE)
    return [t for t in ALL_TYPES if t in ty]


def declared_types(schema: Mapping[str, Any]) -> frozenset[str] | None:
    """Types the `type` keyword of `schema` lists; `None` without one."""
    declared = schema.get("type")
    if isinstance(declared, str):
        return frozenset((declared,))
    if isinstance(declared, list):
        return frozenset(item for item in declared if isinstance(item, str))
    return None


def declares_type(schema: Mapping[str, Any], name: str) -> bool:
    """Whether the `type` keyword of `schema` lists `name`; a schema without `type` lists nothing."""
    declared = schema.get("type")
    return name in declared if isinstance(declared, list) else declared == name


def intersect_types(left: Collection[str], right: Collection[str]) -> list[str]:
    """Types both sides allow, in the order of `left`."""
    shared = [name for name in left if name in right]
    # Every integer is a number, so listing both still allows the integers.
    if "integer" not in shared and (
        ("integer" in left and "number" in right) or ("number" in left and "integer" in right)
    ):
        shared.append("integer")
    return shared


def as_object_schema(schema: JsonSchema) -> JsonSchemaObject:
    """A schema written as `true` / `false`, rewritten as the equivalent object schema."""
    if isinstance(schema, bool):
        return {} if schema else {"not": {}}
    return schema


def to_json_type_name(v: object) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, dict):
        return "object"
    if isinstance(v, list):
        return "array"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    return type(v).__name__
