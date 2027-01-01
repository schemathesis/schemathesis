from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeAlias

from schemathesis.core.jsonschema import ALL_KEYWORDS
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY, bundle
from schemathesis.core.jsonschema.resolver import Resolver
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, get_types, to_json_type_name
from schemathesis.core.text import to_snake_case
from schemathesis.core.transforms import encode_pointer_segment
from schemathesis.specs.openapi.adapter.parameters import resource_name_from_ref
from schemathesis.specs.openapi.adapter.references import declared_reference, maybe_resolve_with_resolver
from schemathesis.specs.openapi.stateful.dependencies import naming

ROOT_POINTER = "/"
SCHEMA_KEYS = frozenset(
    {
        "propertyNames",
        "contains",
        "if",
        "items",
        "oneOf",
        "anyOf",
        "additionalProperties",
        "then",
        "else",
        "not",
        "additionalItems",
        "allOf",
    }
)
SCHEMA_OBJECT_KEYS = frozenset({"dependencies", "properties", "patternProperties"})
# Resolved targets shared by several references, by identity, next to their flattened form once known.
FlattenCache: TypeAlias = dict[int, tuple[JsonSchemaObject, JsonSchemaObject | None]]


def resolve_all_refs(schema: JsonSchemaObject, flattened: FlattenCache) -> dict[str, Any]:
    if not schema:
        return schema
    bundled = schema.get(BUNDLE_STORAGE_KEY, {})

    resolved_cache: dict[str, dict[str, Any]] = {}
    in_flight: set[str] = set()

    def resolve(ref: str) -> dict[str, Any]:
        # References here are bundled, so a key lookup resolves them
        if ref in resolved_cache:
            return resolved_cache[ref]
        if ref in in_flight:
            # Cycle: deeper levels repeat property names that the enclosing level already has
            return {}
        key = ref.split("/")[-1]
        in_flight.add(ref)
        try:
            # No clone needed: the schema was cloned during conversion to JSON Schema
            result = resolve_all_refs_inner(bundled[key], resolve=resolve, flattened=flattened)
        finally:
            in_flight.discard(ref)
        resolved_cache[ref] = result
        flattened[id(result)] = (result, None)
        return result

    return resolve_all_refs_inner(schema, resolve=resolve, flattened=flattened)


def resolve_all_refs_inner(
    schema: JsonSchema, *, resolve: Callable[[str], dict[str, Any]], flattened: FlattenCache
) -> dict[str, Any]:
    if schema is True:
        return {}
    if schema is False:
        return {"not": {}}
    if not schema:
        return schema

    reference = schema.get("$ref")
    if reference is not None and not isinstance(reference, str):
        # A non-string `$ref` refers to nothing
        del schema["$ref"]
    elif reference is not None:
        resolved = resolve(reference)
        if len(schema) == 1 or (len(schema) == 2 and BUNDLE_STORAGE_KEY in schema):
            return resolved
        del schema["$ref"]
        schema.pop(BUNDLE_STORAGE_KEY, None)
        schema.pop("example", None)
        # Siblings win over the target they augment, and every property name survives either way.
        return _flatten_all_of(
            {"allOf": [resolve_all_refs_inner(schema, resolve=resolve, flattened=flattened), resolved]}, flattened
        )

    for key, value in schema.items():
        if key in SCHEMA_KEYS:
            if isinstance(value, list):
                schema[key] = [
                    resolve_all_refs_inner(v, resolve=resolve, flattened=flattened) if isinstance(v, dict) else v
                    for v in value
                ]
            elif isinstance(value, dict):
                schema[key] = resolve_all_refs_inner(value, resolve=resolve, flattened=flattened)
        if key in SCHEMA_OBJECT_KEYS and isinstance(value, dict):
            schema[key] = {
                k: resolve_all_refs_inner(v, resolve=resolve, flattened=flattened) if isinstance(v, dict) else v
                for k, v in value.items()
            }
    return schema


