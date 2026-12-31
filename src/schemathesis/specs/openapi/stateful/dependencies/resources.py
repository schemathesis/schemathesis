from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from schemathesis.core import media_types
from schemathesis.core.errors import InvalidSchema, MalformedMediaType, RefResolutionError
from schemathesis.core.jsonschema import resolve_bundled_ref
from schemathesis.core.jsonschema.bundler import BUNDLE_STORAGE_KEY, BundleError
from schemathesis.core.jsonschema.resolver import Resolver, resolve_reference_uri
from schemathesis.core.jsonschema.types import (
    JsonSchema,
    JsonSchemaObject,
    declared_types,
    get_types,
    intersect_types,
    to_json_type_name,
)
from schemathesis.core.transforms import decode_pointer_segment, encode_pointer_segment
from schemathesis.specs.openapi.adapter.content_types import produces_v2
from schemathesis.specs.openapi.adapter.parameters import resource_name_from_ref
from schemathesis.specs.openapi.adapter.references import maybe_resolve_with_resolver, try_resolve_with_resolver
from schemathesis.specs.openapi.converter import WRITE_ONLY_KEYWORDS, has_annotation, repair_lone_surrogates
from schemathesis.specs.openapi.stateful.dependencies import naming
from schemathesis.specs.openapi.stateful.dependencies.models import (
    Cardinality,
    DefinitionSource,
    FlattenedSchemasByUri,
    NestedFKCache,
    OpenFields,
    OperationMap,
    OutputSlot,
    ResourceDefinition,
    ResourceMap,
    declared_field_types,
    extend_pointer,
    extract_fk_fields,
    extract_nested_fk_fields,
)
from schemathesis.specs.openapi.stateful.dependencies.naming import resource_name_from_path
from schemathesis.specs.openapi.stateful.dependencies.schemas import (
    ROOT_POINTER,
    flatten_schema,
    merge_value_schemas,
    schema_from_value,
    try_unwrap_composition,
    unwrap_schema,
)

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.responses import OpenApiResponse
    from schemathesis.specs.openapi.schemas import OpenApiSchema


def extract_outputs_from_responses(*, operation: APIOperation, state: InferenceState) -> Iterator[OutputSlot]:
    """Yield resources from 2xx responses, registering new ones in `state.resources`."""
    produces = _declared_media_types(produces_v2(operation))
    for response in operation.responses.iter_successful_responses():
        try:
            outputs = list(
                iter_outputs_from_response(
                    method=operation.method,
                    path=operation.path,
                    response=response,
                    produces=produces,
                    state=state,
                )
            )
        except (RefResolutionError, InvalidSchema):
            # An unusable `$ref` hides only this response's resources
            continue
        yield from outputs


ResponseOutputsCache: TypeAlias = dict[str, list[OutputSlot]]
# Field types by the identity of the schema declaring them, kept next to it so the identity stays its own.
FieldTypesCache: TypeAlias = dict[int, tuple[object, dict[str, frozenset[str]]]]


@dataclass(slots=True)
class InferenceState:
    """What the per-operation scan shares across every operation of one schema."""

    # Body-field FK suffixes create resources only for these names
    candidate_resource_names: frozenset[str]
    resources: ResourceMap
    # Resources upgraded to a better definition, so existing input slots pick up their fields.
    updated_resources: set[str]
    # Same schemas are often flattened multiple times.
    flattened_schemas_by_uri: FlattenedSchemasByUri
    # Per-operation response resources, materialized once and replayed by input + output extraction.
    response_outputs_cache: ResponseOutputsCache
    nested_fk_cache: NestedFKCache
    # Collections whose items a path keys, so `{id}` in `/options/{id}/entry` knows `entry` lists items.
    item_collections: frozenset[str]
    # Responses share schemas, whose field types are read once.
    field_types_cache: FieldTypesCache

    @classmethod
    def for_schema(cls, schema: OpenApiSchema) -> InferenceState:
        return cls(
            candidate_resource_names=naming.collect_candidate_resource_names(schema.raw_schema),
            resources={},
            updated_resources=set(),
            flattened_schemas_by_uri={},
            response_outputs_cache={},
            nested_fk_cache={},
            item_collections=naming.item_collections(schema._get_paths() or {}),
            field_types_cache={},
        )


def cached_outputs_from_responses(*, operation: APIOperation, state: InferenceState) -> list[OutputSlot]:
    """Extract an operation's response resources once; input and output extraction both read them."""
    cache = state.response_outputs_cache
    cached = cache.get(operation.label)
    if cached is None:
        cached = list(extract_outputs_from_responses(operation=operation, state=state))
        cache[operation.label] = cached
    return cached


