from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from schemathesis.core import media_types
from schemathesis.core.errors import InvalidSchema, MalformedMediaType
from schemathesis.core.jsonschema import maybe_resolve_bundled, resolve_bundled_ref, schema_with_bundle
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, get_type
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import format_body_key
from schemathesis.specs.openapi.adapter.parameters import resource_name_from_ref
from schemathesis.specs.openapi.converter import is_read_only
from schemathesis.specs.openapi.stateful.dependencies import naming
from schemathesis.specs.openapi.stateful.dependencies.models import (
    ANY_VALUE_TYPES,
    NULL_ONLY,
    SCALAR_TYPES,
    BodyPath,
    Cardinality,
    DeferredBindings,
    DefinitionSource,
    InputSlot,
    NestedFKCache,
    OperationMap,
    OperationNode,
    OutputSlot,
    ResourceDefinition,
    ResourceMap,
    declared_types,
    field_value_types,
    find_input,
    holds_only_array_values,
    holds_only_arrays,
    infer_fk_target,
    iter_all_of_chain,
    iter_array_items,
)
from schemathesis.specs.openapi.stateful.dependencies.resources import (
    InferenceState,
    allowed_values,
    cached_resources_from_responses,
    contains_value,
    declared_field_values,
    write_only_fields,
)
from schemathesis.specs.openapi.stateful.dependencies.schemas import try_unwrap_all_of

if TYPE_CHECKING:
    from schemathesis.specs.openapi.adapter.parameters import OpenApiBody, OpenApiParameter
    from schemathesis.specs.openapi.schemas import APIOperation, OpenApiSchema


def extract_inputs(
    *,
    operation: APIOperation,
    state: InferenceState,
    deferred: DeferredBindings,
) -> Iterator[InputSlot]:
    """Resources the operation's inputs need (`userId` -> `User`), adding placeholders for undiscovered ones.

    A `<word>_name` body field adds a placeholder only when a path segment or component schema backs the name.
    """
    known_dependencies = set()
    # Updates address the resource bound by the trailing path parameter, e.g. `PATCH /users/{userId}`.
    updated_parameter = (
        naming.trailing_path_parameter(operation.path) if operation.method.lower() in ("put", "patch") else None
    )
    updated_resource = None
    for param in operation.iter_parameters():
        input_slot = _resolve_parameter_dependency(
            parameter_name=param.name,
            parameter_schema=_parameter_schema(param),
            parameter_types=declared_parameter_types(param),
            parameter_location=param.location,
            operation=operation,
            state=state,
        )
        if input_slot is not None:
            if input_slot.resource.source >= DefinitionSource.SCHEMA_WITH_PROPERTIES:
                known_dependencies.add(input_slot.resource.name)
            if param.location == ParameterLocation.PATH and param.name == updated_parameter:
                updated_resource = input_slot.resource.name
            yield input_slot
        elif param.location == ParameterLocation.PATH:
            owner = naming.owning_resource(param.name, operation.path)
            if owner is not None:
                deferred.field_named_path_parameters.append((owner, param.name))
        elif param.location == ParameterLocation.QUERY:
            deferred.named_query_parameters.append((param.name, _parameter_schema(param)))

    json_bodies, form_bodies = _bodies_by_kind(operation)
    # Link values fill whichever body variant is sent, so form fields matter only when there is no JSON variant.
    for body in json_bodies or form_bodies:
        yield from _resolve_body_dependencies(
            body=body,
            operation=operation,
            resources=state.resources,
            known_dependencies=known_dependencies,
            nested_fk_cache=state.nested_fk_cache,
            updated_resource=updated_resource,
            deferred=deferred,
            candidate_resource_names=state.candidate_resource_names,
        )


def _bodies_by_kind(operation: APIOperation) -> tuple[list[OpenApiBody], list[OpenApiBody]]:
    """JSON and form bodies of `operation`; bodies of other or malformed media types are left out."""
    json_bodies = []
    form_bodies = []
    for body in operation.body:
        try:
            media_type = media_types.parse(body.media_type)
        except MalformedMediaType:
            continue
        if media_types.is_json_parts(media_type):
            json_bodies.append(body)
        elif media_types.is_form_parts(media_type):
            form_bodies.append(body)
    return json_bodies, form_bodies


def _parameter_schema(parameter: OpenApiParameter) -> JsonSchema:
    try:
        return parameter.raw_schema
    except InvalidSchema:
        return {}


def declared_parameter_types(parameter: OpenApiParameter) -> list[str]:
    try:
        return get_type(parameter.raw_schema)
    except InvalidSchema:
        return []


def _resolve_parameter_dependency(
    *,
    parameter_name: str,
    parameter_schema: JsonSchema,
    parameter_types: list[str],
    parameter_location: ParameterLocation,
    operation: APIOperation,
    state: InferenceState,
) -> InputSlot | None:
    """Bind a parameter to its resource (`userId` -> `User`).

    Lookup order: a schema-defined resource, this operation's responses, a resource sharing the suffix, a placeholder.
    """
    resource_name = naming.from_parameter(
        parameter=parameter_name, path=operation.path, query=parameter_location == ParameterLocation.QUERY
    )

    if resource_name is None:
        return None
    resources = state.resources

    resource = resources.get(resource_name)

    # A missing or weaker definition: look for a schema in this operation's responses
    if resource is None or resource.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
        resource = _find_resource_in_responses(operation=operation, resource_name=resource_name, state=state)
        if resource is not None:
            resources[resource_name] = resource

    is_suffix_matched = False
    if resource is None:
        # `file_name` infers `File`; with no `File`, try a resource like `BackupFile`
        matched_resource, matched_field = _find_matching_resource_by_suffix(
            resource_name=resource_name,
            parameter_name=parameter_name,
            operation=operation,
            state=state,
        )
        if matched_resource is not None and matched_field is not None:
            resource = matched_resource
            resource_name = matched_resource.name
            field = matched_field
            is_suffix_matched = True
        else:
            # A placeholder holding the parameter, until a schema replaces it:
            # `DELETE /users/{userId}` without a response body -> `User` with a `userId` field
            if resource_name in resources:
                # A fieldless resource takes the parameter as its field
                resources[resource_name].fields = [parameter_name]
                resources[resource_name].source = DefinitionSource.PARAMETER_INFERENCE
                state.updated_resources.add(resource_name)
                resource = resources[resource_name]
            else:
                resource = ResourceDefinition.inferred_from_parameter(
                    name=resource_name,
                    parameter_name=parameter_name,
                )
                resources[resource_name] = resource
            field = parameter_name
    else:
        field = _prefer_string_identifier(
            _match_field(parameter_name, resource_name, resource),
            resource,
            parameter_name,
            parameter_schema,
            parameter_types,
        )

    return InputSlot(
        resource=resource,
        resource_field=field,
        parameter_name=parameter_name,
        parameter_location=parameter_location,
        takes_array=_takes_array(parameter_schema),
        is_suffix_matched=is_suffix_matched,
    )


def _find_resource_in_responses(
    *,
    operation: APIOperation,
    resource_name: str,
    state: InferenceState,
) -> ResourceDefinition | None:
    """`resource_name` as this operation's responses define it."""
    for _, extracted in cached_resources_from_responses(operation=operation, state=state):
        if extracted.resource.name == resource_name:
            return extracted.resource

    return None


def _suffix_match_candidates(parameter_name: str, operation: APIOperation, state: InferenceState) -> ResourceMap:
    # `{entrypk}` keys the one resource its own operation returns: `LogEntry` elsewhere in the API, or entries listed
    # inside that response, are other resources.
    if not naming.is_concatenated_primary_key(parameter_name):
        return state.resources
    returned: ResourceMap = {}
    statuses = set()
    for response, extracted in cached_resources_from_responses(operation=operation, state=state):
        # Each response yields the resource it describes before the resources nested in it.
        if response.status_code not in statuses and extracted.cardinality == Cardinality.ONE:
            returned[extracted.resource.name] = extracted.resource
        statuses.add(response.status_code)
    return returned


def _find_matching_resource_by_suffix(
    *,
    resource_name: str,
    parameter_name: str,
    operation: APIOperation,
    state: InferenceState,
) -> tuple[ResourceDefinition, str] | tuple[None, None]:
    """A schema-defined resource whose name ends or starts with the inferred one, and its field matching the parameter.

    `file_name` -> `File` -> `BackupFile`; `group_slug` -> `Group` -> `GroupSummary`.
    """
    nested_items = _nested_items(parameter_name, resource_name, operation.path, state.item_collections)
    return next(
        (
            (candidate, field)
            for candidate, field in _iter_suffix_matches(
                resource_name=resource_name,
                parameter_name=parameter_name,
                resources=_suffix_match_candidates(parameter_name, operation, state),
            )
            if not naming.normalize_for_matching(candidate.name).endswith(nested_items)
        ),
        (None, None),
    )


def _iter_suffix_matches(
    *, resource_name: str, parameter_name: str, resources: ResourceMap
) -> Iterator[tuple[ResourceDefinition, str]]:
    resource_lower = resource_name.lower()

    for candidate_name, candidate_resource in resources.items():
        if candidate_resource.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
            continue

        candidate_lower = candidate_name.lower()

        if not (candidate_lower.endswith(resource_lower) or candidate_lower.startswith(resource_lower)):
            continue

        matched_field = naming.find_matching_field(
            parameter=parameter_name,
            resource=candidate_name,
            fields=candidate_resource.fields,
            types=candidate_resource.types,
        )
        # Every object of a framework that keys on `pk` declares one, so a bare `{id}` cannot tell `BuildItem` from
        # `BomItem` by it; `{part_pk}` refers to its resource itself.
        if matched_field is not None and (
            matched_field != "pk" or naming.normalize_for_matching(parameter_name) not in ("id", "ids", "identifier")
        ):
            yield candidate_resource, matched_field


# Keys of whatever object declares them, never of one of its parents.
_BARE_KEYS = frozenset((*naming.ID_FIELD_NAMES, "pk"))