def flatten_schema(
    schema: dict[str, Any],
    resolver: Resolver,
    *,
    nullable_keyword: str = "nullable",
) -> Mapping[str, Any]:
    """Flatten the schema for resource discovery, preserving every property name."""
    from schemathesis.specs.openapi.converter import to_json_schema

    # Discovery needs all references resolvable and non-recursive; bundling solves that.
    bundled = bundle(schema, resolver).schema
    # Bring keywords such as `nullable` and malformed patterns to standard JSON Schema.
    bundled = to_json_schema(bundled, nullable_keyword, update_quantifiers=False)
    if not isinstance(bundled, dict):
        return {} if bundled is True else {"not": {}}
    # Flatten first: sibling `$ref` branches collapse to the first one instead of inlining and over-merging all of them.
    # Resolved targets are shared by their references; flattening each once keeps this linear in the schema size.
    flattened: FlattenCache = {}
    resolved = resolve_all_refs(_flatten_all_of(bundled, {}), flattened)
    resolved.pop(BUNDLE_STORAGE_KEY, None)
    if isinstance(resolved, dict) and ("allOf" in resolved or "anyOf" in resolved or "oneOf" in resolved):
        return _flatten_all_of(resolved, flattened)
    return resolved


def _combine_branch_values(existing: Any, incoming: Any, flattened: FlattenCache) -> Any:
    # Dicts merge, so a later branch keeps sub-fields the base only outlined; earlier branches win on plain keywords.
    if isinstance(existing, dict) and isinstance(incoming, dict):
        return _flatten_all_of({"allOf": [existing, incoming]}, flattened)
    return existing if existing is not None else incoming


def _flatten_all_of(schema: JsonSchemaObject, flattened: FlattenCache) -> JsonSchemaObject:
    # Union `properties` and `required` across `allOf` branches so every property name survives for FK discovery.
    shared = flattened.get(id(schema))
    if shared is not None and shared[1] is not None:
        return shared[1]
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        properties: dict[str, Any] = {}
        required: list[str] = []
        rest: dict[str, Any] = {}
        for branch in ({key: value for key, value in schema.items() if key != "allOf"}, *all_of):
            if not isinstance(branch, dict):
                continue
            for key, value in _flatten_all_of(branch, flattened).items():
                if key == "properties" and isinstance(value, dict):
                    for name, sub in value.items():
                        properties[name] = _combine_branch_values(properties.get(name), sub, flattened)
                elif key == "required" and isinstance(value, list):
                    for name in value:
                        if name not in required:
                            required.append(name)
                elif key == "items":
                    rest["items"] = _combine_branch_values(rest.get("items"), value, flattened)
                else:
                    rest.setdefault(key, value)
        result = dict(rest)
        if properties:
            result["properties"] = properties
        if required:
            result["required"] = required
    else:
        result = schema
    # Recurse into nested schemas so `allOf` wrapped inside properties or array items is flattened too.
    for key, value in result.items():
        if key in SCHEMA_KEYS:
            if isinstance(value, list):
                result[key] = [_flatten_all_of(item, flattened) if isinstance(item, dict) else item for item in value]
            elif isinstance(value, dict):
                result[key] = _flatten_all_of(value, flattened)
        elif key in SCHEMA_OBJECT_KEYS and isinstance(value, dict):
            result[key] = {
                name: _flatten_all_of(sub, flattened) if isinstance(sub, dict) else sub for name, sub in value.items()
            }
    if shared is not None:
        flattened[id(schema)] = (schema, result)
        # The result is flat already and other parents of the target reach it too.
        flattened[id(result)] = (result, result)
    return result


def try_unwrap_composition(schema: Mapping[str, Any], resolver: Resolver) -> Mapping[str, Any]:
    """First structured `anyOf`/`oneOf` alternative, or `schema` when none is structured."""
    keys = ("anyOf", "oneOf")
    composition_key = None
    for key in keys:
        if key in schema:
            composition_key = key
            break

    if composition_key is None:
        return schema

    alternatives = schema[composition_key]

    if not isinstance(alternatives, list):
        return schema

    interesting = _filter_composition_alternatives(alternatives, resolver)

    if not interesting:
        return schema

    # TODO: Support multiple alternatives
    return interesting[0]