def iter_outputs_from_response(
    *,
    method: str,
    path: str,
    response: OpenApiResponse,
    produces: list[str],
    state: InferenceState,
) -> Iterator[OutputSlot]:
    resources = state.resources
    flattened_schemas_by_uri = state.flattened_schemas_by_uri
    status_code = response.status_code
    current_resolver, schema = response.get_raw_schema()

    if isinstance(schema, bool):
        boolean_output = _output_from_boolean_schema(path=path, resources=resources, status_code=status_code)
        if boolean_output is not None:
            yield boolean_output
        return None
    elif not isinstance(schema, dict):
        return None

    target_resolver, resolved = maybe_resolve_with_resolver(schema, current_resolver, allow_boolean=True)
    example_output = _output_from_examples(
        schema=schema,
        shape=_schema_from_examples(resolved, target_resolver, response),
        method=method,
        path=path,
        response=response,
        state=state,
        resolver=current_resolver,
    )
    if example_output is not None:
        yield example_output
        return None

    # A bare POST/PUT response identifies what it created: a slug string is `Recipe.slug`, an integer `User.id`
    schema_type = schema.get("type")
    if _is_created_identifier(method=method, schema_type=schema_type, response=response, produces=produces):
        primitive_output = _output_from_primitive(
            path=path, resources=resources, value_types=frozenset((schema["type"],)), status_code=status_code
        )
        if primitive_output is not None:
            yield primitive_output
            return None

    # `GET /products` returning `["foo", "bar"]` lists Product identifiers
    if method == "get" and schema_type == "array":
        items = schema.get("items")
        if isinstance(items, dict) and items.get("type") in ("string", "integer"):
            primitive_array = _output_from_primitive(
                path=path,
                resources=resources,
                value_types=frozenset((items["type"],)),
                status_code=status_code,
                cardinality=Cardinality.MANY,
            )
            if primitive_array is not None:
                yield primitive_array
                return None

    # A GET map `{<id>: <object>}` without `properties` keys its values by identifier
    if method == "get" and schema_type == "object" and not schema.get("properties"):
        additional = schema.get("additionalProperties")
        if isinstance(additional, dict) and (additional.get("type") == "object" or "$ref" in additional):
            map_output = _output_from_map_by_id(path=path, resources=resources, status_code=status_code)
            if map_output is not None:
                # The values are what the response declares, not the resource the keys identify.
                map_output.response_fields = _declared_fields(additional, current_resolver)
                map_output.field_types = _declared_field_types(additional, current_resolver, state.field_types_cache)
                yield map_output
                return None

    parent_ref = schema.get("$ref")
    # The same `$ref` text names different schemas in different documents.
    parent_uri = resolve_reference_uri(current_resolver.base_uri, parent_ref) if isinstance(parent_ref, str) else None
    current_resolver = target_resolver

    # Envelopes like `{data: {...}}` or `{result: {...}, status: ..., time: ...}`
    pointer = None
    properties = resolved.get("properties", {})
    if not isinstance(properties, dict):
        properties = {}
    wrapper_field = _envelope_wrapper_field(properties)
    # Next to metadata, referenced lists are pagination wrappers handled below; property-less objects have no fields
    if (
        wrapper_field is not None
        and isinstance(properties[wrapper_field], dict)
        and (
            len(properties) == 1
            or not (
                _is_referenced_array(properties[wrapper_field], current_resolver)
                or _is_object_without_properties(properties[wrapper_field], current_resolver)
            )
        )
    ):
        pointer = f"/{wrapper_field}"
        resolved = properties[wrapper_field]
        # A created id wrapped next to status fields: `{httpStatus: ..., response: "<id>"}`
        if method == "post" and resolved.get("type") in ("string", "integer"):
            primitive_output = _output_from_primitive(
                path=path,
                resources=resources,
                value_types=frozenset((resolved["type"],)),
                status_code=status_code,
                pointer=pointer,
            )
            if primitive_output is not None:
                yield primitive_output
            return None
        if len(properties) > 1 and "$ref" in resolved:
            # The wrapped schema refers to the resource; resolve it so the steps below see a nested page (`Page`)
            parent_ref = resolved["$ref"]
            parent_uri = resolve_reference_uri(current_resolver.base_uri, parent_ref)
            current_resolver, resolved = maybe_resolve_with_resolver(resolved, current_resolver)

    resolved = try_unwrap_composition(resolved, current_resolver)
    current_resolver = current_resolver.enter(cast(JsonSchemaObject, resolved))

    if "allOf" in resolved:
        if parent_uri is not None and parent_uri in flattened_schemas_by_uri:
            flattened = flattened_schemas_by_uri[parent_uri]
        else:
            try:
                flattened = flatten_schema(
                    cast(dict, resolved),
                    current_resolver,
                    nullable_keyword=response.adapter.nullable_keyword,
                )
            except BundleError:
                flattened = resolved
            if parent_uri is not None:
                flattened_schemas_by_uri[parent_uri] = flattened
    else:
        flattened = resolved

    unwrapped = unwrap_schema(schema=flattened, path=path, parent_ref=parent_ref, resolver=current_resolver)

    recovered_ref = None
    if unwrapped.pointer != ROOT_POINTER and "allOf" in resolved:
        recovered_ref = _recover_ref_from_allof(
            branches=resolved["allOf"],
            pointer=unwrapped.pointer,
            resolver=current_resolver,
        )

    output = _extract_output(
        schema=unwrapped.schema,
        path=path,
        status_code=status_code,
        pointer=unwrapped.pointer,
        state=state,
        resolver=unwrapped.resolver,
        parent_ref=recovered_ref or unwrapped.ref or parent_ref,
    )
    if output is None:
        return
    if output.cardinality == Cardinality.ONE:
        if flattened is not resolved and unwrapped.pointer == ROOT_POINTER:
            # Flattening keeps one `allOf` reference only; the fields of every inherited schema belong to the response
            output.response_fields = _declared_fields(resolved, current_resolver)
            output.field_types = _declared_field_types(resolved, current_resolver, state.field_types_cache)
        if pointer is None and unwrapped.pointer != ROOT_POINTER:
            output.identifier_pointer = _envelope_identifier_pointer(flattened, output.resource.name)
    if pointer is not None:
        output.pointer = pointer if unwrapped.pointer == ROOT_POINTER else pointer + unwrapped.pointer
    yield output
    # Sub-resources; for a list, look into the properties of its items
    sub_search_schema: Mapping[str, Any] = unwrapped.schema
    sub_search_resolver = unwrapped.resolver
    if output.cardinality == Cardinality.MANY:
        sub_search_resolver, sub_search_schema = _enter_items(sub_search_schema, sub_search_resolver)
    properties = sub_search_schema.get("properties")
    if not isinstance(properties, dict):
        return
    for property_name, subschema in properties.items():
        if not isinstance(subschema, dict):
            continue
        reference = subschema.get("$ref")
        if reference is None:
            items = subschema.get("items")
            if isinstance(items, dict):
                reference = items.get("$ref")
        if not isinstance(reference, str):
            continue
        sub_output = _extract_output(
            schema=subschema,
            path=path,
            status_code=status_code,
            pointer=extend_pointer(output.pointer, property_name, parent_cardinality=output.cardinality),
            state=state,
            resolver=sub_search_resolver,
            parent_ref=reference,
        )
        if sub_output is None:
            continue
        yield sub_output
        # A list wrapper (`{response: {content: [...]}}`) adds its leaf items, not the envelope
        if sub_output.cardinality == Cardinality.ONE:
            sub_resolver, resolved_sub = maybe_resolve_with_resolver(subschema, sub_search_resolver)
            sub_unwrapped = unwrap_schema(schema=resolved_sub, path=path, parent_ref=reference, resolver=sub_resolver)
            if sub_unwrapped.pointer != ROOT_POINTER:
                inner_output = _extract_output(
                    schema=sub_unwrapped.schema,
                    path=path,
                    status_code=status_code,
                    pointer=sub_output.pointer + sub_unwrapped.pointer,
                    state=state,
                    resolver=sub_unwrapped.resolver,
                    parent_ref=sub_unwrapped.ref or reference,
                )
                if inner_output is not None:
                    yield inner_output


