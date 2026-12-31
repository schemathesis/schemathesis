"""Rules for writing values as parts of multipart bodies."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from schemathesis.core.jsonschema import get_types, iter_branches, resolve_ref_in_bundle_of
from schemathesis.core.jsonschema.types import JsonSchemaObject, declared_types


@dataclass(slots=True, frozen=True)
class FormField:
    """How a declared field of a multipart form is written."""

    schema: JsonSchemaObject
    # Media type of the field's parts; `None` for plain text.
    content_type: str | None

    @property
    def is_file(self) -> bool:
        """Whether the field is sent as a file, with a filename in its `Content-Disposition`."""
        return is_sent_as_file(self.schema)

    @property
    def holds_files(self) -> bool:
        """Whether each item of the field's array is sent as a file."""
        return any(_declares_file(schema.get("items")) for schema in _with_branches(self.schema))

    @property
    def item_schema(self) -> JsonSchemaObject | None:
        """Schema of array items, which are separate parts under the field's media type."""
        # Optional arrays declare the array alone in an `anyOf` branch next to `null`.
        for group in _alternative_groups(self.schema):
            branch = group[0]
            items = branch.get("items", {})
            if len(group) == 1 and "type" in branch and "array" in get_types(branch) and isinstance(items, dict):
                return items
        return None


def is_sent_as_file(schema: JsonSchemaObject) -> bool:
    """Whether a form field with this schema is sent as a file."""
    return any(_declares_file(branch) for branch in _with_branches(schema))


def default_field_content_type(schema: JsonSchemaObject) -> str | None:
    """Media type of a form field without a declared one; `None` for plain text."""
    # Default nested-object / array form-parts to JSON so the wire payload is parsable.
    if _part_declares(schema, _declares_structure):
        return "application/json"
    # Binary and untyped parts default to bytes; receivers read a part without a media type as text.
    if _part_declares(schema, _declares_binary) or not _part_declares(schema, lambda part: "type" in part):
        return "application/octet-stream"
    return None


def default_positional_content_type(
    schema: JsonSchemaObject, root_schema: JsonSchemaObject, *, ref_siblings_apply: bool
) -> str:
    """Media type of an unnamed part without a declared one."""
    # An array item is one part, so an array of primitives is JSON too, unlike a named field sent as repeated parts.
    if any(
        all(
            _declares_structure(resolve_ref_in_bundle_of(branch, root_schema, ref_siblings_apply=ref_siblings_apply))
            for branch in group
        )
        for group in _alternative_groups(schema)
    ):
        return "application/json"
    if holds_bytes(schema):
        return "application/octet-stream"
    return "text/plain"


def holds_bytes(schema: JsonSchemaObject) -> bool:
    """Whether a part is raw bytes: a value of any type, or an encoded or binary string."""
    return "type" not in schema or _declares_binary(schema)


def _declares_binary(schema: JsonSchemaObject) -> bool:
    """Whether the schema describes bytes: a `contentEncoding` or `format: binary` string, or a Swagger 2.0 file."""
    return "contentEncoding" in schema or schema.get("format") == "binary" or schema.get("type") == "file"


def _declares_file(schema: object) -> bool:
    if not isinstance(schema, dict):
        return False
    # OpenAPI 3.1 writes `format: binary` as `contentMediaType: application/octet-stream` and `format: byte` as
    # `contentEncoding: base64`. Any other media type annotates string content and stays a plain form field.
    return (
        schema.get("format") in ("binary", "base64")
        or schema.get("contentMediaType") == "application/octet-stream"
        or schema.get("contentEncoding") == "base64"
    )


def _with_branches(schema: JsonSchemaObject) -> list[JsonSchemaObject]:
    # Optional uploads declare the file in one `anyOf` branch next to `null`.
    branches = iter_branches(schema, ("anyOf", "oneOf", "allOf"))
    return [schema, *(branch for branch in branches if isinstance(branch, dict))]


def _part_schema(schema: JsonSchemaObject) -> JsonSchemaObject:
    # An array part takes the default of its items; absent or `{}` items default to bytes like any untyped part.
    items = schema.get("items")
    if isinstance(items, dict):
        return items
    if [ty for ty in get_types(schema) if ty != "null"] == ["array"]:
        return {}
    return schema


def _declares_structure(schema: JsonSchemaObject) -> bool:
    types = declared_types(schema)
    if types is not None:
        return not types.isdisjoint({"object", "array"})
    return "properties" in schema or "items" in schema or "additionalProperties" in schema


def _part_declares(schema: JsonSchemaObject, declares: Callable[[JsonSchemaObject], bool]) -> bool:
    """Whether every schema in at least one of the part's alternative groups passes `declares`."""
    return any(all(declares(_part_schema(branch)) for branch in group) for group in _alternative_groups(schema))


def _alternative_groups(schema: JsonSchemaObject) -> list[list[JsonSchemaObject]]:
    """Groups to test: the schema alone, each `allOf` member alone, the non-null `anyOf`/`oneOf` branches together."""
    groups = [[schema]]
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        groups.extend([branch] for branch in all_of if isinstance(branch, dict))
    # Optional fields declare their structure in an `anyOf` branch next to `null`; a mixed union may hold raw text.
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            alternatives = [branch for branch in branches if isinstance(branch, dict) and branch.get("type") != "null"]
            if alternatives:
                groups.append(alternatives)
    return groups
