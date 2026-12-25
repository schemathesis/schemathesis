"""In-place substitution of captured pool values into argument literals."""

from __future__ import annotations

import math
from collections.abc import Callable
from random import Random
from typing import TYPE_CHECKING, Final

import graphql

from schemathesis.core.text import to_pascal_case, to_snake_case
from schemathesis.core.transforms import format_body_path
from schemathesis.python._constants.pool import ConstantDraw, ConstantType, ConstantValue, Origin
from schemathesis.specs.graphql._helpers import (
    ReplaceScalar,
    SelectedField,
    _unwrap,
    replace_argument_scalars,
    resource_type,
    without_list_items,
)
from schemathesis.specs.graphql.handles import HANDLE_SCALARS, Handle, SchemaIndex
from schemathesis.specs.graphql.inference import (
    CLEANUP_PREFIXES,
    OperationRole,
    RootType,
    classify_operation,
    entity_candidates,
)

if TYPE_CHECKING:
    from schemathesis.python._constants.pool import ConstantsPool
    from schemathesis.specs.graphql.extra_data_source import GraphQLResourcePool

# Chance that captured values replace matching argument literals; the rest leaves room for fresh values.
SUBSTITUTION_PROBABILITY: Final = 0.7

# Per-argument chance that a collected constant replaces a scalar literal, as in the Open API overlay.
CONSTANTS_SUBSTITUTION_PROBABILITY: Final = 0.15

# GraphQL scalar name -> constant pool types eligible to fill it. Follows GraphQL literal
# coercion: an `Int` literal is a valid `Float`, and `ID` accepts string or integer literals.
_SCALAR_CONSTANT_TYPES: Final[dict[str, tuple[ConstantType, ...]]] = {
    "String": ("string",),
    "Int": ("integer",),
    "Float": ("float", "integer"),
    "ID": ("string", "integer"),
}


def fits_graphql_int(value: ConstantValue) -> bool:
    # `Int` is a signed 32-bit integer; a wider collected literal is invalid and the server rejects it.
    return isinstance(value, int) and graphql.GRAPHQL_MIN_INT <= value <= graphql.GRAPHQL_MAX_INT


def fits_graphql_float(value: ConstantValue) -> bool:
    # A collected integer can exceed the float range; only a finite float is a valid `Float` literal.
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


# Returns a substitution value for the given handle, or None to keep the original.
ValueProvider = Callable[[Handle, Random], str | None]


def substitute_pool_values(
    *,
    operation_node: graphql.OperationDefinitionNode,
    client_schema: graphql.GraphQLSchema,
    pool: GraphQLResourcePool,
    random: Random,
    schema_index: SchemaIndex | None = None,
) -> graphql.OperationDefinitionNode:
    """Replace matching argument literals with captured pool values."""

    def provider(handle: Handle, random: Random) -> str | None:
        return pool.draw(handle=handle, random=random)

    return _substitute(operation_node, client_schema, provider, random, schema_index)


def substitute_bundle_values(
    *,
    operation_node: graphql.OperationDefinitionNode,
    client_schema: graphql.GraphQLSchema,
    bundle_values: dict[Handle, str],
    random: Random,
    exploration_rate: float = 0.0,
    schema_index: SchemaIndex | None = None,
    sent: set[Handle],
) -> graphql.OperationDefinitionNode:
    """Replace handle-typed argument literals with values from `bundle_values`.

    `exploration_rate` is the per-argument chance to keep the generated value, reaching bugs behind unknown ids;
    `sent` collects the handles whose values the result contains.
    """

    def provider(handle: Handle, random: Random) -> str | None:
        if exploration_rate > 0.0 and random.random() < exploration_rate:
            return None
        value = bundle_values.get(handle)
        if value is not None:
            sent.add(handle)
        return value

    return _substitute(operation_node, client_schema, provider, random, schema_index)