def _output_from_examples(
    *,
    schema: JsonSchemaObject,
    shape: JsonSchemaObject | None,
    method: str,
    path: str,
    response: OpenApiResponse,
    state: InferenceState,
    resolver: Resolver,
) -> OutputSlot | None:
    """The resource that `shape`, the schema of the response's examples, identifies, if any."""
    if shape is None:
        return None
    # `GET /orders` returning `["N_1", "N_2"]` lists Order identifiers
    item_type = shape.get("items", {}).get("type")
    if method == "get" and item_type in ("string", "integer") and naming.trailing_path_parameter(path) is None:
        return _output_from_primitive(
            path=path,
            resources=state.resources,
            value_types=frozenset((item_type,)),
            status_code=response.status_code,
            cardinality=Cardinality.MANY,
        )
    pointer = ""
    properties = shape.get("properties", {})
    wrapper_field = _envelope_wrapper_field(properties)
    if wrapper_field is not None:
        pointer = f"/{wrapper_field}"
        shape = properties[wrapper_field]
    items = schema.get("items")
    parent_ref = schema.get("$ref") or (items.get("$ref") if isinstance(items, dict) else None)
    unwrapped = unwrap_schema(schema=shape, path=path, parent_ref=parent_ref, resolver=resolver)
    example_fields = unwrapped.schema.get("items", unwrapped.schema).get("properties", {})
    name = resource_name_from_ref(parent_ref) if parent_ref is not None else resource_name_from_path(path)
    # Without an identifier, the example may describe something else, like settings or statistics.
    types = {field: set(get_types(cast(dict, subschema))) for field, subschema in example_fields.items()}
    if name is None or naming.find_matching_field(parameter="id", resource=name, fields=[*types], types=types) is None:
        return None
    output = _extract_output(
        schema=unwrapped.schema,
        path=path,
        status_code=response.status_code,
        pointer=(pointer + unwrapped.pointer).rstrip("/") or ROOT_POINTER,
        state=state,
        resolver=unwrapped.resolver,
        parent_ref=parent_ref,
        fields_source=DefinitionSource.RESPONSE_EXAMPLE,
    )
    assert output is not None
    # An example may leave fields out, so the response still declares none.
    output.response_fields = None
    output.example_foreign_keys = [
        *extract_fk_fields({field: (resolver, subschema) for field, subschema in example_fields.items()}),
        *extract_nested_fk_fields({"properties": example_fields}, resolver),
    ]
    return output