def try_unwrap_all_of(schema: Mapping[str, Any]) -> Mapping[str, Any]:
    alternatives = schema.get("allOf")
    if not isinstance(alternatives, list):
        return schema

    interesting = []

    for subschema in alternatives:
        if isinstance(subschema, dict) and _is_interesting_schema(subschema):
            interesting.append(subschema)

    if len(interesting) == 1:
        return interesting[0]
    return schema


def _filter_composition_alternatives(alternatives: list[JsonSchema], resolver: Resolver) -> list[JsonSchemaObject]:
    interesting: list[JsonSchemaObject] = []

    for alternative_schema in alternatives:
        if not isinstance(alternative_schema, dict):
            continue
        _, resolved = maybe_resolve_with_resolver(alternative_schema, resolver)

        if _is_interesting_schema(resolved):
            # Keep the unresolved alternative so its `$ref` survives
            interesting.append(alternative_schema)

    return interesting


def _is_interesting_schema(schema: Mapping[str, Any]) -> bool:
    """True for references, compositions, arrays of interesting items, and non-primitive schemas with keywords."""
    if "$ref" in schema:
        return True

    declared = schema.get("type")
    types = [ty for ty in (declared if isinstance(declared, list) else [declared]) if ty != "null"]

    if all(ty in ("string", "number", "integer", "boolean") for ty in types):
        return False

    if types == ["array"]:
        items = schema.get("items")
        if not isinstance(items, dict):
            return False
        return _is_interesting_schema(items)

    if any(key in schema for key in ["allOf", "anyOf", "oneOf"]):
        return True

    return bool(set(schema).intersection(ALL_KEYWORDS))


@dataclass(slots=True)
class UnwrappedSchema:
    pointer: str
    schema: Mapping[str, Any]
    ref: str | None
    # Resolves references inside `schema`, which may live in another document than the response.
    resolver: Resolver


def unwrap_schema(schema: Mapping[str, Any], path: str, parent_ref: str | None, resolver: Resolver) -> UnwrappedSchema:
    # Array at root
    if schema.get("type") == "array":
        return UnwrappedSchema(pointer="/", schema=schema, ref=None, resolver=resolver)

    properties = schema.get("properties", {})

    # HAL _embedded (Spring-specific)
    hal_field = _detect_hal_embedded(schema)
    if hal_field:
        embedded_schema = properties["_embedded"]
        embedded_resolver, resolved_embedded = maybe_resolve_with_resolver(embedded_schema, resolver)
        resource_schema = resolved_embedded.get("properties", {}).get(hal_field, {})
        resource_resolver, resolved_resource = maybe_resolve_with_resolver(resource_schema, embedded_resolver)

        return UnwrappedSchema(
            pointer=f"/_embedded/{encode_pointer_segment(hal_field)}",
            schema=resolved_resource,
            ref=declared_reference(resource_schema),
            resolver=resource_resolver,
        )

    # Pagination wrapper
    array_field = _pagination_list_field(schema=schema, path=path, parent_ref=parent_ref, resolver=resolver)
    if array_field:
        array_schema = properties[array_field]
        unwrapped_resolver, resolved = maybe_resolve_with_resolver(array_schema, resolver)
        pointer = f"/{encode_pointer_segment(array_field)}"
        ref = declared_reference(array_schema)

        # List items may wrap the resource under a tag
        if resolved.get("type") == "array" or "items" in resolved:
            nested_items = resolved.get("items")
            if isinstance(nested_items, dict):
                items_resolver, resolved_items = maybe_resolve_with_resolver(nested_items, unwrapped_resolver)
                external_tag = _detect_externally_tagged_pattern(resolved_items, path, parent_ref, items_resolver)
                if external_tag:
                    external_tag_, uses_parent_ref = external_tag
                    nested_properties = resolved_items["properties"][external_tag_]
                    unwrapped_resolver, resolved = maybe_resolve_with_resolver(nested_properties, items_resolver)
                    resolved = try_unwrap_composition(resolved, unwrapped_resolver)
                    if uses_parent_ref:
                        ref = parent_ref
                    else:
                        ref = declared_reference(resolved) or declared_reference(nested_properties) or ref
                    unwrapped_resolver, resolved = maybe_resolve_with_resolver(resolved, unwrapped_resolver)
                    # Every list element has its own tagged resource.
                    pointer += f"/*/{encode_pointer_segment(external_tag_)}"

        return UnwrappedSchema(pointer=pointer, schema=resolved, ref=ref, resolver=unwrapped_resolver)

    # External tag
    external_tag = _detect_externally_tagged_pattern(schema, path, parent_ref, resolver)
    if external_tag:
        external_tag_, uses_parent_ref = external_tag
        tagged_schema = properties[external_tag_]
        tagged_resolver, resolved_tagged = maybe_resolve_with_resolver(tagged_schema, resolver)

        resolved = try_unwrap_all_of(resolved_tagged)
        ref = (
            parent_ref
            if uses_parent_ref
            else declared_reference(resolved)
            or declared_reference(resolved_tagged)
            or declared_reference(tagged_schema)
        )

        tagged_resolver, resolved = maybe_resolve_with_resolver(resolved, tagged_resolver)
        return UnwrappedSchema(
            pointer=f"/{encode_pointer_segment(external_tag_)}", schema=resolved, ref=ref, resolver=tagged_resolver
        )

    # No wrapper: a single object at root
    return UnwrappedSchema(pointer="/", schema=schema, ref=declared_reference(schema), resolver=resolver)


