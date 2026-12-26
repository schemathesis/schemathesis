from __future__ import annotations

from typing import TYPE_CHECKING

import graphql

from schemathesis.specs.graphql._helpers import _unwrap, record_type_and_path
from schemathesis.specs.graphql.bundles import object_types_with_id_field
from schemathesis.specs.graphql.handles import Handle, SchemaIndex
from schemathesis.specs.graphql.substitution import argument_handles

if TYPE_CHECKING:
    from collections.abc import Iterator


def discover_handles(schema: graphql.GraphQLSchema, index: SchemaIndex) -> set[Handle]:
    """Active producer-consumer handles: all id handles plus wanted, producible, seedable non-id handles."""
    id_handles = {
        Handle(name, "id") for name in object_types_with_id_field(schema) if index.envelope_resource(name) is None
    }

    wanted: set[Handle] = set()
    for field_def, enclosing in _root_fields(schema):
        for handle in argument_handles(field_def, enclosing, index).values():
            if handle.field_name != "id":
                wanted.add(handle)

    survivors: set[Handle] = set()
    for handle in wanted:
        producers = [field_def for field_def, _ in _root_fields(schema) if _returns_type(field_def, handle.type_name)]
        if not producers:
            continue
        if any(not _requires_handle(producer, handle, index) for producer in producers):
            survivors.add(handle)

    return id_handles | survivors


def _root_fields(schema: graphql.GraphQLSchema) -> Iterator[tuple[graphql.GraphQLField, str | None]]:
    for root in (schema.query_type, schema.mutation_type):
        if root is None:
            continue
        for field_def in root.fields.values():
            yield field_def, _return_object_name(field_def)


def _return_object_name(field_def: graphql.GraphQLField) -> str | None:
    return_type, _ = record_type_and_path(_unwrap(field_def.type))
    return return_type.name if isinstance(return_type, graphql.GraphQLObjectType) else None


def _returns_type(field_def: graphql.GraphQLField, type_name: str) -> bool:
    return _return_object_name(field_def) == type_name


def _requires_handle(field_def: graphql.GraphQLField, handle: Handle, index: SchemaIndex) -> bool:
    # A producer requires the handle when an argument resolves to it, or is named exactly like the handle
    # field (a bare field name, e.g. `project(fullPath:): Project`, that cannot seed itself).
    return (
        handle.field_name in field_def.args or handle in argument_handles(field_def, handle.type_name, index).values()
    )
