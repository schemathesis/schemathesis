"""Deterministic coverage cases for GraphQL operations."""

from __future__ import annotations

import itertools
from collections import deque
from collections.abc import Hashable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import graphql

from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.timing import Instant
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import CoverageScenario, PhaseInfo, uniform_metadata
from schemathesis.specs.graphql.scalars import UnknownScalar, scalar_strategies

if TYPE_CHECKING:
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.graphql.schemas import GraphQLOperationDefinition

BUILTIN_SCALAR_VALUES: dict[str, object] = {"Int": 0, "Float": 0.0, "String": "", "ID": "1", "Boolean": True}

InputPath = tuple[graphql.GraphQLInputObjectType, ...]
ValuePath = tuple[str | int, ...]
# Fields with their arguments, and type names of inline fragments, from the operation field to a selected field
SelectionPath = tuple[tuple[str, list[graphql.ArgumentNode]] | str, ...]
# Nesting levels of input fields and selected fields that cases reach
MAX_DEPTH = 3
# Name, type and whether the argument or input field is required
FieldSpec = tuple[str, graphql.GraphQLInputType, bool]

# Literals that input coercion rejects for each built-in scalar; `1` for `Float` and `ID`, or `"a"` for `ID`, coerce
INCORRECT_LITERALS: dict[str, tuple[graphql.ValueNode, ...]] = {
    "Int": (
        graphql.StringValueNode(value="a"),
        graphql.BooleanValueNode(value=True),
        graphql.FloatValueNode(value="1.5"),
    ),
    "Float": (graphql.StringValueNode(value="a"), graphql.BooleanValueNode(value=True)),
    "String": (graphql.IntValueNode(value="1"), graphql.BooleanValueNode(value=True)),
    "ID": (graphql.BooleanValueNode(value=True), graphql.FloatValueNode(value="1.5")),
    "Boolean": (graphql.IntValueNode(value="1"), graphql.StringValueNode(value="a")),
}
INT_ABOVE_MAXIMUM = graphql.IntValueNode(value=str(graphql.GRAPHQL_MAX_INT + 1))
INT_BELOW_MINIMUM = graphql.IntValueNode(value=str(graphql.GRAPHQL_MIN_INT - 1))
INT_MAXIMUM = graphql.IntValueNode(value=str(graphql.GRAPHQL_MAX_INT))
INT_MINIMUM = graphql.IntValueNode(value=str(graphql.GRAPHQL_MIN_INT))
# Custom scalars take the scenario of their literal kind
LITERAL_SCENARIOS: dict[type[graphql.ValueNode], CoverageScenario] = {
    graphql.IntValueNode: CoverageScenario.VALID_NUMBER,
    graphql.FloatValueNode: CoverageScenario.VALID_NUMBER,
    graphql.StringValueNode: CoverageScenario.VALID_STRING,
    graphql.EnumValueNode: CoverageScenario.VALID_STRING,
    graphql.BooleanValueNode: CoverageScenario.VALID_BOOLEAN,
    graphql.ListValueNode: CoverageScenario.VALID_ARRAY,
    graphql.ObjectValueNode: CoverageScenario.VALID_OBJECT,
    graphql.NullValueNode: CoverageScenario.NULL_VALUE,
}


class ScalarLiterals:
    """One literal per scalar for the whole operation, so every case agrees on it."""

    __slots__ = ("cache",)

    def __init__(self) -> None:
        self.cache: dict[str, graphql.ValueNode] = {}

    def get(self, type_: graphql.GraphQLScalarType) -> graphql.ValueNode:
        name = type_.name
        node: graphql.ValueNode | None
        if name in self.cache:
            return self.cache[name]
        if name in BUILTIN_SCALAR_VALUES:
            node = graphql.ast_from_value(BUILTIN_SCALAR_VALUES[name], type_)
        else:
            strategy = scalar_strategies().get(name)
            if strategy is None:
                raise UnknownScalar(name)
            from schemathesis.generation.hypothesis.examples import generate_one

            node = generate_one(strategy)
        assert node is not None
        self.cache[name] = node
        return node