# Keywords that describe the fields or items of a value
_SHAPE_KEYWORDS = frozenset(
    {
        "const",
        "if",
        "prefixItems",
        "required",
        "properties",
        "patternProperties",
        "additionalProperties",
        "items",
        "allOf",
        "anyOf",
        "oneOf",
        "enum",
    }
)


def _schema_from_examples(
    resolved: Mapping[str, Any], resolver: Resolver, response: OpenApiResponse
) -> JsonSchemaObject | None:
    """Schema of the response's examples when its own one declares no fields; `None` if it does or no example fits."""
    described = resolved
    if resolved.get("type") == "array" and isinstance(resolved.get("items"), dict):
        _, described = maybe_resolve_with_resolver(resolved["items"], resolver)
        if not _may_be_object(described):
            return None
    # `additionalProperties: true` allows any field without naming one.
    if any(described[keyword] not in (None, True, {}, []) for keyword in _SHAPE_KEYWORDS & described.keys()):
        return None
    examples = list(response.iter_raw_schema_examples())
    if "example" in resolved:
        examples.append(resolved["example"])
    if not examples:
        return None
    types = get_types(cast(dict, resolved))
    shapes = [
        schema_from_value(example)
        for example in examples
        if (isinstance(example, dict) and "object" in types) or (isinstance(example, list) and "array" in types)
    ]
    # Lone surrogates have no UTF-8 form, so a link can not name a field with them.
    return cast(JsonSchemaObject, repair_lone_surrogates(merge_value_schemas(shapes))) if shapes else None


ENVELOPE_WRAPPER_FIELDS = frozenset({"data", "result", "response", "payload", "content"})
# Wrapper siblings that describe the response, not the wrapped resource; an `id` next to `result` blocks unwrapping
ENVELOPE_METADATA_FIELDS = frozenset(
    {
        "status",
        "httpstatus",
        "time",
        "usage",
        "message",
        "messages",
        "success",
        "issuccess",
        "error",
        "errors",
        "warnings",
        "meta",
        "metadata",
    }
)


def _envelope_wrapper_field(properties: Mapping[str, Any]) -> str | None:
    wrappers = [name for name in properties if name.lower() in ENVELOPE_WRAPPER_FIELDS]
    if len(wrappers) != 1:
        return None
    if all(name == wrappers[0] or name.lower() in ENVELOPE_METADATA_FIELDS for name in properties):
        return wrappers[0]
    return None


def _envelope_identifier_pointer(envelope: Mapping[str, Any], resource_name: str) -> str | None:
    # `{bookingid: 1, booking: {...}}`: the identifier of the wrapped booking sits next to it
    properties = envelope["properties"]
    identifier = naming.normalize_for_matching(resource_name) + "id"
    for name in properties:
        if naming.normalize_for_matching(name) == identifier:
            return f"/{encode_pointer_segment(name)}"
    return None


def _enter_items(schema: Mapping[str, Any], resolver: Resolver) -> tuple[Resolver, Mapping[str, Any]]:
    """The schema of the items of a list, or `schema` itself when it declares none."""
    items = schema.get("items")
    return maybe_resolve_with_resolver(items, resolver) if isinstance(items, dict) else (resolver, schema)


def _is_referenced_array(schema: Mapping[str, Any], resolver: Resolver) -> bool:
    if "$ref" not in schema:
        return False
    _, resolved = maybe_resolve_with_resolver(schema, resolver)
    return resolved.get("type") == "array" or "items" in resolved


def _is_object_without_properties(schema: Mapping[str, Any], resolver: Resolver) -> bool:
    _, resolved = maybe_resolve_with_resolver(schema, resolver)
    return resolved.get("type") == "object" and not any(
        keyword in resolved for keyword in ("properties", "allOf", "anyOf", "oneOf")
    )


def _named_after_path(schema: Mapping[str, Any], parent_ref: str | None) -> bool:
    """Whether only the path names what a schema, or the items of an array schema, declare: no `$ref`, even in allOf."""
    if parent_ref is not None:
        return False
    items = schema.get("items")
    declared = items if isinstance(items, dict) else schema
    branches = declared.get("allOf")
    return "$ref" not in declared and not (
        isinstance(branches, list) and any(isinstance(branch, dict) and "$ref" in branch for branch in branches)
    )


def _recover_ref_from_allof(*, branches: list[object], pointer: str, resolver: Resolver) -> str | None:
    """`$ref` of the property at `pointer` in the allOf branch declaring it, as canonicalization inlines references."""
    segments = [s for s in pointer.strip("/").split("/") if s]

    for branch in branches:
        if not isinstance(branch, dict):
            continue
        _, resolved_branch = maybe_resolve_with_resolver(branch, resolver)
        properties = resolved_branch.get("properties", {})

        if isinstance(properties, dict) and segments[-1] in properties:
            original_properties = branch.get("properties", {})
            if segments[-1] in original_properties:
                prop_schema = original_properties[segments[-1]]
                if not isinstance(prop_schema, dict):
                    return None
                items = prop_schema.get("items")
                return prop_schema.get("$ref") or (items.get("$ref") if isinstance(items, dict) else None)

    return None


