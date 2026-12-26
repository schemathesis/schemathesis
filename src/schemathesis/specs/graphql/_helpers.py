from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar

import graphql

from schemathesis.config._dictionaries import WILDCARD

NodeT = TypeVar("NodeT", bound=graphql.Node)
# Called with a scalar's name, its value and the path to it from the argument, where `*` stands for a list item.
# Returns the new value, or `None` to keep the old one.
ReplaceScalar = Callable[[str, graphql.ValueNode, tuple[str, ...]], graphql.ValueNode | None]


@dataclass(slots=True)
class SelectedField:
    """A field an operation selects, with the type it belongs to and the path to it from the operation root."""

    parent_type: graphql.GraphQLObjectType
    node: graphql.FieldNode
    definition: graphql.GraphQLField
    path: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.node.name.value


ReplacerFor = Callable[[SelectedField], ReplaceScalar]


def replace_node(node: NodeT, **changes: Any) -> NodeT:
    """Copy of an AST node with some fields replaced; nodes are immutable since graphql-core 3.3."""
    return type(node)(**{**{key: getattr(node, key) for key in node.keys}, **changes})


def replace_field(
    field: graphql.FieldNode,
    arguments: list[graphql.ArgumentNode],
    selection_set: graphql.SelectionSetNode | None,
) -> graphql.FieldNode:
    """The field with new arguments and selection set, or the same node when nothing changed."""
    if selection_set is field.selection_set and all(
        new is old for new, old in zip(arguments, field.arguments or (), strict=True)
    ):
        return field
    return replace_node(field, arguments=tuple(arguments), selection_set=selection_set)


def replace_selections(
    selection_set: graphql.SelectionSetNode, selections: list[graphql.SelectionNode]
) -> graphql.SelectionSetNode:
    """The selection set with new selections, or the same node when nothing changed."""
    if len(selections) == len(selection_set.selections) and all(
        new is old for new, old in zip(selections, selection_set.selections, strict=True)
    ):
        return selection_set
    return replace_node(selection_set, selections=tuple(selections))


def iter_fields(
    selection_set: graphql.SelectionSetNode, parent_type: graphql.GraphQLObjectType
) -> Iterator[tuple[int, graphql.FieldNode, graphql.GraphQLField]]:
    """Selected fields of `parent_type` with their positions.

    Skips inline fragments and meta-fields such as `__typename`, which are absent from the type's fields.
    """
    for index, selection in enumerate(selection_set.selections):
        if isinstance(selection, graphql.FieldNode):
            field = parent_type.fields.get(selection.name.value)
            if field is not None:
                yield index, selection, field


def replace_argument_scalars(
    operation_node: graphql.OperationDefinitionNode, client_schema: graphql.GraphQLSchema, replacer_for: ReplacerFor
) -> graphql.OperationDefinitionNode:
    """Replace scalars in the arguments of every selected field, or return the same node when nothing changed.

    Arguments inside inline fragments (interface/union selections) are left alone.
    """
    root = _root_type_for(client_schema, operation_node.operation)
    if root is None:
        return operation_node
    selection_set = _replace_in_selections(operation_node.selection_set, root, replacer_for, ())
    if selection_set is operation_node.selection_set:
        return operation_node
    return replace_node(operation_node, selection_set=selection_set)


def _replace_in_selections(
    selection_set: graphql.SelectionSetNode | None,
    parent_type: graphql.GraphQLObjectType,
    replacer_for: ReplacerFor,
    path: tuple[str, ...],
) -> graphql.SelectionSetNode | None:
    if selection_set is None:
        return None
    selections = list(selection_set.selections)
    for index, selection, field_def in iter_fields(selection_set, parent_type):
        field_path = (*path, selection.name.value)
        replace = replacer_for(SelectedField(parent_type, selection, field_def, field_path))
        arguments = list(selection.arguments or ())
        for position, argument in enumerate(arguments):
            definition = field_def.args.get(argument.name.value)
            if definition is None:
                continue
            value = _replace_scalars(argument.value, definition.type, (argument.name.value,), replace)
            if value is not None:
                arguments[position] = replace_node(argument, value=value)
        nested = selection.selection_set
        returned = _unwrap(field_def.type)
        if isinstance(returned, graphql.GraphQLObjectType):
            nested = _replace_in_selections(nested, returned, replacer_for, field_path)
        selections[index] = replace_field(selection, arguments, nested)
    return replace_selections(selection_set, selections)