def iter_coverage_cases(
    operation: APIOperation, schema: graphql.GraphQLSchema, modes: list[GenerationMode], shared: set[Hashable]
) -> Iterator[Case]:
    """Coverage cases for one operation; `shared` holds cases other operations already sent."""
    definition = cast("GraphQLOperationDefinition", operation.definition)
    field = definition.raw
    scalars = ScalarLiterals()
    instant = Instant()
    try:
        defaults = arguments_with_value(field, (), None, scalars)
    except UnknownScalar:
        if GenerationMode.NEGATIVE in modes:
            yield from _iter_unfilled_argument_cases(operation, definition, schema, scalars)
        raise
    if defaults is None:
        return
    coordinate = root_coordinate(definition, schema)
    selection = default_selection(field.type)
    default_body = render(definition, defaults, selection)
    # Earlier scenarios are more specific, so the first case with a given body keeps its label
    seen = {default_body}
    if GenerationMode.POSITIVE in modes:
        yield _make_case(
            operation,
            body=default_body,
            mode=GenerationMode.POSITIVE,
            scenario=CoverageScenario.DEFAULT_POSITIVE_TEST,
            description="Default positive test case",
            location=coordinate,
            parameter=None,
            generation_time=instant.elapsed,
        )
    for mode, values in ((GenerationMode.POSITIVE, positive_values), (GenerationMode.NEGATIVE, negative_values)):
        if mode not in modes:
            continue
        for element in iter_input_elements(field, coordinate):
            for scenario, description, path, value in values(element, scalars):
                key = _shared_key(element, value) if mode == GenerationMode.NEGATIVE else None
                if key in shared:
                    continue
                instant = Instant()
                try:
                    arguments = arguments_with_value(field, path, value, scalars)
                except UnknownScalar:
                    # Only required arguments of the operation field must have a known scalar
                    continue
                if arguments is None:
                    continue
                body = render(definition, arguments, selection)
                if body in seen:
                    continue
                seen.add(body)
                if key is not None:
                    shared.add(key)
                yield _make_case(
                    operation,
                    body=body,
                    mode=mode,
                    scenario=scenario,
                    description=description,
                    location=element.location,
                    parameter=element.parameter,
                    generation_time=instant.elapsed,
                )
    if GenerationMode.POSITIVE in modes and selection is not None:
        instant = Instant()
        for location, added in iter_field_selections(field.type, schema, scalars):
            # A nested field resolves the same way whichever operation reaches it
            if ("select", location) in shared:
                continue
            shared.add(("select", location))
            yield _make_case(
                operation,
                body=render(definition, defaults, graphql.SelectionSetNode(selections=(*selection.selections, added))),
                mode=GenerationMode.POSITIVE,
                scenario=CoverageScenario.FIELD_SELECTION,
                description=f"Select `{location}`",
                location=location,
                parameter=None,
                generation_time=instant.elapsed,
            )
            instant = Instant()
    if GenerationMode.NEGATIVE in modes:
        instant = Instant()
        name = unused_name(field.args)
        yield _make_case(
            operation,
            body=render(definition, [*defaults, _argument_node(name, graphql.IntValueNode(value="0"))], selection),
            mode=GenerationMode.NEGATIVE,
            scenario=CoverageScenario.UNKNOWN_ARGUMENT,
            description=f"Unknown argument `{name}`",
            location=coordinate,
            parameter=name,
            generation_time=instant.elapsed,
        )