def _output_from_boolean_schema(*, path: str, resources: ResourceMap, status_code: str) -> OutputSlot | None:
    name = resource_name_from_path(path)
    if name is None:
        return None
    resource = resources.get(name)
    if resource is None:
        resource = ResourceDefinition.without_properties(name)
        resources[name] = resource
    # An existing resource has at least one field, so it stays as is
    return OutputSlot(resource=resource, cardinality=Cardinality.ONE, pointer=ROOT_POINTER, status_code=status_code)


def _is_created_identifier(*, method: str, schema_type: object, response: OpenApiResponse, produces: list[str]) -> bool:
    """Whether a POST/PUT response body is just the identifier of what it created."""
    return (
        schema_type in ("string", "integer")
        and method in ("post", "put")
        and _response_can_be_identifier(response, produces)
    )


def _response_can_be_identifier(response: OpenApiResponse, produces: list[str]) -> bool:
    media_type = response.get_raw_schema_media_type()
    if media_type is not None:
        return _body_can_be_identifier(media_type)
    # Open API 2.0 responses declare no media type of their own, so the operation's `produces` lists the candidates
    return not produces or any(_body_can_be_identifier(candidate) for candidate in produces)


def _declared_media_types(produces: object) -> list[str]:
    """Media types a `produces` value lists; a malformed non-list value or non-string entry lists none."""
    if not isinstance(produces, list):
        return []
    return [media_type for media_type in produces if isinstance(media_type, str)]


_IDENTIFIER_MEDIA_TYPES = (("application", "json"), ("text", "plain"))


def _body_can_be_identifier(media_type: str) -> bool:
    """Whether a whole body of this media type can be a bare identifier, not a document such as SDP or HTML."""
    try:
        parsed = media_types.parse(media_type)
    except MalformedMediaType:
        return False
    return media_types.is_json_parts(parsed) or any(
        media_types.matches_parts(parsed, candidate) for candidate in _IDENTIFIER_MEDIA_TYPES
    )


def _output_from_primitive(
    *,
    path: str,
    resources: ResourceMap,
    value_types: frozenset[str],
    status_code: str,
    cardinality: Cardinality = Cardinality.ONE,
    pointer: str = ROOT_POINTER,
) -> OutputSlot | None:
    name = resource_name_from_path(path)
    if name is None:
        return None

    resource = resources.get(name)
    if resource is None:
        resource = ResourceDefinition.inferred_from_parameter(name=name, parameter_name="id")
        resources[name] = resource
    elif not resource.fields:
        resource.fields = ["id"]

    return OutputSlot(
        resource=resource,
        status_code=status_code,
        cardinality=cardinality,
        pointer=pointer,
        is_primitive_identifier=True,
        named_after_path=True,
        value_types=value_types,
    )


def _output_from_map_by_id(*, path: str, resources: ResourceMap, status_code: str) -> OutputSlot | None:
    """Name the resource after the parent segment, as `statuses` in `GET /teams/statuses` keys `Team` ids."""
    segments = [s for s in path.split("/") if s]
    if len(segments) < 2:
        name = resource_name_from_path(path)
    else:
        parent_path = "/" + "/".join(segments[:-1])
        name = resource_name_from_path(parent_path) or resource_name_from_path(path)
    if name is None:
        return None

    resource = resources.get(name)
    if resource is None:
        resource = ResourceDefinition.inferred_from_parameter(name=name, parameter_name="id")
        resources[name] = resource

    return OutputSlot(
        resource=resource,
        status_code=status_code,
        cardinality=Cardinality.MANY,
        pointer=ROOT_POINTER,
        extract_object_keys=True,
    )


def _extract_output(
    *,
    schema: Mapping[str, Any],
    path: str,
    status_code: str,
    pointer: str,
    state: InferenceState,
    resolver: Resolver,
    parent_ref: str | None,
    fields_source: DefinitionSource = DefinitionSource.SCHEMA_WITH_PROPERTIES,
) -> OutputSlot | None:
    """The resource the schema, or the items of an array schema, declare at `pointer`; None if they name none."""
    named_after_path = _named_after_path(schema, parent_ref)
    cardinality = Cardinality.ONE
    if schema.get("type") == "array" or "items" in schema:
        items = schema.get("items")
        if not isinstance(items, dict):
            return None
        cardinality = Cardinality.MANY
        parent_ref = items.get("$ref") or parent_ref
        resolver, schema = maybe_resolve_with_resolver(items, resolver)

    resource = _extract_resource_from_schema(
        schema=schema,
        path=path,
        state=state,
        resolver=resolver,
        parent_ref=parent_ref,
        fields_source=fields_source,
    )
    if resource is None:
        return None
    return OutputSlot(
        resource=resource,
        status_code=status_code,
        cardinality=cardinality,
        pointer=pointer,
        response_fields=_declared_fields(schema, resolver),
        field_types=_declared_field_types(schema, resolver, state.field_types_cache),
        named_after_path=named_after_path,
    )