def _detect_hal_embedded(schema: Mapping[str, Any]) -> str | None:
    """Array property under HAL `_embedded`, as in Spring Data REST's `{_embedded: {users: [...]}}`."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None
    embedded = properties.get("_embedded")

    if not isinstance(embedded, dict):
        return None

    embedded_properties = embedded.get("properties", {})

    for name, subschema in embedded_properties.items():
        if isinstance(subschema, dict) and subschema.get("type") == "array":
            return name

    return None


def _pagination_list_field(
    schema: Mapping[str, Any], path: str, parent_ref: str | None, resolver: Resolver
) -> str | None:
    """Name of the array field when `schema` wraps a list, e.g. `{data: [...], total: 5}`."""
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return None

    metadata_fields = frozenset(["links", "errors"])

    # Arrays of primitives act as metadata, e.g. Docker `/volumes` returns `{Volumes: [Volume], Warnings: [string]}`
    arrays = []
    for name, subschema in properties.items():
        if name in metadata_fields:
            continue
        if isinstance(subschema, dict):
            _, subschema = maybe_resolve_with_resolver(subschema, resolver)
            if subschema.get("type") == "array":
                items = subschema.get("items")
                if isinstance(items, dict) and items.get("type") in ("string", "integer", "number", "boolean"):
                    continue
                arrays.append(name)

    if len(arrays) != 1:
        return None

    array_field = arrays[0]

    common_data_fields = {
        "data",
        "items",
        "results",
        "value",
        "content",
        "elements",
        "records",
        "list",
        "rows",
        "entries",
    }

    if parent_ref:
        resource_name = resource_name_from_ref(parent_ref)
        resource_name = naming.strip_affixes(resource_name, ["get", "create", "list", "delete"], ["response"])
        common_data_fields.add(resource_name.lower())

    matched_via_known_wrapper = array_field.lower() in common_data_fields

    if not matched_via_known_wrapper:
        # `/items/runner-groups` -> `RunnerGroup` -> `runner_groups`
        resource_name_from_path = naming.resource_name_from_path(path)
        if resource_name_from_path is None:
            return None

        plural = naming.to_plural(to_snake_case(resource_name_from_path))
        singular = to_snake_case(resource_name_from_path).lower()
        array_field_lower = array_field.lower()
        # Exact match covers uncountable nouns (`compliance`), suffix match compound keys (`source_fields` for `Field`)
        if array_field_lower not in {plural, singular} and not any(
            array_field_lower.endswith(f"_{candidate}") or array_field_lower.endswith(f"-{candidate}")
            for candidate in (plural, singular)
        ):
            return None

    others = [p for p in properties if p != array_field]

    pagination_indicators = {
        "count",
        "total",
        "totalcount",
        "totalelements",
        "totalsize",
        "done",
        "kind",
        "metadata",
        "page",
        "pagenumber",
        "currentpage",
        "next",
        "previous",
        "prev",
        "nextpage",
        "prevpage",
        "nextpageurl",
        "prevpageurl",
        "nextpagetoken",
        "cursor",
        "nextcursor",
        "nextlink",
        "endcursor",
        "hasmore",
        "hasnextpage",
        "haspreviouspage",
        "pagesize",
        "perpage",
        "limit",
        "size",
        "pageinfo",
        "pagination",
        "links",
        "meta",
    }

    has_pagination_metadata = any(naming.normalize_for_matching(prop) in pagination_indicators for prop in others)

    # Other names need pagination metadata or at most 2 properties; a single resource may also have one array field
    if matched_via_known_wrapper or has_pagination_metadata or len(properties) <= 2:
        return array_field

    return None


def _detect_externally_tagged_pattern(
    schema: Mapping[str, Any], path: str, parent_ref: str | None, resolver: Resolver
) -> tuple[str, bool] | None:
    """Property named after the path resource, e.g. `GET /users` -> `{"Users": ...}`; flags names from `parent_ref`."""
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return None

    resource_name = naming.resource_name_from_path(path)

    if not resource_name:
        return None

    # `DataRequest` -> `datarequest`, `datarequests`, `data_request`
    possible_names = {
        resource_name.lower(),
        naming.to_plural(resource_name.lower()),
        to_snake_case(resource_name),
    }
    parent_names = set()
    if parent_ref is not None:
        maybe_resource_name = resource_name_from_ref(parent_ref)
        parent_names.add(naming.to_plural(maybe_resource_name.lower()))
        parent_names.add(to_snake_case(maybe_resource_name))
        possible_names = possible_names.union(parent_names)

    for name, subschema in properties.items():
        if name.lower() not in possible_names:
            continue

        if isinstance(subschema, dict) and "object" in get_types(subschema) and not _is_map(subschema, resolver):
            return name, name.lower() in parent_names

    return None


def _is_map(schema: Mapping[str, Any], resolver: Resolver) -> bool:
    # `{additionalProperties: X}` holds arbitrary keys, never a resource's fields.
    schema_resolver, resolved = maybe_resolve_with_resolver(schema, resolver)
    _, resolved = maybe_resolve_with_resolver(try_unwrap_all_of(resolved), schema_resolver)
    return "additionalProperties" in resolved and not any(
        keyword in resolved for keyword in ("properties", "allOf", "oneOf", "anyOf")
    )


# Links read identifiers near the top of a response
_MAX_VALUE_DEPTH = 16


def schema_from_value(value: object, *, max_depth: int = _MAX_VALUE_DEPTH) -> JsonSchemaObject:
    """Schema with the types, fields and items `value` has; deeper than `max_depth`, types only."""
    if isinstance(value, dict):
        fields = value.items() if max_depth else ()
        return {
            "type": "object",
            "properties": {name: schema_from_value(item, max_depth=max_depth - 1) for name, item in fields},
        }
    if isinstance(value, list):
        items = value if max_depth else []
        return {
            "type": "array",
            "items": merge_value_schemas([schema_from_value(item, max_depth=max_depth - 1) for item in items]),
        }
    return {} if value is None else {"type": to_json_type_name(value)}


def merge_value_schemas(schemas: list[JsonSchemaObject]) -> JsonSchemaObject:
    """One schema with the fields and items of all `schemas`; empty when they are of different types."""
    types = {schema["type"] for schema in schemas if "type" in schema}
    if len(types) != 1:
        return {}
    [merged_type] = types
    merged: JsonSchemaObject = {"type": merged_type}
    if merged_type == "object":
        properties: dict[str, list[JsonSchemaObject]] = {}
        for schema in schemas:
            for name, subschema in schema.get("properties", {}).items():
                properties.setdefault(name, []).append(subschema)
        merged["properties"] = {name: merge_value_schemas(subschemas) for name, subschemas in properties.items()}
    elif merged_type == "array":
        merged["items"] = merge_value_schemas([schema["items"] for schema in schemas if "items" in schema])
    return merged