def _iter_unfilled_argument_cases(
    operation: APIOperation,
    definition: GraphQLOperationDefinition,
    schema: graphql.GraphQLSchema,
    scalars: ScalarLiterals,
) -> Iterator[Case]:
    """Required arguments with an unknown scalar have no valid value, yet leaving them out or replacing them fails."""
    field = definition.raw
    known: dict[str, graphql.ValueNode] = {}
    unfilled: set[str] = set()
    for name, argument in field.args.items():
        if graphql.is_required_argument(argument):
            try:
                node = fixed_value(argument.type, (), scalars)
            except UnknownScalar:
                unfilled.add(name)
                continue
            if node is None:
                return
            known[name] = node
    coordinate = root_coordinate(definition, schema)
    selection = default_selection(field.type)
    seen = set()
    for element in iter_input_elements(field, coordinate):
        name = str(element.path[0])
        if name not in unfilled:
            continue
        for scenario, description, path, value in negative_values(element, scalars):
            # Values inside the argument need the unknown scalar filled
            if len(path) != 1:
                continue
            instant = Instant()
            values: dict[str, graphql.ValueNode | None] = {**known, name: value}
            arguments = [_argument_node(other, node) for other in field.args if (node := values.get(other)) is not None]
            body = render(definition, arguments, selection)
            if body in seen:
                continue
            seen.add(body)
            yield _make_case(
                operation,
                body=body,
                mode=GenerationMode.NEGATIVE,
                scenario=scenario,
                description=description,
                location=element.location,
                parameter=element.parameter,
                generation_time=instant.elapsed,
            )


def _shared_key(element: InputElement, value: graphql.ValueNode | None) -> Hashable:
    """The same invalid value in an input field fails validation in every operation, so it needs one case.

    Locations of arguments name their operation, so only input fields of shared types match across operations.
    """
    # List items share their field's location, so the trailing item indices tell them apart
    items = len(element.path) - len(
        tuple(itertools.dropwhile(lambda part: isinstance(part, int), reversed(element.path)))
    )
    printed = None if value is None else graphql.print_ast(value)
    return (element.location, items, printed)


@dataclass(slots=True)
class InputElement:
    """An argument, input field or list item that a case changes."""

    path: ValuePath
    location: str
    type_: graphql.GraphQLInputType
    required: bool
    one_of_parent: bool

    @property
    def parameter(self) -> str:
        return ".".join(map(str, self.path))


def iter_input_elements(field: graphql.GraphQLField, coordinate: str) -> Iterator[InputElement]:
    """Arguments, the input fields reached through them and list items, depth first.

    Each input object's fields are walked once per argument, so filters that link to each other stay finite.
    """
    for name, argument in field.args.items():
        yield from _walk(
            argument.type, (name,), f"{coordinate}({name}:)", graphql.is_required_argument(argument), False, (), set()
        )


def _walk(
    type_: graphql.GraphQLInputType,
    path: ValuePath,
    location: str,
    required: bool,
    one_of_parent: bool,
    types: InputPath,
    expanded: set[graphql.GraphQLInputObjectType],
) -> Iterator[InputElement]:
    nullable = graphql.get_nullable_type(type_)
    if nullable in types:
        # Visited already on this path
        return
    yield InputElement(path=path, location=location, type_=type_, required=required, one_of_parent=one_of_parent)
    if isinstance(nullable, graphql.GraphQLList):
        yield from _walk(nullable.of_type, (*path, 0), location, False, False, types, expanded)
    elif (
        isinstance(nullable, graphql.GraphQLInputObjectType) and nullable not in expanded and len(types) < MAX_DEPTH - 1
    ):
        expanded.add(nullable)
        is_one_of = getattr(nullable, "is_one_of", False)
        for name, input_field in nullable.fields.items():
            yield from _walk(
                input_field.type,
                (*path, name),
                f"{nullable.name}.{name}",
                graphql.is_required_input_field(input_field),
                is_one_of,
                (*types, nullable),
                expanded,
            )