def _extract_resource_from_schema(
    *,
    schema: Mapping[str, Any],
    path: str,
    state: InferenceState,
    resolver: Resolver,
    parent_ref: str | None,
    fields_source: DefinitionSource,
) -> ResourceDefinition | None:
    """Register or upgrade the resource the schema names; None for a non-object schema."""
    resource_name: str | None = None

    ref = schema.get("$ref")
    if ref is not None:
        resource_name = resource_name_from_ref(ref)
    elif parent_ref is not None:
        resource_name = resource_name_from_ref(parent_ref)
    else:
        resource_name = naming.resource_name_from_path(path)

    if resource_name is None:
        return None

    resource = state.resources.get(resource_name)

    if resource is None or resource.source < DefinitionSource.SCHEMA_WITH_PROPERTIES:
        schema_resolver, resolved = maybe_resolve_with_resolver(schema, resolver)

        if "type" in resolved and resolved["type"] != "object" and "properties" not in resolved:
            return None

        properties = _collect_properties(resolved, schema_resolver)
        if properties:
            fields = sorted(properties)
            types = {}
            for property_name, (field_resolver, subschema) in properties.items():
                resolved_subschema: Mapping[str, Any] | bool = subschema
                if isinstance(subschema, dict):
                    _, resolved_subschema = maybe_resolve_with_resolver(subschema, field_resolver)
                types[property_name] = set(get_types(cast(dict, resolved_subschema)))
            own = resolved.get("properties")
            inherited_fields = frozenset(properties) - frozenset(own if isinstance(own, dict) else ())
            source = fields_source
            fk_fields = extract_fk_fields(properties)
            # Includes nested FKs under inherited properties
            nested_fk_fields = [
                nested
                for field, (field_resolver, subschema) in properties.items()
                for nested in extract_nested_fk_fields({"properties": {field: subschema}}, field_resolver)
            ]
        else:
            fields = []
            types = {}
            inherited_fields = frozenset()
            source = DefinitionSource.SCHEMA_WITHOUT_PROPERTIES
            fk_fields = []
            nested_fk_fields = []
        if resource is not None:
            if resource.source < source:
                resource.source = source
                resource.fields = fields
                resource.types = types
                resource.fk_fields = fk_fields
                resource.nested_fk_fields = nested_fk_fields
                resource.inherited_fields = inherited_fields
                state.updated_resources.add(resource_name)
        else:
            resource = ResourceDefinition(
                name=resource_name,
                fields=fields,
                types=types,
                source=source,
                fk_fields=fk_fields,
                nested_fk_fields=nested_fk_fields,
                inherited_fields=inherited_fields,
            )
            state.resources[resource_name] = resource

    return resource


def remove_unused_resources(operations: OperationMap, resources: ResourceMap) -> None:
    used_resources: set[str] = set()
    for operation in operations.values():
        used_resources.update(input_slot.resource.name for input_slot in operation.inputs)
        used_resources.update(output_slot.resource.name for output_slot in operation.outputs)

    unused = set(resources.keys()) - used_resources
    for resource_name in unused:
        del resources[resource_name]


Properties: TypeAlias = dict[str, tuple[Resolver, JsonSchema]]
# Properties behind a reference, with every reference followed while collecting them.
PropertiesCache: TypeAlias = dict[tuple[str, str], tuple[Properties, frozenset[str]]]


def _collect_properties(schema: Mapping[str, Any], resolver: Resolver) -> Properties:
    return _collect_inherited_properties(schema, resolver, frozenset(), {})[0]


def _collect_inherited_properties(
    schema: Mapping[str, Any], resolver: Resolver, seen: frozenset[str], cache: PropertiesCache
) -> tuple[Properties, frozenset[str]]:
    resolver = resolver.enter(cast(JsonSchemaObject, schema))
    # Properties inherited through `allOf` belong to the resource as much as its own ones.
    properties: Properties = {}
    own = schema.get("properties")
    if isinstance(own, dict):
        properties.update(
            (name, (resolver, subschema)) for name, subschema in own.items() if isinstance(subschema, (dict, bool))
        )
    branches = schema.get("allOf")
    if not isinstance(branches, list):
        return properties, frozenset()
    followed: set[str] = set()
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        reference = branch.get("$ref")
        if reference is None:
            branch_properties, branch_followed = _collect_inherited_properties(branch, resolver, seen, cache)
        else:
            if not isinstance(reference, str):
                continue
            # The same `$ref` text names different schemas in different documents.
            uri = resolve_reference_uri(resolver.base_uri, reference)
            followed.add(uri)
            if uri in seen:
                continue
            key = (resolver.base_uri, reference)
            cached = cache.get(key)
            # Reusable only when no reference it followed is on the current path, as the cycle guard would differ
            if cached is not None and seen.isdisjoint(cached[1]):
                branch_properties, branch_followed = cached
            else:
                try:
                    branch_resolver, resolved = maybe_resolve_with_resolver(branch, resolver)
                except (RefResolutionError, InvalidSchema):
                    continue
                branch_properties, branch_followed = _collect_inherited_properties(
                    resolved, branch_resolver, seen | {uri}, cache
                )
                if seen.isdisjoint(branch_followed):
                    cache[key] = (branch_properties, branch_followed)
        followed.update(branch_followed)
        for name, entry in branch_properties.items():
            properties.setdefault(name, entry)
    return properties, frozenset(followed)