def replace_string_literals(query: str, old: str, new: str) -> str:
    """Replace every string literal `old` in `query` with `new`."""

    class Replace(graphql.Visitor):
        def enter_string_value(self, node: graphql.StringValueNode, *_: object) -> graphql.StringValueNode | None:
            return graphql.StringValueNode(value=new) if node.value == old else None

    return graphql.print_ast(graphql.visit(graphql.parse(query), Replace()))


def substitute_constants(
    *,
    operation_node: graphql.OperationDefinitionNode,
    client_schema: graphql.GraphQLSchema,
    pool: ConstantsPool,
    random: Random,
    probability: float = CONSTANTS_SUBSTITUTION_PROBABILITY,
    skip: frozenset[tuple[str, ...]] = frozenset(),
) -> tuple[graphql.OperationDefinitionNode, list[ConstantDraw]]:
    """Replace scalar argument literals with type-compatible constants from the SUT source; return the draws too.

    Matching goes by scalar type, so it reaches free-form arguments the resource pool leaves alone.
    """
    draws: list[ConstantDraw] = []

    def replacer_for(field: SelectedField) -> ReplaceScalar:
        def replace(scalar_name: str, _value: graphql.ValueNode, path: tuple[str, ...]) -> graphql.ValueNode | None:
            body_path = (*field.path, *without_list_items(path))
            # A dictionary binding already filled this argument; a collected constant must not undo it.
            if body_path in skip:
                return None
            return _scalar_constant_node(scalar_name, body_path, pool, random, probability, draws)

        return replace

    return replace_argument_scalars(operation_node, client_schema, replacer_for), draws


def _scalar_constant_node(
    scalar_name: str,
    path: tuple[str, ...],
    pool: ConstantsPool,
    random: Random,
    probability: float,
    draws: list[ConstantDraw],
) -> graphql.ValueNode | None:
    types = _SCALAR_CONSTANT_TYPES.get(scalar_name)
    if types is None:
        return None
    if not any(pool.has_values_for(type_) for type_ in types):
        return None
    # Gate before materialising the candidate list; most draws skip at this probability.
    if random.random() >= probability:
        return None
    candidates: list[tuple[ConstantValue, Origin | None]] = []
    for type_ in types:
        for entry in pool.entries_for(type_):
            if scalar_name == "Int" and not fits_graphql_int(entry.value):
                continue
            if scalar_name == "Float" and not fits_graphql_float(entry.value):
                continue
            candidates.append((entry.value, entry.origins[0] if entry.origins else None))
    if not candidates:
        return None
    chosen, origin = random.choice(candidates)
    draws.append(
        ConstantDraw(
            location="body",
            parameter_name=path[-1],
            value=chosen,
            origin=origin,
            body_path=format_body_path(path),
        )
    )
    return scalar_value_node(scalar_name, chosen)


def scalar_value_node(scalar_name: str, value: ConstantValue) -> graphql.ValueNode:
    if scalar_name == "Int":
        return graphql.IntValueNode(value=str(value))
    if scalar_name == "Float":
        return graphql.FloatValueNode(value=str(float(value)))
    # `String` and `ID` both render as string literals; `ID` also accepts integer constants.
    return graphql.StringValueNode(value=value if isinstance(value, str) else str(value))


def _substitute(
    operation_node: graphql.OperationDefinitionNode,
    client_schema: graphql.GraphQLSchema,
    provider: ValueProvider,
    random: Random,
    index: SchemaIndex | None,
) -> graphql.OperationDefinitionNode:
    def replacer_for(field: SelectedField) -> ReplaceScalar:
        owner = _owner_of(operation_node, field, index)

        def replace(scalar_name: str, _value: graphql.ValueNode, path: tuple[str, ...]) -> graphql.ValueNode | None:
            handle = _handle_at(scalar_name, path, owner, index)
            candidate = None if handle is None else provider(handle, random)
            return None if candidate is None else graphql.StringValueNode(value=candidate)

        return replace

    return replace_argument_scalars(operation_node, client_schema, replacer_for)