def positive_values(
    element: InputElement, scalars: ScalarLiterals
) -> Iterator[tuple[CoverageScenario, str, ValuePath, graphql.ValueNode | None]]:
    """Scenario, description, and the valid value to put at a path."""
    path = element.path
    parameter = element.parameter
    type_ = element.type_
    # `@oneOf` fields reject `null`
    if not isinstance(type_, graphql.GraphQLNonNull) and not element.one_of_parent:
        yield CoverageScenario.NULL_VALUE, f"Explicit null for `{parameter}`", path, graphql.NullValueNode()
    try:
        value = fixed_value(type_, (), scalars)
    except UnknownScalar:
        return
    if value is None:
        return
    valid = f"Valid value for `{parameter}`"
    nullable = graphql.get_nullable_type(type_)
    if isinstance(nullable, graphql.GraphQLList):
        yield CoverageScenario.VALID_ARRAY, f"Empty list for `{parameter}`", path, graphql.ListValueNode(values=())
        yield CoverageScenario.VALID_ARRAY, valid, path, value
    elif isinstance(nullable, graphql.GraphQLScalarType):
        if nullable.name == "Int":
            yield CoverageScenario.MINIMUM_VALUE, f"Minimum value for `{parameter}`", path, INT_MINIMUM
            yield CoverageScenario.MAXIMUM_VALUE, f"Maximum value for `{parameter}`", path, INT_MAXIMUM
        elif nullable.name == "String":
            empty = graphql.StringValueNode(value="")
            yield CoverageScenario.MINIMUM_LENGTH_STRING, f"Empty string for `{parameter}`", path, empty
        # The `ID` literal prints as an integer
        scenario = CoverageScenario.VALID_STRING if nullable.name == "ID" else LITERAL_SCENARIOS[type(value)]
        yield scenario, valid, path, value
    elif isinstance(nullable, graphql.GraphQLEnumType):
        for name in nullable.values:
            yield CoverageScenario.ENUM_VALUE, f"Enum value for `{parameter}`", path, graphql.EnumValueNode(value=name)
    elif not getattr(nullable, "is_one_of", False):
        # Each `@oneOf` field is set alone by its own cases
        assert isinstance(nullable, graphql.GraphQLInputObjectType)
        yield CoverageScenario.OBJECT_ONLY_REQUIRED, f"Required fields of `{parameter}`", path, value
        every = _object_value(list(_valued_fields(nullable, (nullable,), scalars)))
        yield CoverageScenario.OBJECT_REQUIRED_AND_OPTIONAL, f"All fields of `{parameter}`", path, every


def negative_values(
    element: InputElement, scalars: ScalarLiterals
) -> Iterator[tuple[CoverageScenario, str, ValuePath, graphql.ValueNode | None]]:
    """Scenario, description, and the value to put at a path; `None` leaves the element at the path out."""
    path = element.path
    parameter = element.parameter
    incorrect = f"Incorrect type for `{parameter}`"
    missing_field = f"Missing required field `{parameter}`"
    if element.required:
        if len(path) == 1:
            yield CoverageScenario.MISSING_PARAMETER, f"Missing required argument `{parameter}`", path, None
        else:
            yield CoverageScenario.OBJECT_MISSING_REQUIRED_PROPERTY, missing_field, path, None
    type_ = element.type_
    if isinstance(type_, graphql.GraphQLNonNull) or element.one_of_parent:
        yield CoverageScenario.INCORRECT_TYPE, incorrect, path, graphql.NullValueNode()
    nullable = graphql.get_nullable_type(type_)
    if isinstance(nullable, graphql.GraphQLList):
        # List items get their own cases
        return
    if isinstance(nullable, graphql.GraphQLScalarType):
        # Custom scalars may accept any literal
        for literal in INCORRECT_LITERALS.get(nullable.name, ()):
            yield CoverageScenario.INCORRECT_TYPE, incorrect, path, literal
        if nullable.name == "Int":
            above, below = f"Value above maximum for `{parameter}`", f"Value below minimum for `{parameter}`"
            yield CoverageScenario.VALUE_ABOVE_MAXIMUM, above, path, INT_ABOVE_MAXIMUM
            yield CoverageScenario.VALUE_BELOW_MINIMUM, below, path, INT_BELOW_MINIMUM
    elif isinstance(nullable, graphql.GraphQLEnumType):
        yield CoverageScenario.INCORRECT_TYPE, incorrect, path, graphql.StringValueNode(value="a")
        invalid = graphql.EnumValueNode(value=unused_name(nullable.values))
        yield CoverageScenario.INVALID_ENUM_VALUE, f"Invalid enum value for `{parameter}`", path, invalid
    else:
        assert isinstance(nullable, graphql.GraphQLInputObjectType)
        unexpected = f"Unexpected field in `{parameter}`"
        yield CoverageScenario.INCORRECT_TYPE, incorrect, path, graphql.IntValueNode(value="1")
        is_one_of = getattr(nullable, "is_one_of", False)
        if is_one_of:
            yield CoverageScenario.OBJECT_MISSING_REQUIRED_PROPERTY, missing_field, path, _object_value([])
        unknown_field = (*path, unused_name(nullable.fields))
        yield CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES, unexpected, unknown_field, graphql.IntValueNode(value="0")
        if is_one_of:
            pair = list(itertools.islice(_valued_fields(nullable, (nullable,), scalars), 2))
            if len(pair) == 2:
                yield CoverageScenario.OBJECT_UNEXPECTED_PROPERTIES, unexpected, path, _object_value(pair)