def write_only_fields(response: OpenApiResponse) -> set[str]:
    """Top-level fields the response declares `writeOnly`, which therefore never appear in it."""
    current_resolver, schema = response.get_raw_schema()
    if not isinstance(schema, dict):
        return set()
    try:
        schema_resolver, resolved = maybe_resolve_with_resolver(schema, current_resolver)
        properties = _collect_properties(resolved, schema_resolver)
    except (RefResolutionError, InvalidSchema):
        return set()
    return {
        name
        for name, (field_resolver, field) in properties.items()
        if has_annotation(field, WRITE_ONLY_KEYWORDS, field_resolver, try_resolve_with_resolver)
    }


def referenced_schema_names(response: OpenApiResponse, pointer: str) -> dict[str, str]:
    """Schema each field of the object at `pointer` (of each item, for a list) refers to: `role` -> `NestedRole`."""
    schema_resolver, schema = response.get_raw_schema()
    try:
        current_resolver, current = maybe_resolve_with_resolver(
            schema if isinstance(schema, dict) else {}, schema_resolver
        )
        for name in (decode_pointer_segment(part) for part in pointer.split("/") if part):
            entry_resolver, subschema = _collect_properties(current, current_resolver).get(name, (current_resolver, {}))
            current_resolver, current = maybe_resolve_with_resolver(
                subschema if isinstance(subschema, dict) else {}, entry_resolver
            )
        current_resolver, current = _enter_items(current, current_resolver)
    except (RefResolutionError, InvalidSchema):
        # An object behind a broken reference refers to nothing
        return {}
    names = {}
    for name, (_, subschema) in _collect_properties(current, current_resolver).items():
        field = subschema if isinstance(subschema, dict) else {}
        branches = field.get("allOf")
        # A read-only nested object may come wrapped as `allOf: [{$ref}]`.
        wrapped = branches[0] if isinstance(branches, list) and len(branches) == 1 else {}
        reference = field.get("$ref", wrapped.get("$ref") if isinstance(wrapped, dict) else None)
        if isinstance(reference, str):
            names[name] = resource_name_from_ref(reference)
    return names


def declared_field_values(response: OpenApiResponse, pointer: str, field: str) -> list[Any] | None:
    """Values the response allows for `field` of the object at `pointer`; `None` when it does not list them."""
    current_resolver, schema = response.get_raw_schema()
    # Outputs come from the response body, so the schema is an object.
    assert isinstance(schema, dict)
    current: Any = schema
    # References up to the field were resolved when the output was extracted; the field's own are resolved below.
    for name in [*(decode_pointer_segment(part) for part in pointer.split("/") if part), field]:
        current_resolver, current = maybe_resolve_with_resolver(current, current_resolver)
        # A list's fields are those of its items.
        current_resolver, current = _enter_items(current, current_resolver)
        entry = _collect_properties(current, current_resolver).get(name)
        # A field declared without a schema (`true`) may hold anything.
        if entry is None or not isinstance(entry[1], dict):
            return None
        current_resolver, current = entry
    return allowed_values(current, current_resolver, ref_siblings_apply=response.adapter.ref_siblings_apply)


def allowed_values(
    schema: Mapping[str, Any], resolver: Resolver | None, *, ref_siblings_apply: bool
) -> list[Any] | None:
    """Values `enum` or `const` limit `schema` to that its `type` allows; `None` when it lists none.

    Without a resolver, references are followed into the schema's bundle.
    """
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    values: list[Any] | None = None
    types: frozenset[str] | None = None
    # Each node records whether it sits under a nullable schema.
    pending: list[tuple[Resolver | None, Mapping[str, Any], bool]] = [(resolver, schema, False)]
    # `allOf` chains may be recursive.
    seen: set[tuple[int, bool]] = set()
    while pending:
        current_resolver, node, nullable = pending.pop()
        # A nullable schema accepts `null` along with everything under it; OpenAPI 3.0 keeps `nullable` next to `$ref`.
        nullable = nullable or _is_nullable(node)
        if "$ref" in node:
            target_resolver = current_resolver
            if current_resolver is None:
                # Without a resolver every node is a bundled body schema or one of its `allOf` branches.
                target: Mapping[str, Any] = resolve_bundled_ref(cast("dict[str, Any]", node), bundled)
            else:
                try:
                    target_resolver, target = maybe_resolve_with_resolver(node, current_resolver)
                except (RefResolutionError, InvalidSchema):
                    continue
            if ref_siblings_apply and target is not node:
                pending.append((target_resolver, target, nullable))
            else:
                current_resolver, node = target_resolver, target
                nullable = nullable or _is_nullable(node)
        if (id(node), nullable) in seen:
            continue
        seen.add((id(node), nullable))
        listed = [node["const"]] if "const" in node else node.get("enum")
        if isinstance(listed, list):
            values = listed if values is None else [value for value in values if contains_value(listed, value)]
        node_types = declared_types(node)
        if node_types is not None:
            # `nullable` adds `null` to the type; `enum` still decides whether `null` is allowed.
            if nullable:
                node_types |= {"null"}
            types = node_types if types is None else frozenset(intersect_types(types, node_types))
        branches = node.get("allOf")
        if isinstance(branches, list):
            pending.extend((current_resolver, branch, nullable) for branch in branches if isinstance(branch, dict))
    if values is None:
        return None
    # A listed value the declared `type` rules out never appears in a valid instance.
    if types is not None:
        values = [
            value
            for value in values
            if _json_type(value) in types or (_json_type(value) == "integer" and "number" in types)
        ]
    return values