GENERIC_FIELD_NAMES = frozenset(
    {
        "body",
        "text",
        "content",
        "message",
        "description",
    }
)


def _flatten_composition(schema: dict[str, Any], bundled: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Merge ``properties`` and ``required`` across ``allOf``/``oneOf``/``anyOf`` branches.

    First-seen property definition wins; required is a union across branches.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    for node in _composed_nodes(schema, bundled):
        node_properties = node.get("properties")
        if isinstance(node_properties, dict):
            for name, subschema in node_properties.items():
                properties.setdefault(name, subschema)
        node_required = node.get("required")
        if isinstance(node_required, list):
            required.extend(node_required)
    return properties, required


def _composed_nodes(schema: JsonSchemaObject, bundled: JsonSchemaObject) -> list[JsonSchemaObject]:
    """`schema` and the schemas its ``$ref``/``allOf``/``oneOf``/``anyOf`` name, each reference before its user."""
    nodes: list[JsonSchemaObject] = []
    seen: set[str] = set()

    def collect(node: JsonSchemaObject) -> None:
        reference = node.get("$ref")
        if isinstance(reference, str) and reference not in seen:
            seen.add(reference)
            target = bundled.get(reference.rsplit("/", 1)[-1])
            if isinstance(target, dict):
                collect(target)
        nodes.append(node)
        for key in ("allOf", "oneOf", "anyOf"):
            branches = node.get(key)
            if isinstance(branches, list):
                for branch in branches:
                    if isinstance(branch, dict):
                        collect(branch)

    collect(schema)
    return nodes


def assigns_identifier(operation: APIOperation, resource_name: str) -> bool:
    """Whether the request body declares a `readOnly` identifier of `resource_name`, which the server sets."""
    for body in operation.body:
        schema = body.raw_schema
        if not isinstance(schema, dict):
            continue
        bundled = schema.get(BUNDLE_STORAGE_KEY, {})
        properties, _ = _flatten_composition(maybe_resolve_bundled(schema), bundled)
        for name, subschema in properties.items():
            lower = name.lower()
            if (
                (lower == "id" or lower.endswith(("_id", "-id")) or name.endswith(("Id", "ID")))
                and naming.from_parameter(name, operation.path, body_field=True) == resource_name
                and is_read_only(subschema, bundled)
            ):
                return True
    return False


def is_optional_body_field(operation: APIOperation, name: str) -> bool:
    """Whether a request body of `operation` can leave out its top-level field `name`."""
    for body in operation.body:
        # Boolean schemas require no fields.
        schema = body.raw_schema if isinstance(body.raw_schema, dict) else {}
        _, required = _flatten_composition(maybe_resolve_bundled(schema), schema.get(BUNDLE_STORAGE_KEY, {}))
        if name not in required:
            return True
    return False


def _is_scalar(schema: JsonSchema) -> bool:
    return isinstance(schema, dict) and bool(SCALAR_TYPES & set(get_type(schema)))


def _takes_object(schema: object, bundled: dict[str, JsonSchema], seen: frozenset[str] = frozenset()) -> bool:
    if not isinstance(schema, dict):
        return schema is not False
    if "object" not in get_type(schema) or ("const" in schema and not isinstance(schema["const"], dict)):
        return False
    values = schema.get("enum")
    if isinstance(values, list) and not any(isinstance(value, dict) for value in values):
        return False
    negated = schema.get("not")
    if isinstance(negated, dict) and set(negated) <= {"type"} and "object" in get_type(negated):
        return False
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference not in seen:
        target = bundled.get(reference.rsplit("/", 1)[-1])
        if target is not None and not _takes_object(target, bundled, seen | {reference}):
            return False
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if isinstance(branches, list) and not any(_takes_object(branch, bundled, seen) for branch in branches):
            return False
    branches = schema.get("allOf")
    return not isinstance(branches, list) or all(_takes_object(branch, bundled, seen) for branch in branches)


def _item_fields(items: dict[str, Any], bundled: dict[str, JsonSchema]) -> frozenset[str] | None:
    if not _takes_object(items, bundled):
        return frozenset()
    properties, _ = _flatten_composition(items, bundled)
    return frozenset(properties) or None


def _resolve_body_dependencies(
    *,
    body: OpenApiBody,
    operation: APIOperation,
    resources: ResourceMap,
    known_dependencies: set[str],
    nested_fk_cache: NestedFKCache,
    updated_resource: str | None = None,
    deferred: DeferredBindings,
    candidate_resource_names: frozenset[str] = frozenset(),
) -> Iterator[InputSlot]:
    schema = body.raw_schema
    if not isinstance(schema, dict):
        return

    resolved = maybe_resolve_bundled(schema)
    bundled = schema.get(BUNDLE_STORAGE_KEY, {})

    # An array body sends the resource as its first item
    items = _array_items(resolved, bundled)
    if isinstance(items, dict):
        resource_name = body.resource_name or naming.from_path(operation.path)

        if isinstance(items.get("$ref"), str):
            schema_key = items["$ref"].split("/")[-1]
            original_ref = body.name_to_uri[schema_key]
            resource_name = resource_name_from_ref(original_ref)
        if resource_name is not None:
            resource = resources.get(resource_name)
            if resource is None:
                resource = ResourceDefinition.inferred_from_parameter(name=resource_name, parameter_name=None)
                resources[resource_name] = resource
                field = None
            else:
                field = None
            yield InputSlot(
                resource=resource,
                resource_field=field,
                parameter_name=0,
                parameter_location=ParameterLocation.BODY,
                item_fields=_item_fields(items, bundled),
                is_inline_item=not isinstance(items.get("$ref"), str),
            )

    # Flattening first lets bodies whose top level is `allOf`/`oneOf`/`anyOf` expose their fields.
    properties, required = _flatten_composition(resolved, bundled)
    path = operation.path
    for property_name, subschema in properties.items():
        # Generation never sends `readOnly` fields, so a link must not either.
        if is_read_only(subschema, bundled):
            continue
        # The bundle resolves the field's references, e.g. an `enum` behind `$ref`.
        deferred.writable_body_fields[property_name] = schema_with_bundle(subschema, schema)
        if property_name in required and _is_scalar(subschema):
            deferred.body_fields.append((property_name, subschema))
        resource_name = naming.from_parameter(property_name, path, body_field=True)
        # `_name` fields are usually attributes: only a name a path segment or component schema backs gets a resource.
        # Other `_name` fields may still bind to a known parent resource below.
        gated = (
            resource_name is not None
            and resource_name not in resources
            and property_name.lower().endswith("_name")
            and resource_name not in candidate_resource_names
        )
        if resource_name is not None and not gated:
            plural = _names_identifier_array(property_name, subschema, bundled)
            if plural is False:
                deferred.identifier_array_fields.add(property_name)
            resource = resources.get(resource_name)
            if resource is None:
                resource = ResourceDefinition.inferred_from_parameter(
                    name=resource_name,
                    parameter_name=property_name,
                )
                resources[resource_name] = resource
                field = property_name
            else:
                field = (
                    naming.find_matching_field(
                        parameter=property_name,
                        resource=resource_name,
                        fields=resource.fields,
                        types=resource.types,
                    )
                    or "id"
                )
            yield InputSlot(
                resource=resource,
                resource_field=field,
                parameter_name=property_name,
                parameter_location=ParameterLocation.BODY,
                takes_array=plural is True,
            )
            continue

        if resource_name is None and _is_scalar(subschema):
            # A field without an identifier suffix may still refer to the collection listing its
            # accepted values (`country` <- `GET /countries`). The producer is confirmed later.
            deferred.named_scalars.append((naming.to_pascal_case(property_name), property_name, subschema))

        if property_name in GENERIC_FIELD_NAMES or property_name not in required:
            continue

        candidates = [
            resources[dep] for dep in known_dependencies if dep in resources and property_name in resources[dep].fields
        ]

        if len(candidates) > 1:
            # An update writes the resource its path addresses, whatever its parents hold
            candidates = [candidate for candidate in candidates if candidate.name == updated_resource]
        # Ambiguous when several resources have this field
        if len(candidates) != 1:
            continue

        resource = candidates[0]
        if not resource.types[property_name] & set(get_type(subschema)):
            continue
        # A name labels the resource being written: only an update may keep its current one.
        if naming.key_kind(property_name) == naming.KeyKind.NAME and resource.name != updated_resource:
            continue

        slot = InputSlot(
            resource=resource,
            resource_field=property_name,
            parameter_name=property_name,
            parameter_location=ParameterLocation.BODY,
        )
        deferred.copied_resource_fields.append((slot, deferred.writable_body_fields[property_name]))
        yield slot

    scan = NestedFKScan(
        bundled=bundled, name_to_uri=body.name_to_uri, by_reference=nested_fk_cache, by_schema={}, flattened={}
    )
    yield from _extract_nested_body_fk_fields(resolved, resources, scan, deferred=deferred.nested_fks)


@dataclass(slots=True)
class NestedFKScan:
    """Scan of one request body for nested FK fields."""

    bundled: dict[str, Any]
    name_to_uri: dict[str, str]
    # Bodies bundle the same references separately, yet find the same FK fields behind them.
    by_reference: NestedFKCache
    # Bodies reuse the same schemas at many places; each is scanned once per remaining depth.
    by_schema: dict[tuple[int, int], list[tuple[BodyPath, str, str, bool]]]
    # Flattened writable properties, once whatever the remaining depth.
    flattened: dict[int, dict[str, Any]]


def _extract_nested_body_fk_fields(
    schema: dict[str, Any],
    resources: ResourceMap,
    scan: NestedFKScan,
    deferred: list[tuple[str, str, BodyPath, bool]],
) -> Iterator[InputSlot]:
    """FK fields in nested objects and array items: `{shipping: {warehouse_id}}`, `{items: [{product_id}]}`.

    Lookups of a target resource not registered yet go to `deferred`, replayed once every operation is scanned.
    """
    items = _array_items(schema, scan.bundled)
    children: list[tuple[str | int, Any]]
    if isinstance(items, dict):
        # Items of a top-level array body have FK fields like nested array items: `[{"groupId": ...}]`.
        children = [(0, items)]
    else:
        properties, _ = _flatten_composition(schema, scan.bundled)
        children = [*properties.items()]
    for property_name, subschema in children:
        if not isinstance(subschema, dict) or is_read_only(subschema, scan.bundled):
            continue
        for suffix, target_resource_name, target_field, takes_array in _container_fk_fields(subschema, scan, 5):
            nested_path = (property_name, *suffix)
            resource = resources.get(target_resource_name)
            if resource is not None:
                yield InputSlot(
                    resource=resource,
                    resource_field=target_field,
                    parameter_name=format_body_key(nested_path),
                    parameter_location=ParameterLocation.BODY,
                    takes_array=takes_array,
                    body_path=nested_path,
                )
            else:
                deferred.append((target_resource_name, target_field, nested_path, takes_array))


def _container_fk_fields(
    schema: dict[str, Any], scan: NestedFKScan, max_depth: int
) -> list[tuple[BodyPath, str, str, bool]]:
    """FK fields under `schema` as `(path suffix, target resource, target field, whether it takes an array)`."""
    key = (id(schema), max_depth)
    cached = scan.by_schema.get(key)
    if cached is not None:
        return cached
    fields: list[tuple[BodyPath, str, str, bool]] = []
    scan.by_schema[key] = fields
    reference = schema.get("$ref")
    target = schema
    if isinstance(reference, str):
        # Follows alias chains; returns the schema itself when its reference does not resolve.
        target = resolve_bundled_ref(schema, scan.bundled)
        uri = scan.name_to_uri.get(reference.rsplit("/", 1)[-1])
        # A bare reference finds the same FK fields in every body that bundles its target.
        if len(schema) == 1 and uri is not None and target is not schema:
            shared = scan.by_reference.setdefault((uri, max_depth), fields)
            if shared is not fields:
                scan.by_schema[key] = shared
                return shared
    array_fields = _array_fk_fields(schema, target, scan, max_depth)
    if array_fields is not None:
        fields.extend(array_fields)
        return fields

    # An array alternative, as in a nullable `anyOf: [array, null]`, keeps its items in its own branch.
    if not _COMPOSING_KEYWORDS.isdisjoint(schema):
        fields.extend(_array_branch_fk_fields(schema, scan, max_depth))

    # Composition branches may hold the object's fields, so flatten them first.
    properties = scan.flattened.get(id(schema))
    if properties is None:
        properties = scan.flattened[id(schema)] = {
            name: subschema
            for name, subschema in _flatten_composition(schema, scan.bundled)[0].items()
            if isinstance(subschema, dict) and not is_read_only(subschema, scan.bundled)
        }
    for name, field_schema in properties.items():
        fk_info = infer_fk_target(name)
        if fk_info is None:
            continue
        target_resource_name, target_field, is_array = fk_info
        takes_array = holds_only_array_values(field_schema, scan.bundled, _resolve_bundled)
        # A singular name on an array holds no single identifier to send.
        if not is_array and takes_array:
            continue
        fields.append(((name,), target_resource_name, target_field, takes_array))

    if max_depth > 1:
        for name, subschema in properties.items():
            if isinstance(subschema, dict):
                fields.extend(
                    ((name, *suffix), resource, field, takes_array)
                    for suffix, resource, field, takes_array in _container_fk_fields(subschema, scan, max_depth - 1)
                )
    return fields


def _array_fk_fields(
    schema: dict[str, Any], target: dict[str, Any], scan: NestedFKScan, max_depth: int
) -> list[tuple[BodyPath, str, str, bool]] | None:
    """FK fields under the items of the array `target` (what `schema` refers to) or `schema`; `None` for no array."""
    # Each followed reference spends depth, so an array whose items point back at it terminates.
    candidates = [(target, max_depth - 1), (schema, max_depth)] if target is not schema else [(schema, max_depth)]
    for node, depth in candidates:
        declared = node.get("type")
        if declared == "array" or (isinstance(declared, list) and holds_only_arrays((node,))):
            items = node.get("items")
            if depth < 1 or not isinstance(items, dict):
                return []
            return [
                ((0, *suffix), resource, field, takes_array)
                for suffix, resource, field, takes_array in _container_fk_fields(items, scan, depth)
            ]
    return None


_COMPOSING_KEYWORDS = frozenset(("$ref", "allOf", "anyOf", "oneOf"))


def _array_branch_fk_fields(
    schema: dict[str, Any], scan: NestedFKScan, max_depth: int
) -> list[tuple[BodyPath, str, str, bool]]:
    """FK fields under the `anyOf`/`oneOf` branches on the `$ref`/`allOf` chain of `schema` that hold only arrays."""
    return [
        entry
        for node in iter_all_of_chain(schema, scan.bundled, _resolve_bundled)
        for keyword in ("anyOf", "oneOf")
        if isinstance(node.get(keyword), list)
        for branch in node[keyword]
        if holds_only_arrays(iter_all_of_chain(branch, scan.bundled, _resolve_bundled))
        for entry in _container_fk_fields(branch, scan, max_depth)
    ]


def _takes_array(schema: JsonSchema) -> bool:
    """Whether `schema` takes arrays: every type on its `$ref`/`allOf` chain includes array.

    A chain declaring no type takes arrays only when one of its `anyOf`/`oneOf` branches does.
    """
    if not isinstance(schema, dict):
        return False
    bundled = schema.get(BUNDLE_STORAGE_KEY, {})
    pending: list[object] = [schema]
    # Branches may refer back to a schema already checked.
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        if not isinstance(candidate, dict) or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        chain = list(iter_all_of_chain(candidate, bundled, _resolve_bundled))
        declared = [types for types in map(declared_types, chain) if types is not None]
        if not declared:
            pending.extend(
                branch
                for node in chain
                for keyword in ("anyOf", "oneOf")
                if isinstance(node.get(keyword), list)
                for branch in node[keyword]
            )
        elif all("array" in types for types in declared):
            return True
    return False


def _names_identifier_array(name: str, schema: JsonSchema, bundled: dict[str, Any]) -> bool | None:
    """For a field named after identifiers and holding only arrays, whether the name is plural (`customer_ids`).

    A plural name takes identifiers as array items, a singular one (`customer_id`) takes none; other fields give `None`.
    """
    fk_info = infer_fk_target(name)
    if fk_info is None or not holds_only_array_values(schema, bundled, _resolve_bundled):
        return None
    return fk_info[2]


def _array_items(schema: dict[str, Any], bundled: dict[str, Any]) -> dict[str, Any] | None:
    """`items` of an array body, or of its array alternative when the other `anyOf`/`oneOf` ones allow only `null`."""
    items = schema.get("items")
    if isinstance(items, dict):
        return items
    for parent in iter_all_of_chain(schema, bundled, _resolve_bundled):
        for keyword in ("anyOf", "oneOf"):
            branches = parent.get(keyword)
            if not isinstance(branches, list):
                continue
            chains = [list(iter_all_of_chain(branch, bundled, _resolve_bundled)) for branch in branches]
            # Alternatives of different array shapes describe different requests, so only one array may remain.
            others = [chain for chain in chains if NULL_ONLY not in map(declared_types, chain)]
            if len(others) == 1 and holds_only_arrays(others[0]):
                return next((node["items"] for node in others[0] if isinstance(node.get("items"), dict)), None)
    return None


def _resolve_bundled(schema: dict[str, Any], bundled: dict[str, Any]) -> tuple[dict[str, Any], object] | None:
    reference = schema["$ref"]
    return (bundled, bundled.get(reference.rsplit("/", 1)[-1])) if isinstance(reference, str) else None


def unbind_single_values_from_array_fields(operations: OperationMap, deferred: dict[str, DeferredBindings]) -> None:
    """Unbind body fields named after one identifier but taking arrays from resource fields holding one value."""
    for label, bindings in deferred.items():
        fields = bindings.identifier_array_fields
        if not fields:
            continue
        node = operations[label]
        node.inputs = [
            slot
            for slot in node.inputs
            if slot.parameter_location != ParameterLocation.BODY
            or slot.parameter_name not in fields
            or (slot.resource_field is not None and "array" in slot.resource.types.get(slot.resource_field, ()))
        ]


def unbind_mistyped_values(
    schema: OpenApiSchema, operations: OperationMap, deferred: dict[str, DeferredBindings]
) -> None:
    """Unbind values a request slot rejects: one identifier for an array field, a non-string for a UUID parameter."""
    unbind_single_values_from_array_fields(operations, deferred)
    for label, node in operations.items():
        _mark_value_types(schema, label, node)
        _bind_to_string_identifiers(node, _non_string_parameter_slots(node))


def _mark_value_types(schema: OpenApiSchema, label: str, node: OperationNode) -> None:
    """Record the types of the values each input takes, so links send only values that fit."""
    if not node.inputs:
        return
    declared = schema.find_operation_by_label(label)
    assert declared is not None
    uuid_parameters = _uuid_parameters(declared)
    # Producers confirm only path parameter values, so no other parameter is read as a source.
    path_parameter_types: dict[str | int, frozenset[str]] = {
        parameter.name: _parameter_value_types(parameter)
        for parameter in declared.iter_parameters()
        if parameter.location == ParameterLocation.PATH
    }
    # A form field is text, whatever type it declares, so only JSON bodies tell value types apart.
    json_bodies, _ = _bodies_by_kind(declared)
    for slot in node.inputs:
        if slot.parameter_location == ParameterLocation.BODY:
            slot.value_types = _body_value_types(json_bodies, slot)
            slot.item_schemas = _item_schemas(json_bodies, slot)
            continue
        slot.takes_uuid = (slot.parameter_location, slot.parameter_name) in uuid_parameters
        if slot.parameter_location == ParameterLocation.PATH:
            slot.value_types = path_parameter_types.get(slot.parameter_name, ANY_VALUE_TYPES)


def _parameter_value_types(parameter: OpenApiParameter) -> frozenset[str]:
    schema = _parameter_schema(parameter)
    bundled = schema.get(BUNDLE_STORAGE_KEY, {}) if isinstance(schema, dict) else {}
    return field_value_types(schema, bundled, _resolve_bundled, holds_many=False)


def _body_value_types(bodies: list[OpenApiBody], slot: InputSlot) -> frozenset[str]:
    """Types of one value the JSON bodies take where `slot` lands; any type when none declares that location."""
    found = [
        field_value_types(
            node, body.raw_schema.get(BUNDLE_STORAGE_KEY, {}), _resolve_bundled, holds_many=slot.takes_array
        )
        for body in bodies
        if isinstance(body.raw_schema, dict)
        for node in _body_nodes(body.raw_schema, slot.body_path or (slot.parameter_name,))
    ]
    return frozenset().union(*found) if found else ANY_VALUE_TYPES


def _item_schemas(bodies: list[OpenApiBody], slot: InputSlot) -> frozenset[str] | None:
    """Schemas of the object named after the resource of `slot` that holds it; `None` when no such object holds it."""
    end = next(
        (
            index + 1
            for index, step in enumerate(slot.body_path[:-1])
            if isinstance(step, str) and naming.names_items_of(step, slot.resource.name)
        ),
        None,
    )
    if end is None:
        return None
    return frozenset(
        body.name_to_uri.get(reference.rsplit("/", 1)[-1], reference)
        for body in bodies
        if isinstance(body.raw_schema, dict)
        for node in _body_nodes(body.raw_schema, slot.body_path[:end])
        if isinstance(node, dict)
        for reference in _item_references(node)
    )


def _item_references(node: JsonSchemaObject) -> Iterator[str]:
    """References naming an object's schema: its `$ref`, a lone `allOf` reference, or any `anyOf` / `oneOf` branch's.

    A branch adding keywords, as in `allOf: [$ref Base, {properties: ...}]`, makes another schema than `Base`.
    """
    candidates = [node, try_unwrap_all_of(node)]
    for keyword in ("anyOf", "oneOf"):
        branches = node.get(keyword)
        if isinstance(branches, list):
            candidates.extend(branches)
    for candidate in candidates:
        if isinstance(candidate, dict) and isinstance(reference := candidate.get("$ref"), str):
            yield reference


def _body_nodes(body: JsonSchemaObject, steps: BodyPath) -> list[object]:
    """Schemas a body declares at `steps`, from each alternative declaring them."""
    bundled = body.get(BUNDLE_STORAGE_KEY, {})
    nodes: list[object] = [body]
    for step in steps:
        if isinstance(step, int):
            nodes = [items for node in nodes for _, items in iter_array_items(node, bundled, _resolve_bundled)]
        else:
            # Each alternative may declare the field differently, and a value fitting any of them is sent.
            nodes = [
                node_properties[step]
                for node in nodes
                if isinstance(node, dict)
                for composed in _composed_nodes(node, bundled)
                if isinstance(node_properties := composed.get("properties"), dict) and step in node_properties
            ]
    return nodes


def _non_string_parameter_slots(node: OperationNode) -> list[InputSlot]:
    return [
        slot
        for slot in node.inputs
        if slot.parameter_location != ParameterLocation.BODY
        and slot.resource_field is not None
        and "string" not in slot.resource.types.get(slot.resource_field, {"string"})
    ]


def _uuid_parameters(operation: APIOperation) -> set[tuple[ParameterLocation, str]]:
    return {(parameter.location, parameter.name) for parameter in operation.iter_parameters() if _takes_uuid(parameter)}


def _takes_uuid(parameter: OpenApiParameter) -> bool:
    schema = _parameter_schema(parameter)
    if not isinstance(schema, dict):
        return False
    # A list of UUIDs (`?ids=<uuid>&ids=<uuid>`) takes them one by one.
    items = schema.get("items")
    return schema.get("format") == "uuid" or (isinstance(items, dict) and items.get("format") == "uuid")


def _bind_to_string_identifiers(node: OperationNode, slots: list[InputSlot]) -> None:
    # A UUID parameter takes the resource's string identifier (`uuid` beside an integer `pk`), or nothing.
    for slot in slots:
        if not slot.takes_uuid:
            continue
        identifier = _string_identifier_for(slot)
        if identifier is None:
            node.inputs = [other for other in node.inputs if other is not slot]
        else:
            slot.resource_field = identifier


def _string_identifier_for(slot: InputSlot) -> str | None:
    # Only an identifier field gives way to the resource's string identifier; a `code` holds another value.
    assert slot.resource_field is not None
    if naming.normalize_for_matching(slot.resource_field) not in (*naming.ID_FIELD_NAMES, "pk"):
        return None
    return _string_identifier(slot.resource)


def rebind_inherited_suffix_matches(operations: OperationMap, resources: ResourceMap) -> None:
    """Re-resolve suffix matches that hold only through a field inherited via `allOf`.

    An inherited `ReservationTransaction.id` does not identify a reservation: the parameter's resource is used if
    the API refers to it, otherwise a field named after the parameter (`ReservationDetailProperties.reservationId`).
    """
    produced = _produced_resource_names(operations)
    for operation in operations.values():
        for input_slot in operation.inputs:
            parameter_name = input_slot.parameter_name
            if (
                not input_slot.is_suffix_matched
                or not isinstance(parameter_name, str)
                or input_slot.resource_field not in input_slot.resource.inherited_fields
            ):
                continue
            resource_name = naming.from_parameter(parameter=parameter_name, path=operation.path)
            if resource_name is None or resource_name.lower() == input_slot.resource.name.lower():
                continue
            named = resources.get(resource_name)
            if named is not None and named.source != DefinitionSource.PARAMETER_INFERENCE and resource_name in produced:
                input_slot.resource = named
                input_slot.resource_field = _match_field(parameter_name, resource_name, named)
                input_slot.is_suffix_matched = False
                continue
            parameter_normalized = naming.normalize_for_matching(parameter_name)
            for candidate, field in _iter_suffix_matches(
                resource_name=resource_name, parameter_name=parameter_name, resources=resources
            ):
                if naming.normalize_for_matching(field) == parameter_normalized:
                    input_slot.resource = candidate
                    input_slot.resource_field = field
                    break


def rebind_suffix_matches_to_other_resources(
    operations: OperationMap, resources: ResourceMap, item_collections: frozenset[str]
) -> None:
    """Re-resolve suffix matches keyed by the identifier of a resource the API serves from another collection.

    `runner_id` finds no `Runner`; `runner-groups-enterprise` starts with it, but `/runner-groups/{runner_group_id}`
    serves it, so its `id` keys a runner group and the slot takes a resource the API serves as a runner.
    """
    served = _Served.from_operations(operations, item_collections)
    for operation in operations.values():
        for input_slot in operation.inputs:
            if not input_slot.is_suffix_matched or not isinstance(input_slot.parameter_name, str):
                continue
            replacement = _replacement_for_other_resource(
                operation, input_slot, input_slot.parameter_name, resources, served
            )
            if replacement is None:
                continue
            resource, field, is_suffix_matched = replacement
            confirmed = [
                output
                for output in operation.outputs
                if output.path_parameter == input_slot.parameter_name and output.resource is input_slot.resource
            ]
            # Values reaching a key whose parent other scopes key too would pass that parent across scopes; the key
            # stays, and a bodyless `PUT` to it confirms the new resource as well
            if input_slot.parameter_location == ParameterLocation.PATH and served.crosses_scopes(
                operation.path, input_slot.parameter_name
            ):
                operation.outputs.extend(replace(output, resource=resource) for output in confirmed)
                continue
            # A bodyless `PUT /runners/{runner_id}` confirms the resource its trailing parameter keys
            for output in confirmed:
                output.resource = resource
            input_slot.resource, input_slot.resource_field, input_slot.is_suffix_matched = (
                resource,
                field,
                is_suffix_matched,
            )


@dataclass
class _Served:
    """Where the API serves each object from, and the single object each path returns."""

    # `runnergroup` for what `/runner-groups/{runner_group_id}` returns, `share` and `download` for
    # `/shares/downloads/{share_id}`
    collections: dict[str, set[str]]
    # A list under `/users/{id}/offline-sessions/{clientId}` holds sessions, not the client its path keys
    items: dict[str, set[str]]
    # Collections the API keys items of: `run` for `/runs/{run_id}`
    keyed: frozenset[str]
    item_collections: frozenset[str]
    # Keys owning each keyed collection: `{org}` and `{enterprise}` for `runner-groups/{runner_group_id}`
    scopes: dict[tuple[str, str], set[str | None]]

    @classmethod
    def from_operations(cls, operations: OperationMap, item_collections: frozenset[str]) -> _Served:
        collections: dict[str, set[str]] = {}
        for path, names in _returned_by_path(operations).items():
            words = naming.collection_words(path, item_collections)
            for name in names:
                collections.setdefault(name, set()).update(words)
        return cls(
            collections=collections,
            items=_returned_by_path(operations, single=True),
            keyed=frozenset(
                naming.normalize_for_matching(naming.to_singular(collection.rsplit("/", 1)[-1]))
                for collection in item_collections
                if "{" not in collection.rsplit("/", 1)[-1]
            ),
            item_collections=item_collections,
            scopes=_parent_keys_by_parameter(operation.path for operation in operations.values()),
        )

    def crosses_scopes(self, path: str, parameter: str) -> bool:
        """Whether a parent key of `{parameter}` in `path` sits under other parent keys elsewhere.

        A runner listed under `/orgs/{org}/runner-groups/{runner_group_id}` would pass an org's group into
        `/enterprises/{enterprise}/runner-groups/{runner_group_id}/runners/{runner_id}`.
        """
        parents = path.split(f"{{{parameter}}}", 1)[0].split("/")
        return any(
            scope is not None and any(other is not None and other != scope for other in self.scopes.get(key, ()))
            for key, scope in _collection_keys(parents)
        )

    def as_other_resource(self, candidate: str, field: str | None, resource_name: str, accepted: set[str]) -> bool:
        """Whether `field` is the identifier of an object the API serves as another resource.

        `party-role` from `/roles/{roleId}` is a role; `runner` from `/runners/{runner_id}` is not a run when the API
        also keys `/runs/{run_id}`; `Application` from `/applications/{id}` may still be an app when nothing is served
        as one.
        """
        resource_normalized = naming.normalize_for_matching(resource_name)
        collections = self.collections.get(candidate, set())
        return (
            field is not None
            and field.lower() in _BARE_KEYS
            and naming.normalize_for_matching(candidate) != resource_normalized
            and bool(collections)
            # `GetServices` in `/$/GetServices/{serviceId}` serves services
            and not any(
                collection in accepted or collection.endswith(resource_normalized) for collection in collections
            )
            and (
                resource_normalized in self.keyed
                or not any(collection.startswith(resource_normalized) for collection in collections)
            )
        )

    def as_resource(self, candidate: str, resource_name: str, accepted: set[str], item_returns: set[str]) -> bool:
        """Whether the API serves `candidate` as the parameter's resource: by its item path, name or collection."""
        if item_returns:
            return candidate in item_returns
        return naming.normalize_for_matching(candidate) == naming.normalize_for_matching(
            resource_name
        ) or not self.collections.get(candidate, set()).isdisjoint(accepted)


def _parent_keys_by_parameter(paths: Iterable[str]) -> dict[tuple[str, str], set[str | None]]:
    scopes: dict[tuple[str, str], set[str | None]] = {}
    for path in paths:
        for key, scope in _collection_keys(path.split("/")):
            scopes.setdefault(key, set()).add(scope)
    return scopes


def _collection_keys(segments: list[str]) -> Iterator[tuple[tuple[str, str], str | None]]:
    """Each `collection/{key}` pair in `segments` with the nearest key before it: `{org}` for `runner-groups`."""
    for index in range(1, len(segments)):
        collection, key = segments[index - 1], segments[index]
        if "{" in key and collection and "{" not in collection:
            yield (
                (collection, key),
                next((segment for segment in reversed(segments[: index - 1]) if "{" in segment), None),
            )


def _replacement_for_other_resource(
    operation: OperationNode, input_slot: InputSlot, parameter_name: str, resources: ResourceMap, served: _Served
) -> tuple[ResourceDefinition, str, bool] | None:
    """What a slot suffix-matched to another resource takes instead, with whether that is still a suffix match."""
    resource_name = naming.from_parameter(
        parameter=parameter_name,
        path=operation.path,
        query=input_slot.parameter_location == ParameterLocation.QUERY,
    )
    # The suffix match started from this same name
    assert resource_name is not None
    # Collections naming the parameter's resource: its own name and, for an item key, the collection keying it
    accepted = {naming.normalize_for_matching(resource_name)}
    item_returns: set[str] = set()
    if input_slot.parameter_location == ParameterLocation.PATH:
        placeholder = f"{{{parameter_name}}}"
        item_path = operation.path[: operation.path.find(placeholder) + len(placeholder)]
        item_returns = served.items.get(item_path, set())
        # `runner` keys `/actions/runners/{runner_id}`; `actions` refers to no item
        accepted.update(naming.collection_words(item_path, served.item_collections)[:1])
    if not served.as_other_resource(input_slot.resource.name, input_slot.resource_field, resource_name, accepted):
        return None
    nested_items = _nested_items(parameter_name, resource_name, operation.path, served.item_collections)
    for candidate, field in _iter_suffix_matches(
        resource_name=resource_name, parameter_name=parameter_name, resources=resources
    ):
        if (
            not naming.normalize_for_matching(candidate.name).endswith(nested_items)
            and not served.as_other_resource(candidate.name, field, resource_name, accepted)
            and served.as_resource(candidate.name, resource_name, accepted, item_returns)
        ):
            return candidate, field, True
    if item_returns:
        # The item path returns an object no name match finds (`RetirementExpenseWithIdModel`); later passes bind it
        return None
    resource = resources.setdefault(
        resource_name, ResourceDefinition.inferred_from_parameter(name=resource_name, parameter_name=parameter_name)
    )
    return resource, _match_field(parameter_name, resource_name, resource), False


def _returned_by_path(operations: OperationMap, *, single: bool = False) -> dict[str, set[str]]:
    """Objects each path returns at the top of its responses, apart from what a bodyless response confirms."""
    returned: dict[str, set[str]] = {}
    for operation in operations.values():
        returned.setdefault(operation.path, set()).update(
            output.resource.name
            for output in operation.outputs
            if output.path_parameter is None
            and (not single or output.cardinality == Cardinality.ONE)
            and not any(
                output.pointer.rstrip("/").startswith(other.pointer.rstrip("/") + "/") for other in operation.outputs
            )
        )
    return returned


def _match_field(parameter_name: str, resource_name: str, resource: ResourceDefinition) -> str:
    fields = resource.fields
    matched = naming.find_matching_field(
        parameter=parameter_name, resource=resource_name, fields=fields, types=resource.types
    )
    if matched is not None:
        return matched
    # `<resource>Id` falls back to the resource's `id` field; a name is never an `id`.
    if "id" in fields and naming.key_kind(parameter_name) != naming.KeyKind.NAME:
        return "id"
    # Without an `id` field, use the parameter name so peer captures reach this slot.
    return parameter_name


def _prefer_string_identifier(
    field: str,
    resource: ResourceDefinition,
    parameter_name: str,
    parameter_schema: JsonSchema,
    parameter_types: list[str],
) -> str:
    # A string parameter holds the resource's string identifier (`uuid`), not a numeric one (`id`), unless its
    # name matches the field exactly or its `pattern` / `format` rules a UUID out.
    if (
        parameter_types != ["string"]
        or naming.normalize_for_matching(parameter_name) == naming.normalize_for_matching(field)
        or not isinstance(parameter_schema, dict)
        or "pattern" in parameter_schema
        or parameter_schema.get("format") not in (None, "uuid")
        or naming.normalize_for_matching(field) not in naming.ID_FIELD_NAMES
        or "string" in resource.types.get(field, {"string"})
    ):
        return field
    identifier = _string_identifier(resource)
    return field if identifier is None else identifier


def _string_identifier(resource: ResourceDefinition) -> str | None:
    for identifier in naming.ID_FIELD_NAMES:
        for candidate in resource.fields:
            if naming.normalize_for_matching(candidate) == identifier and "string" in resource.types.get(candidate, ()):
                return candidate
    return None


def update_input_field_bindings(resource_names: set[str], operations: OperationMap) -> None:
    """Re-match input fields once their resources gain fields.

    `DELETE /users/{userId}` binds `User.userId` until `POST /users` reveals `["id", "email"]`, then `User.id`.
    """
    for operation in operations.values():
        for input_slot in operation.inputs:
            if input_slot.resource.name not in resource_names or isinstance(input_slot.parameter_name, int):
                continue

            new_field = naming.find_matching_field(
                parameter=input_slot.parameter_name,
                resource=input_slot.resource.name,
                fields=input_slot.resource.fields,
                types=input_slot.resource.types,
            )
            if new_field is not None:
                input_slot.resource_field = new_field


def merge_related_resources(operations: OperationMap, resources: ResourceMap, item_collections: frozenset[str]) -> None:
    """Merge parameter-inferred resources with schema-defined resources from related operations."""
    candidates = find_producer_consumer_candidates(operations)
    returned_by: dict[tuple[str, str], set[str]] = {}
    for label, node in operations.items():
        base_path = _extract_base_path(node.path)
        for output in node.outputs:
            returned_by.setdefault((base_path, output.resource.name), set()).add(label)

    for producer_name, consumer_name in candidates:
        producer = operations[producer_name]
        consumer = operations[consumer_name]

        for input_slot in consumer.inputs:
            # A fieldless resource its own collection returns is real (a polymorphic listing), not a path-named stub.
            if input_slot.resource.source == DefinitionSource.SCHEMA_WITHOUT_PROPERTIES and returned_by.get(
                (_extract_base_path(consumer.path), input_slot.resource.name), set()
            ) - {consumer_name}:
                continue
            result = try_merge_input_resource(input_slot, producer.outputs, resources)

            if result is not None:
                new_resource_name, new_field_name = result
                # The producer creates the item listed under a bare `{id}`, not what that `{id}` names.
                if _names_nested_item(input_slot, new_resource_name, consumer.path, item_collections):
                    continue
                input_slot.resource = resources[new_resource_name]
                input_slot.resource_field = new_field_name


def rebind_body_fields_to_unique_producers(
    operations: OperationMap,
    deferred: dict[str, DeferredBindings],
) -> None:
    """Bind required scalar body fields to the sole response output that declares them."""
    candidates: dict[str, list[tuple[OperationNode, OutputSlot]]] = {}
    produced_resources = set()
    for operation in operations.values():
        for output in operation.outputs:
            produced_resources.add(id(output.resource))
            if output.resource.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
                continue
            declared = output.response_fields
            if declared is None:
                declared = frozenset(output.resource.fields)
            for field in declared:
                candidates.setdefault(field, []).append((operation, output))

    for label, bindings in deferred.items():
        fields = bindings.body_fields
        consumer = operations[label]
        slots = {
            slot.parameter_name: slot
            for slot in consumer.inputs
            if slot.parameter_location == ParameterLocation.BODY and isinstance(slot.parameter_name, str)
        }
        matched_outputs: dict[int, tuple[OutputSlot, set[str]]] = {}
        for field, field_schema in fields:
            slot = slots.get(field)
            if (
                slot is None
                or slot.resource.source != DefinitionSource.PARAMETER_INFERENCE
                or id(slot.resource) in produced_resources
            ):
                continue
            matches = [
                (producer, output)
                for producer, output in candidates.get(field, ())
                if output.resource.types.get(field, set()) & set(get_type(field_schema))
            ]
            if (
                len(matches) != 1
                or matches[0][0] is consumer
                or any(slot.parameter_name == field for slot in matches[0][0].inputs)
            ):
                continue
            output = matches[0][1]
            inferred_resource_name = slot.resource.name
            slot.resource = output.resource
            slot.resource_field = field
            matched_output = matched_outputs.setdefault(id(output), (output, set()))
            matched_output[1].add(inferred_resource_name)

        if len(matched_outputs) != 1:
            continue
        output, inferred_resource_names = next(iter(matched_outputs.values()))
        declared = output.response_fields
        if declared is None:
            declared = frozenset(output.resource.fields)
        for field, field_schema in fields:
            if (
                field not in slots
                and field in declared
                and any(_has_resource_prefix(field, resource_name) for resource_name in inferred_resource_names)
                and output.resource.types.get(field, set()) & set(get_type(field_schema))
            ):
                consumer.inputs.append(
                    InputSlot(
                        resource=output.resource,
                        resource_field=field,
                        parameter_name=field,
                        parameter_location=ParameterLocation.BODY,
                    )
                )


def fit_body_fields_to_read_values(
    schema: OpenApiSchema, operations: OperationMap, deferred: dict[str, DeferredBindings]
) -> None:
    """Bind and unbind body fields by the values the responses they copy from return."""
    bind_echoed_body_fields(schema, operations, deferred)
    unbind_copied_fields_rejecting_read_values(schema, operations, deferred)


def bind_echoed_body_fields(
    schema: OpenApiSchema, operations: OperationMap, deferred: dict[str, DeferredBindings]
) -> None:
    """Bind update body fields to what the item `GET` returns but creation cannot set, e.g. a `version` token."""
    labels = {(node.method.lower(), node.path): label for label, node in operations.items()}
    for label, bindings in deferred.items():
        fields = bindings.writable_body_fields
        update = operations[label]
        if update.method.lower() not in ("put", "patch") or naming.trailing_path_parameter(update.path) is None:
            continue
        reader_label = labels.get(("get", update.path), "")
        reader = operations.get(reader_label)
        if reader is None:
            continue
        # Only creation tells client-set fields apart from server-set ones; client-set fields keep generated values.
        creation = deferred.get(labels.get(("post", naming.collection_path(update.path)), ""))
        if creation is None or not creation.writable_body_fields:
            continue
        settable = creation.writable_body_fields
        bound = {slot.parameter_name for slot in update.inputs if slot.parameter_location == ParameterLocation.BODY}
        for output in reader.outputs:
            # Only a single object that declares its fields can promise a value to send back.
            if output.cardinality != Cardinality.ONE or output.response_fields is None:
                continue
            for field, field_schema in fields.items():
                if (
                    field in bound
                    or field in settable
                    or not isinstance(field_schema, dict)
                    or "type" not in field_schema
                    or not _is_scalar(field_schema)
                    or field not in output.response_fields
                    or not output.resource.types.get(field, set()) & set(get_type(field_schema))
                    or not _accepts_read_values(schema, reader_label, output, field, field_schema)
                ):
                    continue
                update.inputs.append(
                    InputSlot(
                        resource=output.resource,
                        resource_field=field,
                        parameter_name=field,
                        parameter_location=ParameterLocation.BODY,
                        echoes_response=True,
                    )
                )
                bound.add(field)


def _accepts_read_values(
    schema: OpenApiSchema, reader_label: str, output: OutputSlot, field: str, field_schema: dict[str, Any]
) -> bool:
    # A read `state` may hold values an update rejects, e.g. `running` when only `success` or `failed` can be set.
    accepted = allowed_values(field_schema, None)
    if accepted is None:
        return True
    reader = schema.find_operation_by_label(reader_label)
    assert reader is not None
    response = reader.responses.get(output.status_code)
    # The output was extracted from this response.
    assert response is not None
    read = declared_field_values(response, output.pointer, field)
    return read is None or all(contains_value(accepted, value) for value in read)


def unbind_copied_fields_rejecting_read_values(
    schema: OpenApiSchema, operations: OperationMap, deferred: dict[str, DeferredBindings]
) -> None:
    """Unbind body fields copied from a resource whose responses list a value the field rejects (`slave` for `A`)."""
    for label, bindings in deferred.items():
        rejected = [
            slot
            for slot, field_schema in bindings.copied_resource_fields
            if not _accepts_resource_values(schema, operations, slot, field_schema)
        ]
        if rejected:
            node = operations[label]
            node.inputs = [slot for slot in node.inputs if all(slot is not other for other in rejected)]


def _accepts_resource_values(
    schema: OpenApiSchema, operations: OperationMap, slot: InputSlot, field_schema: JsonSchema
) -> bool:
    field = slot.resource_field
    # Copied fields keep naming a field of their resource.
    assert field is not None
    # Every response of the resource describes the same field, so one listing a rejected value is enough.
    return not isinstance(field_schema, dict) or all(
        output.response_fields is None
        or field not in output.response_fields
        or _accepts_read_values(schema, label, output, field, field_schema)
        for label, node in operations.items()
        for output in node.outputs
        if output.resource is slot.resource
    )


def _has_resource_prefix(field: str, resource_name: str) -> bool:
    if len(field) <= len(resource_name) or field[: len(resource_name)].lower() != resource_name.lower():
        return False
    boundary = field[len(resource_name)]
    return boundary in "_-" or boundary.isupper()


def rebind_orphan_synthetics(operations: OperationMap, resources: ResourceMap) -> None:
    """Rebind body and query slots from producer-less synthetics to a same-operation parent.

    A `<word>_id` resource nothing backs (no path, schema or producer) is a self-FK when the path's resource has that
    field: `spouse_id` on `POST /contacts`, `?sequence_id=` on `GET /events`.
    """
    producer_resources = _produced_resource_names(operations)
    for operation in operations.values():
        parent_name = naming.from_path(operation.path)
        if parent_name is None:
            continue
        parent = resources.get(parent_name)
        if parent is None or parent.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
            continue
        for input_slot in operation.inputs:
            if input_slot.parameter_location not in (ParameterLocation.BODY, ParameterLocation.QUERY):
                continue
            if input_slot.resource.source != DefinitionSource.PARAMETER_INFERENCE:
                continue
            if input_slot.resource.name in producer_resources:
                continue
            if not isinstance(input_slot.parameter_name, str):
                continue
            # Only an exact field name is a self-FK (`Contact.spouse_id`); `clientId` on `POST /applications` stays
            if input_slot.parameter_name in parent.fields:
                input_slot.resource = parent
                input_slot.resource_field = input_slot.parameter_name


def _produced_resource_names(operations: OperationMap) -> set[str]:
    return {output.resource.name for operation in operations.values() for output in operation.outputs}


def _producer_modules(operations: OperationMap) -> dict[str, set[str]]:
    producer_modules: dict[str, set[str]] = {}
    for operation in operations.values():
        module = _module_of(operation.path)
        if not module:
            continue
        for output in operation.outputs:
            producer_modules.setdefault(output.resource.name, set()).add(module)
    return producer_modules


def disambiguate_module_variants(operations: OperationMap, resources: ResourceMap) -> None:
    """Swap to a same-module sibling for spec-suffixed duplicates (`Group` / `Group1`).

    Otherwise path-derived lookups bind every consumer in the second module to the first module's variant.
    """
    producer_modules = _producer_modules(operations)

    by_stem: dict[str, set[str]] = {}
    for resource_name in producer_modules:
        by_stem.setdefault(_strip_trailing_digits(resource_name), set()).add(resource_name)

    for operation in operations.values():
        consumer_module = _module_of(operation.path)
        if not consumer_module:
            continue
        for input_slot in operation.inputs:
            modules = producer_modules.get(input_slot.resource.name)
            if not modules or consumer_module in modules:
                continue
            family = by_stem.get(_strip_trailing_digits(input_slot.resource.name), set())
            siblings = [
                name
                for name in family
                if name != input_slot.resource.name and consumer_module in producer_modules[name]
            ]
            if len(siblings) != 1:
                continue
            new_resource = resources[siblings[0]]
            new_field = (
                naming.find_matching_field(
                    parameter=input_slot.parameter_name if isinstance(input_slot.parameter_name, str) else "",
                    resource=new_resource.name,
                    fields=new_resource.fields,
                    types=new_resource.types,
                )
                or input_slot.resource_field
            )
            input_slot.resource = new_resource
            input_slot.resource_field = new_field


def disambiguate_path_suffix_matches(operations: OperationMap, resources: ResourceMap) -> None:
    """Swap a path slot to a same-module resource that also matches the path-derived name.

    Suffix matching takes the first registered candidate, so `/bookings/resources/{id}` gets `KeyDateResource` over
    `ResourceItem`; the swap happens only when the path-derived name matches both the current and the sibling.
    """
    producer_modules = _producer_modules(operations)

    for operation in operations.values():
        consumer_module = _module_of(operation.path)
        if not consumer_module:
            continue
        own_output_names = {output.resource.name for output in operation.outputs}
        # Only the trailing parameter: `/images/{imageId}/regionproposals` keeps `{imageId}` on `Image`.
        leaf_param = naming.trailing_path_parameter(operation.path)
        for input_slot in operation.inputs:
            if input_slot.parameter_location != ParameterLocation.PATH:
                continue
            if not isinstance(input_slot.parameter_name, str):
                continue
            if input_slot.parameter_name != leaf_param:
                continue
            modules = producer_modules.get(input_slot.resource.name)
            if not modules or consumer_module in modules:
                continue
            # Anchor the lookup on the segment owning this path parameter.
            path_name = naming.from_path(operation.path, parameter_name=input_slot.parameter_name)
            if not path_name:
                continue
            path_name_lower = path_name.lower()
            current_lower = input_slot.resource.name.lower()
            if not (current_lower.endswith(path_name_lower) or current_lower.startswith(path_name_lower)):
                continue
            # The operation's own response describes the resource its path identifies.
            siblings = [
                name
                for name in producer_modules
                if name != input_slot.resource.name
                and consumer_module in producer_modules[name]
                and name in own_output_names
                and (name.lower().endswith(path_name_lower) or name.lower().startswith(path_name_lower))
            ]
            if len(siblings) != 1:
                continue
            new_resource = resources[siblings[0]]
            # Exact names only: synonyms (`applicationId` -> `id`) would rebind `ApplicationInfo` to `ApplicationEvent`.
            if input_slot.parameter_name not in new_resource.fields:
                continue
            input_slot.resource = new_resource
            input_slot.resource_field = input_slot.parameter_name


def bind_item_parameters_to_collections(
    operations: OperationMap, path_parameter_types: dict[str, dict[str, list[str]]]
) -> None:
    """Bind `/things/{id}` path parameters to the resource `GET /things` lists when nothing else can provide the id."""
    listed: dict[str, dict[str, ResourceDefinition]] = {}
    # Collection names each resource is listed under; a shape listed by `/groups` and `/domains` alike is generic.
    listed_under: dict[str, set[str]] = {}
    # Collection paths each resource is listed under; `/apis/{api}/comments` and `/domains/{domain}/comments` differ
    listed_at: dict[str, set[str]] = {}
    producers: dict[str, list[tuple[OperationNode, OutputSlot]]] = {}
    fed = _fed_identifiers(operations)
    for operation in operations.values():
        for output in operation.outputs:
            producers.setdefault(output.resource.name, []).append((operation, output))
            if operation.method == "get" and output.cardinality == Cardinality.MANY:
                collection = operation.path.rstrip("/")
                listed.setdefault(collection, {})[output.resource.name] = output.resource
                listed_under.setdefault(output.resource.name, set()).add(collection.rsplit("/", 1)[-1])
                listed_at.setdefault(output.resource.name, set()).add(re.sub(r"\{[^}]*\}", "{}", collection))

    listed_identifiers: list[tuple[OperationNode, InputSlot]] = []
    for operation in operations.values():
        segments = operation.path.split("/")
        for input_slot in operation.inputs:
            parameter_name = input_slot.parameter_name
            if input_slot.parameter_location != ParameterLocation.PATH or not isinstance(parameter_name, str):
                continue
            placeholder = "{" + parameter_name + "}"
            if placeholder not in segments:
                continue
            index = segments.index(placeholder)
            if index < 2 or segments[index - 1].startswith("{"):
                continue
            # `{warehouse}` under `/warehouses` is a listed warehouse, so a slot nothing fills takes its identifier
            # `/apis/{api}/{version}` keys one resource by two segments, which no single listed field matches
            names_collection = (
                (
                    input_slot.resource.name not in producers
                    or input_slot.resource_field not in input_slot.resource.fields
                )
                and not (index + 1 < len(segments) and segments[index + 1].startswith("{"))
                and naming.normalize_for_matching(parameter_name)
                == naming.normalize_for_matching(naming.to_singular(segments[index - 1]))
            )
            candidates = [
                (resource, field)
                for resource in listed.get("/".join(segments[:index]), {}).values()
                if len(listed_under[resource.name]) == 1
                and (
                    field := _listed_field(
                        resource,
                        parameter_name,
                        names_collection=names_collection and len(listed_at[resource.name]) == 1,
                        parameter_types=path_parameter_types.get(
                            f"{operation.method.upper()} {operation.path}", {}
                        ).get(parameter_name, []),
                    )
                )
                is not None
            ]
            if len(candidates) != 1 or candidates[0][0].name == input_slot.resource.name:
                continue
            candidate, field = candidates[0]
            if field != parameter_name:
                # The current slot stays: foreign keys of other responses may still fill it
                listed_identifiers.append(
                    (
                        operation,
                        InputSlot(
                            resource=candidate,
                            resource_field=field,
                            parameter_name=parameter_name,
                            parameter_location=ParameterLocation.PATH,
                            is_listed_identifier=True,
                        ),
                    )
                )
                continue
            current = input_slot.resource.name
            if input_slot.resource_field is not None and (current, input_slot.resource_field) in fed:
                continue
            # Only a binding whose every producer needs this very value is replaced; others may get values elsewhere.
            current_producers = producers.get(current, [])
            if not all(
                any(
                    slot.parameter_name == parameter_name and slot.parameter_location == ParameterLocation.PATH
                    for slot in producer.inputs
                )
                for producer, _ in current_producers
            ):
                continue
            input_slot.resource = candidate
            input_slot.resource_field = field
            input_slot.is_suffix_matched = False
            # `POST /things/{id}` still creates what the listing lists
            for producer, output in current_producers:
                if output.path_parameter == parameter_name and not any(
                    existing.resource is candidate and existing.path_parameter == parameter_name
                    for existing in producer.outputs
                ):
                    producer.outputs.append(replace(output, resource=candidate))

    for operation, slot in listed_identifiers:
        operation.inputs.append(slot)


def _fed_identifiers(operations: OperationMap) -> set[tuple[str, str]]:
    # `(resource, field)` pairs that `*_id` fields of produced resources point to
    fed: set[tuple[str, str]] = set()
    for operation in operations.values():
        for output in operation.outputs:
            fed.update((fk.target_resource, fk.target_field) for fk in output.resource.fk_fields)
            fed.update((fk.target_resource, fk.target_field) for fk in output.resource.nested_fk_fields)
    return fed


def _listed_field(
    resource: ResourceDefinition, parameter_name: str, *, names_collection: bool, parameter_types: list[str]
) -> str | None:
    if parameter_name in resource.fields:
        return parameter_name
    if names_collection:
        for identifier in ("id", "slug", "key", "name"):
            if identifier in resource.fields and _is_segment_identifier(resource, identifier, parameter_types):
                return identifier
    return None


def _is_segment_identifier(resource: ResourceDefinition, identifier: str, parameter_types: list[str]) -> bool:
    # The value must fit the parameter, and full resource paths are not segments: an ARM resource's `id` (next to
    # `name` and `type`) and an AIP resource's `name` (next to `displayName`) hold the whole path
    accepted = set(parameter_types or ["string"])
    if "integer" in accepted:
        accepted.add("number")
    if not accepted & resource.types.get(identifier, accepted):
        return False
    if identifier == "id":
        return not {"name", "type"} <= set(resource.fields)
    if identifier == "name":
        return "displayName" not in resource.fields
    return True


def align_created_identifiers(operations: OperationMap) -> None:
    """Give a bare id created by `POST /things` the resource `/things/{id}` takes, so the two link up."""
    item_resources: dict[str, dict[str, ResourceDefinition]] = {}
    for operation in operations.values():
        segments = operation.path.rstrip("/").split("/")
        if not segments[-1].startswith("{"):
            continue
        parameter_name = segments[-1][1:-1]
        input_slot = find_input(operation.inputs, ParameterLocation.PATH, parameter_name)
        if input_slot is not None:
            item_resources.setdefault("/".join(segments[:-1]), {})[input_slot.resource.name] = input_slot.resource
    for operation in operations.values():
        if operation.method not in ("post", "put"):
            continue
        targets = item_resources.get(operation.path.rstrip("/"), {})
        if len(targets) != 1:
            continue
        (target,) = targets.values()
        operation.outputs += [
            replace(output, resource=target)
            for output in operation.outputs
            if output.is_primitive_identifier
            and output.cardinality == Cardinality.ONE
            and output.resource is not target
        ]


def bind_created_item_keys(
    schema: OpenApiSchema, operations: OperationMap, deferred: dict[str, DeferredBindings]
) -> None:
    """Link the key a client sends to `POST /things` to what `/things/{key}` takes, e.g. a chosen `title`."""
    item_slots: dict[str, dict[str, InputSlot]] = {}
    for operation in operations.values():
        parameter_name = naming.trailing_path_parameter(operation.path)
        for input_slot in operation.inputs:
            if (
                input_slot.parameter_location == ParameterLocation.PATH
                and input_slot.parameter_name == parameter_name
                and input_slot.resource_field is not None
            ):
                collection = naming.collection_path(operation.path)
                item_slots.setdefault(collection, {})[input_slot.resource.name] = input_slot
    for label, bindings in deferred.items():
        fields = bindings.writable_body_fields
        create = operations[label]
        slots = item_slots.get(create.path.rstrip("/"), {})
        if create.method.lower() != "post" or len(slots) != 1:
            continue
        (item_slot,) = slots.values()
        key = item_slot.parameter_name
        assert isinstance(key, str)
        if (
            key not in fields
            or not _is_scalar(fields[key])
            or any(
                slot.parameter_location == ParameterLocation.BODY and slot.parameter_name == key
                for slot in create.inputs
            )
        ):
            continue
        # A server-issued id is the identity, not the key the client sent.
        if any(
            naming.key_kind(field) == naming.KeyKind.IDENTIFIER
            for output in create.outputs
            for field in output.response_fields or ()
        ):
            continue
        declared = schema.find_operation_by_label(label)
        assert declared is not None
        status_code = declared.responses.first_successful_status_code()
        if status_code is None:
            continue
        # An output, not an input: a create needs a fresh key, never one taken from existing objects.
        create.outputs.append(
            OutputSlot(
                resource=item_slot.resource,
                pointer="",
                cardinality=Cardinality.ONE,
                status_code=status_code,
                body_field=key,
            )
        )


def bind_id_fields_to_returned_resources(operations: OperationMap) -> None:
    """Bind a placeholder `fromAirportId` to the resource responses return under `fromAirport`, by its `id`."""
    returned: dict[str, dict[str, ResourceDefinition]] = {}
    for operation in operations.values():
        for output in operation.outputs:
            segment = output.pointer.rstrip("/").rsplit("/", 1)[-1]
            if segment and not segment.startswith("*"):
                returned.setdefault(segment, {})[output.resource.name] = output.resource
    for operation in operations.values():
        for input_slot in operation.inputs:
            parameter_name = input_slot.parameter_name
            if input_slot.resource.source != DefinitionSource.PARAMETER_INFERENCE or not isinstance(
                parameter_name, str
            ):
                continue
            match = re.fullmatch(r"(.+?)_?(?:Id|ID|id)", parameter_name)
            if match is None:
                continue
            candidates = list(returned.get(match.group(1), {}).values())
            if len(candidates) != 1 or "id" not in candidates[0].fields:
                continue
            # The prefix must refer to the resource, or one generic association schema would take every `*Id` field.
            stem = naming.normalize_for_matching(candidates[0].name).removesuffix("response")
            if not naming.normalize_for_matching(match.group(1)).endswith(stem):
                continue
            input_slot.resource = candidates[0]
            input_slot.resource_field = "id"
            input_slot.is_suffix_matched = False


def bind_parent_keys(schema: OpenApiSchema, operations: OperationMap) -> None:
    """Bind the path keys of the parents an item lives under."""
    bind_parent_ids_to_parent_items(operations)
    bind_parent_keys_to_item_fields(schema, operations)


def bind_parent_ids_to_parent_items(operations: OperationMap) -> None:
    """Give a bare `{id}` nothing names in `/options/{id}/entry` what `/options/{id}` takes."""
    parents = _unambiguous_parents(_item_slots(operations))
    produced = _produced_resource_names(operations)
    fed = _fed_identifiers(operations)
    for operation in operations.values():
        for input_slot in operation.inputs:
            parent = _parent_item(input_slot, operation.path, parents, produced, fed)
            if parent:
                input_slot.resource = parent.resource
                input_slot.resource_field = parent.resource_field


def _item_slots(operations: OperationMap) -> dict[str, list[InputSlot]]:
    # The trailing path parameter of every item operation, by the path it keys (`/options/{id}`).
    item_slots: dict[str, list[InputSlot]] = {}
    for operation in operations.values():
        item_parameter = naming.trailing_path_parameter(operation.path)
        item_slot = find_input(operation.inputs, ParameterLocation.PATH, item_parameter) if item_parameter else None
        if item_slot is not None:
            item_slots.setdefault(operation.path.rstrip("/"), []).append(item_slot)
    return item_slots


def _unambiguous_parents(item_slots: dict[str, list[InputSlot]]) -> dict[str, InputSlot]:
    # One shape keying the items of several collections, e.g. a shared publish result, names none of them.
    keyed_paths: dict[str, set[str]] = {}
    for path, slots in item_slots.items():
        for slot in slots:
            keyed_paths.setdefault(slot.resource.name, set()).add(path)
    return {
        path: slots[0]
        for path, slots in item_slots.items()
        if len({(slot.resource.name, slot.resource_field) for slot in slots}) == 1
        and len(keyed_paths[slots[0].resource.name]) == 1
    }


def _parent_item(
    input_slot: InputSlot,
    path: str,
    parents: dict[str, InputSlot],
    produced: set[str],
    fed: set[tuple[str, str]],
) -> InputSlot | None:
    # Only a bare `{id}` no link reaches yet: nothing produces its placeholder and no field refers to it.
    parameter_name = input_slot.parameter_name
    if (
        input_slot.parameter_location != ParameterLocation.PATH
        or input_slot.resource.source != DefinitionSource.PARAMETER_INFERENCE
        or input_slot.resource.name in produced
        or (input_slot.resource.name, input_slot.resource_field) in fed
        or not isinstance(parameter_name, str)
        or parameter_name.lower() not in _BARE_KEYS
    ):
        return None
    placeholder = f"{{{parameter_name}}}"
    return parents.get(path.split(placeholder, 1)[0] + placeholder)


def bind_parent_keys_to_item_fields(schema: OpenApiSchema, operations: OperationMap) -> None:
    """Fill `{warehouseId}` of `/warehouses/{warehouseId}/shipments/{id}` from `Shipment.warehouseId` if unproduced."""
    produced = _produced_resource_names(operations)
    for label, operation in operations.items():
        item_parameter = naming.trailing_path_parameter(operation.path)
        if item_parameter is None:
            continue
        item_slot = find_input(operation.inputs, ParameterLocation.PATH, item_parameter)
        item = item_slot.resource if item_slot is not None else None
        if item is None or item.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
            continue
        declared = schema.find_operation_by_label(label)
        assert declared is not None
        path_parameters = {
            parameter.name: parameter
            for parameter in declared.iter_parameters()
            if parameter.location == ParameterLocation.PATH
        }
        # A `writeOnly` field is never in the item a response returns.
        unreadable = {
            field
            for response in declared.responses.iter_successful_responses()
            for field in write_only_fields(response)
        }
        for input_slot in operation.inputs:
            parameter_name = input_slot.parameter_name
            if (
                input_slot.parameter_location == ParameterLocation.PATH
                and parameter_name != item_parameter
                and isinstance(parameter_name, str)
                and parameter_name in item.fields
                # The item's own `id` keys the item, not its parent.
                and parameter_name.lower() not in _BARE_KEYS
                and input_slot.resource.source == DefinitionSource.PARAMETER_INFERENCE
                and input_slot.resource.name not in produced
                and parameter_name in path_parameters
                and parameter_name not in unreadable
                # A path segment takes one scalar of the declared type, not a list or a nested object.
                and _fits_path_parameter(item.types.get(parameter_name, set()), path_parameters[parameter_name])
            ):
                input_slot.resource = item
                input_slot.resource_field = parameter_name
                input_slot.is_parent_key = True


def _nested_items(
    parameter_name: str, resource_name: str, path: str, item_collections: frozenset[str]
) -> tuple[str, ...]:
    # `{id}` in `/options/{id}/entry/{entrypk}` refers to an option, never the `OptionEntry` listed under it.
    if parameter_name.lower() not in _BARE_KEYS:
        return ()
    own = naming.normalize_for_matching(resource_name)
    return tuple(name for name in naming.nested_resource_names(parameter_name, path, item_collections) if name != own)


def _names_nested_item(input_slot: InputSlot, resource_name: str, path: str, item_collections: frozenset[str]) -> bool:
    return (
        input_slot.parameter_location == ParameterLocation.PATH
        and isinstance(input_slot.parameter_name, str)
        and naming.normalize_for_matching(resource_name).endswith(
            _nested_items(input_slot.parameter_name, input_slot.resource.name, path, item_collections)
        )
    )


def _fits_path_parameter(field_types: set[str], parameter: OpenApiParameter) -> bool:
    if not field_types & SCALAR_TYPES:
        return False
    declared_types = declared_parameter_types(parameter)
    if field_types & set(declared_types):
        return True
    # A plain string segment accepts a number as is; a `format` or `pattern` (`uuid`) rules numbers out.
    parameter_schema = _parameter_schema(parameter)
    return (
        declared_types == ["string"]
        and isinstance(parameter_schema, dict)
        and "format" not in parameter_schema
        and "pattern" not in parameter_schema
    )


def _module_of(path: str) -> str:
    stripped = naming.strip_version_prefix(path).lstrip("/")
    head, _, _ = stripped.partition("/")
    return head


def _strip_trailing_digits(name: str) -> str:
    end = len(name)
    while end > 0 and name[end - 1].isdigit():
        end -= 1
    return name[:end] or name


def try_merge_input_resource(
    input_slot: InputSlot,
    producer_outputs: list[OutputSlot],
    resources: ResourceMap,
) -> tuple[str, str] | None:
    """A producer's resource and field to rebind a weakly bound input to, or `None`."""
    consumer_resource = input_slot.resource

    # A suffix match may have picked a less specific resource (`Blog post` over `Blog post public`)
    if consumer_resource.source >= DefinitionSource.SCHEMA_WITH_PROPERTIES and not input_slot.is_suffix_matched:
        return None

    for output in producer_outputs:
        producer_resource = resources[output.resource.name]

        if producer_resource.source != DefinitionSource.SCHEMA_WITH_PROPERTIES:
            continue

        param_name = input_slot.parameter_name
        # A nested body field (`recipient/clientId`) already refers to its own target, not the producer's resource.
        if not isinstance(param_name, str) or "/" in param_name:
            continue

        for resource_name in (input_slot.resource.name, producer_resource.name):
            matched_field = naming.find_matching_field(
                parameter=param_name,
                resource=resource_name,
                fields=producer_resource.fields,
                types=producer_resource.types,
            )

            if matched_field is not None:
                return producer_resource.name, matched_field

    return None


def find_producer_consumer_candidates(operations: OperationMap) -> list[tuple[str, str]]:
    """`(producer, consumer)` pairs a REST collection/item pattern relates: `POST /posts` and `GET /posts/{id}`."""
    candidates = []

    # Group by base path to reduce comparisons
    paths: dict[str, list[str]] = {}
    for name, node in operations.items():
        base = _extract_base_path(node.path)
        paths.setdefault(base, []).append(name)

    for names in paths.values():
        for producer_name in names:
            producer = operations[producer_name]
            if producer.method not in ("post", "put") or not producer.outputs:
                continue

            for consumer_name in names:
                consumer = operations[consumer_name]
                if not consumer.inputs:
                    continue
                if _is_collection_item_pattern(producer.path, consumer.path):
                    candidates.append((producer_name, consumer_name))

    return candidates


def _extract_base_path(path: str) -> str:
    """`/blog/posts/{id}` -> `/blog/posts`, dropping every parameter segment."""
    parts = [p for p in path.split("/") if not p.startswith("{")]
    return "/".join(parts).rstrip("/")


def _is_collection_item_pattern(collection_path: str, item_path: str) -> bool:
    """Whether `item_path` is `collection_path` plus one parameter: `/blog/posts` and `/blog/posts/{postId}`."""
    normalized_collection = collection_path.rstrip("/")
    normalized_item = item_path.rstrip("/")

    if not normalized_item.startswith(normalized_collection + "/"):
        return False

    remainder = normalized_item[len(normalized_collection) + 1 :]

    return remainder.startswith("{") and remainder.endswith("}") and len(remainder) > 2 and "/" not in remainder