def unused_name(declared: Iterable[str]) -> str:
    names = set(declared)
    candidates = itertools.chain(["invalid"], (f"invalid_{index}" for index in itertools.count(1)))
    return next(candidate for candidate in candidates if candidate not in names)


def arguments_with_value(
    field: graphql.GraphQLField, path: ValuePath, value: graphql.ValueNode | None, scalars: ScalarLiterals
) -> list[graphql.ArgumentNode] | None:
    """Required arguments with fixed values and `value` at `path`, or `None` when some value cannot be filled.

    An empty `path` gives the default arguments. A `None` value leaves the element at `path` out.
    """
    specs = [(name, argument.type, graphql.is_required_argument(argument)) for name, argument in field.args.items()]
    filled = _fill(specs, path, value, (), scalars)
    if filled is None:
        return None
    return [_argument_node(name, node) for name, node in filled]


def fixed_value(type_: graphql.GraphQLInputType, types: InputPath, scalars: ScalarLiterals) -> graphql.ValueNode | None:
    """A fixed valid value, or `None` when the type can only be filled by recursing forever."""
    if isinstance(type_, graphql.GraphQLNonNull):
        return fixed_value(type_.of_type, types, scalars)
    if isinstance(type_, graphql.GraphQLList):
        item_type = type_.of_type
        if graphql.get_named_type(item_type) in types:
            return graphql.ListValueNode(values=())
        item = fixed_value(item_type, types, scalars)
        return graphql.ListValueNode(values=() if item is None else (item,))
    if isinstance(type_, graphql.GraphQLScalarType):
        return scalars.get(type_)
    if isinstance(type_, graphql.GraphQLEnumType):
        return graphql.EnumValueNode(value=next(iter(type_.values)))
    assert isinstance(type_, graphql.GraphQLInputObjectType)
    inner_types = (*types, type_)
    # graphql-core 3.2.7+ marks `@oneOf` inputs, which take exactly one non-null field
    if getattr(type_, "is_one_of", False):
        first = next(_valued_fields(type_, inner_types, scalars), None)
        return None if first is None else _object_value([first])
    fields = _fill(_input_fields(type_), (), None, inner_types, scalars)
    return None if fields is None else _object_value(fields)


def _valued_fields(
    type_: graphql.GraphQLInputObjectType, types: InputPath, scalars: ScalarLiterals
) -> Iterator[tuple[str, graphql.ValueNode]]:
    """Fields that have a fixed value, in declaration order."""
    for name, input_field in type_.fields.items():
        if not isinstance(input_field.type, graphql.GraphQLList) and input_field.type in types:
            continue
        try:
            value = fixed_value(input_field.type, types, scalars)
        except UnknownScalar:
            # Only optional fields reach here with an unknown scalar, and they can be left out
            continue
        if value is not None:
            yield name, value


def _input_fields(type_: graphql.GraphQLInputObjectType) -> list[FieldSpec]:
    return [(name, field.type, graphql.is_required_input_field(field)) for name, field in type_.fields.items()]