def _owner_of(
    operation_node: graphql.OperationDefinitionNode, field: SelectedField, index: SchemaIndex | None
) -> str | None:
    is_mutation = operation_node.operation == graphql.OperationType.MUTATION and len(field.path) == 1
    return argument_owner(field.name, field.definition, is_mutation=is_mutation, index=index)


def _handle_at(scalar_name: str, path: tuple[str, ...], owner: str | None, index: SchemaIndex | None) -> Handle | None:
    names = without_list_items(path)
    # Only a field's own arguments refer to the type it returns, not the fields of an input object.
    return candidate_handle(
        scalar_name=scalar_name,
        argument_name=names[-1],
        enclosing_field_type=owner if len(names) == 1 else None,
        index=index,
    )


def _strip_id_suffix(name: str) -> str | None:
    # `userId`/`userIds`/`userID`/`userIDs`/`user_id`/`user_ids` -> `user`; bare or non-id names -> None.
    for suffix in ("_ids", "_id"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    for suffix in ("IDs", "Ids", "ID", "Id"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return None


# Identifier-bearing suffixes a non-id handle field may have (precision gate).
IDENTIFIER_SUFFIXES: Final = ("Id", "Uuid", "Guid", "Path", "Slug", "Key", "Code", "Ref", "Name", "Arn")
# Free-text fields are never eligible handles even with an identifier suffix.
FREE_TEXT_FIELDS: Final = frozenset({"description", "comment", "body", "content", "text", "message", "summary", "note"})
# Leading role qualifiers stripped before naming the candidate type (`targetProject` -> `Project`).
ROLE_PREFIXES: Final = ("target", "source", "new", "old", "parent", "child")
# Bare argument names identifying a record by a non-id field of the return type (`product(slug:): Product`);
# `name` is left out for precision.
BARE_IDENTIFIER_NAMES: Final = frozenset(
    {"slug", "sku", "code", "key", "token", "uuid", "guid", "arn", "handle", "externalreference"}
)


def argument_owner(
    field_name: str, field_def: graphql.GraphQLField, *, is_mutation: bool, index: SchemaIndex | None
) -> str | None:
    """Name the object type that a root field's bare identifier arguments refer to."""
    deleted = _deleted_entities(field_name) if is_mutation else ()
    owner = _record_owner(_unwrap(field_def.type), deleted, index)
    return _resource_named_by(owner, index)


def _deleted_entities(field_name: str) -> tuple[str, ...]:
    if classify_operation(field_name=field_name, root_type=RootType.MUTATION) != OperationRole.CLEANUP:
        return ()
    return entity_candidates(field_name, prefixes=CLEANUP_PREFIXES)


def _record_owner(
    return_type: graphql.GraphQLNamedType, deleted: tuple[str, ...], index: SchemaIndex | None
) -> str | None:
    record_type, record_path = resource_type(return_type)
    if record_path and deleted and record_type.name not in deleted:
        # A delete payload's related record (`deleteComment { post }`) is not the record being deleted.
        record_type = return_type
    if isinstance(record_type, graphql.GraphQLObjectType) and "id" in record_type.fields:
        return record_type.name
    # Cleanup mutations typically return `Boolean` or a payload without the record (`deleteBook` -> `Book`).
    known = _first_known_entity(deleted, index)
    if known is not None:
        return known
    return record_type.name if isinstance(record_type, graphql.GraphQLObjectType) else None


def _first_known_entity(entities: tuple[str, ...], index: SchemaIndex | None) -> str | None:
    for entity in entities:
        if index is None or index.has_object_type(entity):
            return entity
    return None


def _resource_named_by(owner: str | None, index: SchemaIndex | None) -> str | None:
    # A mutation result envelope represents the resource it refers to (`DeleteNote` -> `Note`).
    if owner is None or index is None:
        return owner
    return index.envelope_resource(owner) or owner


def argument_handles(field: graphql.GraphQLField, owner: str | None, index: SchemaIndex) -> dict[str, Handle]:
    """Arguments of `field` that take an identifier, with the producer handle each is filled from."""
    handles = {}
    for name, argument in field.args.items():
        handle = candidate_handle(
            scalar_name=_unwrap(argument.type).name, argument_name=name, enclosing_field_type=owner, index=index
        )
        if handle is not None:
            handles[name] = handle
    return handles


def candidate_handle(
    *,
    scalar_name: str,
    argument_name: str,
    enclosing_field_type: str | None,
    index: SchemaIndex | None = None,
) -> Handle | None:
    """Resolve a scalar argument to the producer handle it should be filled from.

    Priority: a `<Type>ID` scalar, an `<entity>Id` argument of an `ID` scalar, then a bare `id` naming the
    enclosing field's type.
    """
    if scalar_name != "ID":
        stripped = _strip_id_suffix(scalar_name)
        if stripped is not None:
            return Handle(stripped, "id")
    else:
        stripped = _strip_id_suffix(argument_name)
        if stripped is not None:
            return Handle(stripped[:1].upper() + stripped[1:], "id")
        if argument_name in ("id", "ids") and enclosing_field_type is not None:
            return Handle(enclosing_field_type, "id")
    if index is None or scalar_name not in HANDLE_SCALARS:
        return None
    if enclosing_field_type is not None and argument_name.lower() in BARE_IDENTIFIER_NAMES:
        bare = _bare_field_handle(argument_name, enclosing_field_type, index)
        if bare is not None:
            return bare
    return _lexical_handle(argument_name, index)


def _bare_field_handle(argument_name: str, enclosing_field_type: str, index: SchemaIndex) -> Handle | None:
    return _best_ranked_handle(enclosing_field_type, argument_name.lower(), index)


def _lexical_handle(argument_name: str, index: SchemaIndex) -> Handle | None:
    tokens = [token for token in to_snake_case(argument_name).split("_") if token]
    if tokens and tokens[0] in ROLE_PREFIXES:
        tokens = tokens[1:]
    if len(tokens) < 2:
        return None
    type_name = to_pascal_case(tokens[0])
    if not index.has_object_type(type_name):
        return None
    return _best_ranked_handle(type_name, "".join(tokens[1:]).lower(), index)


def _best_ranked_handle(type_name: str, cue: str, index: SchemaIndex) -> Handle | None:
    ranked = [
        (rank, len(field), field)
        for field in index.leaf_string_id_fields(type_name)
        if (rank := _field_rank(field, cue)) is not None
    ]
    return Handle(type_name, min(ranked)[2]) if ranked else None


def _field_rank(field: str, cue: str) -> int | None:
    """Precision-gated rank of a candidate field against the cue; lower is better, None means ineligible."""
    lower = field.lower()
    if lower in FREE_TEXT_FIELDS:
        return None
    has_identifier_suffix = any(field.endswith(suffix) for suffix in IDENTIFIER_SUFFIXES)
    if lower == cue:
        return 0
    if not has_identifier_suffix:
        return None
    for suffix in IDENTIFIER_SUFFIXES:
        if field.endswith(suffix) and suffix.lower() == cue:
            return 1
    if cue.endswith(lower):
        return 2
    return None


def operation_pool_values(
    operation_node: graphql.OperationDefinitionNode,
    client_schema: graphql.GraphQLSchema,
    index: SchemaIndex,
) -> list[tuple[Handle, str]]:
    """`(handle, value)` tuples for id-typed scalar literals in an operation's arguments."""
    values: list[tuple[Handle, str]] = []

    def replacer_for(field: SelectedField) -> ReplaceScalar:
        owner = _owner_of(operation_node, field, index)

        def collect(scalar_name: str, value: graphql.ValueNode, path: tuple[str, ...]) -> None:
            if isinstance(value, graphql.StringValueNode):
                handle = _handle_at(scalar_name, path, owner, None)
                if handle is not None:
                    values.append((handle, value.value))

        return collect

    replace_argument_scalars(operation_node, client_schema, replacer_for)
    return values