def _replace_scalars(
    value: graphql.ValueNode, value_type: graphql.GraphQLType, path: tuple[str, ...], replace: ReplaceScalar
) -> graphql.ValueNode | None:
    inner = unwrap_non_null(value_type)
    if isinstance(inner, graphql.GraphQLScalarType):
        return replace(inner.name, value, path)
    is_replaced = False
    if isinstance(inner, graphql.GraphQLList) and isinstance(value, graphql.ListValueNode):
        values = list(value.values)
        item_path = (*path, WILDCARD)
        for index, item in enumerate(value.values):
            new = _replace_scalars(item, inner.of_type, item_path, replace)
            if new is not None:
                values[index] = new
                is_replaced = True
        if is_replaced:
            return graphql.ListValueNode(values=tuple(values))
    elif isinstance(inner, graphql.GraphQLInputObjectType) and isinstance(value, graphql.ObjectValueNode):
        fields = list(value.fields)
        for index, field in enumerate(value.fields):
            definition = inner.fields.get(field.name.value)
            if definition is None:
                continue
            new = _replace_scalars(field.value, definition.type, (*path, field.name.value), replace)
            if new is not None:
                fields[index] = graphql.ObjectFieldNode(name=field.name, value=new)
                is_replaced = True
        if is_replaced:
            return graphql.ObjectValueNode(fields=tuple(fields))
    return None


def without_list_items(path: tuple[str, ...]) -> tuple[str, ...]:
    """The path by names only, so all items of one list share it."""
    return tuple(name for name in path if name != WILDCARD)


def unwrap_non_null(type_: graphql.GraphQLType) -> graphql.GraphQLType:
    while isinstance(type_, graphql.GraphQLNonNull):
        type_ = type_.of_type
    return type_


def _unwrap(t: graphql.GraphQLType) -> graphql.GraphQLNamedType:
    while isinstance(t, (graphql.GraphQLNonNull, graphql.GraphQLList)):
        t = t.of_type
    assert isinstance(t, graphql.GraphQLNamedType)
    return t


def relay_node_type(type_: graphql.GraphQLNamedType) -> graphql.GraphQLObjectType | None:
    """Return the node type of a Relay connection (`edges { node }`), or None if not a connection."""
    if not isinstance(type_, graphql.GraphQLObjectType):
        return None
    edges = type_.fields.get("edges")
    if edges is None:
        return None
    edge = _unwrap(edges.type)
    if not isinstance(edge, graphql.GraphQLObjectType) or "node" not in edge.fields:
        return None
    node = _unwrap(edge.fields["node"].type)
    return node if isinstance(node, graphql.GraphQLObjectType) else None


def record_type_and_path(type_: graphql.GraphQLNamedType) -> tuple[graphql.GraphQLNamedType, tuple[str, ...]]:
    """The record type an operation returns and the selection path leading to it from the operation field.

    Relay connections reach their node through `edges { node }`; a mutation payload without an `id` of its own
    reaches the record through its single field typed as an object with an id.
    """
    node = relay_node_type(type_)
    if node is not None:
        return node, ("edges", "node")
    if isinstance(type_, graphql.GraphQLObjectType) and "id" not in type_.fields:
        records = [
            (name, field_type)
            for name, field in type_.fields.items()
            if isinstance(field_type := _unwrap(field.type), graphql.GraphQLObjectType) and "id" in field_type.fields
        ]
        if len(records) == 1:
            name, record = records[0]
            return record, (name,)
    return type_, ()


def _root_type_for(schema: graphql.GraphQLSchema, operation: graphql.OperationType) -> graphql.GraphQLObjectType | None:
    if operation == graphql.OperationType.QUERY:
        return schema.query_type
    if operation == graphql.OperationType.MUTATION:
        return schema.mutation_type
    return None