def _fill(
    specs: list[FieldSpec], path: ValuePath, value: graphql.ValueNode | None, types: InputPath, scalars: ScalarLiterals
) -> list[tuple[str, graphql.ValueNode]] | None:
    """Required fields with fixed values plus `value` placed at `path`, in declaration order."""
    target = path[0] if path else None
    fields = []
    for name, type_, required in specs:
        if name == target:
            target = None
            node = _build_value(type_, path[1:], value, types, scalars)
            if node is None:
                if len(path) == 1:
                    continue
                return None
        elif required:
            named = graphql.get_nullable_type(type_)
            if not isinstance(named, graphql.GraphQLList) and named in types:
                # A cycle of required non-list fields has no finite value
                return None
            node = fixed_value(type_, types, scalars)
            if node is None:
                return None
        else:
            continue
        fields.append((name, node))
    if target is not None:
        # A name the input does not declare
        assert len(path) == 1 and value is not None
        fields.append((cast(str, target), value))
    return fields


def _build_value(
    type_: graphql.GraphQLInputType,
    path: ValuePath,
    value: graphql.ValueNode | None,
    types: InputPath,
    scalars: ScalarLiterals,
) -> graphql.ValueNode | None:
    """A fixed value of `type_` with `value` at `path`."""
    if not path:
        return value
    nullable = graphql.get_nullable_type(type_)
    if isinstance(nullable, graphql.GraphQLList):
        item = _build_value(nullable.of_type, path[1:], value, types, scalars)
        return None if item is None else graphql.ListValueNode(values=(item,))
    assert isinstance(nullable, graphql.GraphQLInputObjectType)
    # `@oneOf` fields are all optional, so the target is the only key
    fields = _fill(_input_fields(nullable), path, value, (*types, nullable), scalars)
    return None if fields is None else _object_value(fields)


def _argument_node(name: str, value: graphql.ValueNode) -> graphql.ArgumentNode:
    return graphql.ArgumentNode(name=graphql.NameNode(value=name), value=value)


def _object_value(fields: list[tuple[str, graphql.ValueNode]]) -> graphql.ObjectValueNode:
    return graphql.ObjectValueNode(
        fields=tuple(graphql.ObjectFieldNode(name=graphql.NameNode(value=name), value=value) for name, value in fields)
    )


def default_selection(type_: graphql.GraphQLOutputType) -> graphql.SelectionSetNode | None:
    """Scalar and enum fields without required arguments, or `__typename` when there are none."""
    named = graphql.get_named_type(type_)
    if graphql.is_leaf_type(named):
        return None
    names = []
    if isinstance(named, (graphql.GraphQLObjectType, graphql.GraphQLInterfaceType)):
        names = [
            name
            for name, field in named.fields.items()
            if graphql.is_leaf_type(graphql.get_named_type(field.type))
            and not any(graphql.is_required_argument(argument) for argument in field.args.values())
        ]
    return graphql.SelectionSetNode(selections=tuple(_field_node(name) for name in names or ["__typename"]))