def _is_nullable(schema: Mapping[str, Any]) -> bool:
    return schema.get("nullable") is True or schema.get("x-nullable") is True


def _json_type(value: Any) -> str:
    # JSON Schema counts whole floats (`1.0`) as integers.
    if isinstance(value, float) and value.is_integer():
        return "integer"
    return to_json_type_name(value)


def contains_value(values: list[Any], value: Any) -> bool:
    # JSON Schema equality: `1` equals `1.0`, but a boolean is never a number.
    return any(candidate == value and isinstance(candidate, bool) == isinstance(value, bool) for candidate in values)


def _declared_fields(schema: Mapping[str, Any], resolver: Resolver) -> frozenset[str] | None:
    """Fields declared by an object schema, its `allOf` parents, and any of their `oneOf` / `anyOf` alternatives."""
    schema_resolver, resolved = maybe_resolve_with_resolver(schema, resolver)
    if not _may_be_object(resolved):
        # Binary or scalar bodies have no fields at all
        return frozenset()
    alternative_fields, is_open = _alternative_fields(resolved, schema_resolver)
    fields = frozenset(_collect_properties(resolved, schema_resolver)) | alternative_fields
    if not fields:
        return None
    return OpenFields(fields) if is_open else fields


def _declared_field_types(
    schema: Mapping[str, Any], resolver: Resolver, cache: FieldTypesCache
) -> dict[str, frozenset[str]]:
    """Types of the fields an object schema and its `allOf` parents declare."""
    schema_resolver, resolved = maybe_resolve_with_resolver(schema, resolver)
    cached = cache.get(id(resolved))
    if cached is not None and cached[0] is resolved:
        return cached[1]
    types = declared_field_types(_collect_properties(resolved, schema_resolver)) if _may_be_object(resolved) else {}
    cache[id(resolved)] = (resolved, types)
    return types


def _may_be_object(schema: Mapping[str, Any]) -> bool:
    return "object" in get_types(cast(dict, schema)) or "properties" in schema


def _alternative_fields(schema: Mapping[str, Any], resolver: Resolver) -> tuple[frozenset[str], bool]:
    """Fields the `oneOf` / `anyOf` alternatives within `schema` declare, and whether one may hold any field."""
    fields: frozenset[str] = frozenset()
    is_open = False
    for branch_resolver, branch in _iter_object_alternatives(schema, resolver):
        declared = frozenset(_collect_properties(branch, branch_resolver))
        fields |= declared
        # An object alternative listing no fields may hold any, as a bare object response may
        is_open = is_open or not (
            declared
            or any(
                _collect_properties(nested, nested_resolver)
                for nested_resolver, nested in _iter_object_alternatives(branch, branch_resolver)
            )
        )
    return fields, is_open


def _iter_object_alternatives(
    schema: Mapping[str, Any], resolver: Resolver
) -> Iterator[tuple[Resolver, Mapping[str, Any]]]:
    """Object schemas that `oneOf` / `anyOf` at any depth of the composition of `schema` list, each reference once."""
    seen: set[tuple[str, bool]] = set()
    pending = [(resolver, schema)]
    while pending:
        current_resolver, current = pending.pop()
        for keyword in ("allOf", "oneOf", "anyOf"):
            branches = current.get(keyword)
            if not isinstance(branches, list):
                continue
            is_alternative = keyword != "allOf"
            for branch in branches:
                if branch is True:
                    branch = {}
                if not isinstance(branch, dict):
                    continue
                reference = branch.get("$ref")
                if isinstance(reference, str):
                    key = (resolve_reference_uri(current_resolver.base_uri, reference), is_alternative)
                    if key in seen:
                        continue
                    seen.add(key)
                try:
                    resolved = maybe_resolve_with_resolver(branch, current_resolver)
                except (RefResolutionError, InvalidSchema):
                    # Nothing rules out a field of a branch that cannot be read
                    resolved = current_resolver, {}
                pending.append(resolved)
                if is_alternative and _may_be_object(resolved[1]):
                    yield resolved