def iter_field_selections(
    type_: graphql.GraphQLOutputType, schema: graphql.GraphQLSchema, scalars: ScalarLiterals
) -> Iterator[tuple[str, graphql.SelectionNode]]:
    """Each field reachable within a few levels, and each possible type, once, with the selection that reaches it.

    The selection extends the default one of `type_`.
    """
    root = graphql.get_named_type(type_)
    # Fields that an earlier selection already holds
    selected = {(root.name, name) for name in _selection_names(default_selection(type_))}
    expanded = {root}
    queue: deque[tuple[graphql.GraphQLNamedType, SelectionPath, int, frozenset[str]]] = deque(
        [(root, (), 1, frozenset())]
    )
    while queue:
        named, path, depth, inherited = queue.popleft()
        if isinstance(named, (graphql.GraphQLObjectType, graphql.GraphQLInterfaceType)):
            for name, field in named.fields.items():
                if name in inherited or (named.name, name) in selected:
                    continue
                try:
                    arguments = arguments_with_value(field, (), None, scalars)
                except UnknownScalar:
                    continue
                if arguments is None:
                    continue
                target = graphql.get_named_type(field.type)
                field_selection = default_selection(field.type)
                selected.add((named.name, name))
                selected.update((target.name, inner) for inner in _selection_names(field_selection))
                yield f"{named.name}.{name}", _nest(path, _field_node(name, arguments, field_selection))
                if depth < MAX_DEPTH and target not in expanded and graphql.is_composite_type(target):
                    expanded.add(target)
                    queue.append((target, (*path, (name, arguments)), depth + 1, frozenset()))
        if isinstance(named, (graphql.GraphQLInterfaceType, graphql.GraphQLUnionType)):
            # Fields the interface declares belong to the interface, and a fragment repeating one may conflict with it
            declared = frozenset(named.fields) if isinstance(named, graphql.GraphQLInterfaceType) else frozenset()
            for possible in schema.get_possible_types(named):
                if possible in expanded:
                    continue
                expanded.add(possible)
                names = [name for name in _selection_names(default_selection(possible)) if name not in declared]
                names = names or ["__typename"]
                selected.update((possible.name, name) for name in names)
                fragment = _fragment_node(
                    possible.name, graphql.SelectionSetNode(selections=tuple(_field_node(name) for name in names))
                )
                yield possible.name, _nest(path, fragment)
                queue.append((possible, (*path, possible.name), depth, declared))


def _selection_names(selection: graphql.SelectionSetNode | None) -> list[str]:
    if selection is None:
        return []
    return [cast(graphql.FieldNode, node).name.value for node in selection.selections]


def _nest(path: SelectionPath, node: graphql.SelectionNode) -> graphql.SelectionNode:
    """Wrap `node` in the fields and fragments of `path`, each holding only the next step."""
    for step in reversed(path):
        inner = graphql.SelectionSetNode(selections=(node,))
        if isinstance(step, str):
            node = _fragment_node(step, inner)
        else:
            name, arguments = step
            node = _field_node(name, arguments, inner)
    return node


def _fragment_node(type_name: str, selection: graphql.SelectionSetNode) -> graphql.InlineFragmentNode:
    return graphql.InlineFragmentNode(
        type_condition=graphql.NamedTypeNode(name=graphql.NameNode(value=type_name)),
        directives=(),
        selection_set=selection,
    )


def _field_node(
    name: str,
    arguments: list[graphql.ArgumentNode] | None = None,
    selection: graphql.SelectionSetNode | None = None,
) -> graphql.FieldNode:
    return graphql.FieldNode(
        name=graphql.NameNode(value=name),
        arguments=tuple(arguments or ()),
        directives=(),
        selection_set=selection,
    )


def render(
    definition: GraphQLOperationDefinition,
    arguments: list[graphql.ArgumentNode],
    selection: graphql.SelectionSetNode | None,
) -> str:
    field = _field_node(definition.field_name, arguments, selection)
    kind = graphql.OperationType.MUTATION if definition.is_mutation else graphql.OperationType.QUERY
    document = graphql.DocumentNode(
        definitions=(
            graphql.OperationDefinitionNode(
                operation=kind,
                variable_definitions=(),
                directives=(),
                selection_set=graphql.SelectionSetNode(selections=(field,)),
            ),
        )
    )
    return graphql.print_ast(document)


def root_coordinate(definition: GraphQLOperationDefinition, schema: graphql.GraphQLSchema) -> str:
    root = schema.mutation_type if definition.is_mutation else schema.query_type
    assert root is not None
    return f"{root.name}.{definition.field_name}"


def _make_case(
    operation: APIOperation,
    *,
    body: str,
    mode: GenerationMode,
    scenario: CoverageScenario,
    description: str,
    location: str,
    parameter: str | None,
    generation_time: float,
) -> Case:
    return operation.Case(
        body=body,
        _meta=uniform_metadata(
            mode=mode,
            phase=PhaseInfo.coverage(
                scenario, description, location, parameter, parameter_location=ParameterLocation.BODY
            ),
            generation_time=generation_time,
        ),
    )
