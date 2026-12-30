from __future__ import annotations

import re
from collections.abc import Sequence
from types import NoneType
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, TypeGuard, cast

import graphql
from graphql.execution.values import get_directive_values

from schemathesis.core.jsonschema.types import to_json_type_name
from schemathesis.core.output import pluralize
from schemathesis.core.transport import Response, StatusClass, is_success_status, load_json_lossy
from schemathesis.generation.case import Case
from schemathesis.graphql.checks import (
    GraphQLClientError,
    GraphQLDataMismatch,
    GraphQLSchemaViolation,
    GraphQLServerError,
    UnexpectedGraphQLResponse,
)
from schemathesis.specs.graphql._helpers import _root_type_for

if TYPE_CHECKING:
    from graphql.error import GraphQLFormattedError

    from schemathesis.specs.graphql.schemas import GraphQLSchema


def parse_payload(response: Response) -> Any:
    """Parse a GraphQL response body, re-parsing from raw bytes if the response lies about its charset."""
    try:
        return response.json()
    except (LookupError, ValueError):
        return load_json_lossy(response.content, response.encoding)


# `code` or `classification` values for a request the server refused. Auth codes are absent: a request that
# never reached the resolvers says nothing about its data.
CLIENT_ERROR_MARKERS = frozenset(
    {
        "BAD_USER_INPUT",
        "GRAPHQL_VALIDATION_FAILED",
        "GRAPHQL_PARSE_FAILED",
        "BAD_REQUEST",
        "PERSISTED_QUERY_NOT_FOUND",
        "PERSISTED_QUERY_NOT_SUPPORTED",
        "OPERATION_RESOLUTION_FAILURE",
        "ValidationError",
        "InvalidSyntax",
        "OperationNotSupported",
    }
)
# Error markers meaning the server itself failed while serving the query
SERVER_ERROR_MARKERS = frozenset(
    {
        "INTERNAL_SERVER_ERROR",
        "DataFetchingException",
        "NullValueInNonNullableField",
    }
)


def _are_well_formed(errors: object) -> TypeGuard[list[GraphQLFormattedError]]:
    """Whether `errors` is a non-empty list of error objects as the GraphQL specification defines them."""
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(
            isinstance(error, dict)
            and isinstance(error.get("message"), str)
            and _are_locations(error.get("locations"))
            # Servers send `null` in place of a missing `path` or `locations`.
            and isinstance(error.get("path"), (list, NoneType))
            for error in errors
        )
    )


def _are_locations(value: object) -> bool:
    return value is None or (
        isinstance(value, list)
        and all(
            isinstance(location, dict)
            and isinstance(location.get("line"), int)
            and isinstance(location.get("column"), int)
            for location in value
        )
    )


def _error_markers(errors: list[GraphQLFormattedError]) -> list[str]:
    """Every classification the server attached to its errors, in the order they appear."""
    return [
        marker
        for error in errors
        if isinstance(error, dict) and isinstance(error.get("extensions"), dict)
        for marker in (error["extensions"].get("code"), error["extensions"].get("classification"))
        if isinstance(marker, str)
    ]


# `code` values for a request refused over its credentials, as servers that keep HTTP 200 for every response send them.
AUTH_ERROR_MARKERS = {"UNAUTHENTICATED": StatusClass.UNAUTHENTICATED, "FORBIDDEN": StatusClass.FORBIDDEN}


def auth_rejection(errors: object) -> StatusClass | None:
    """The auth failure the errors report when every one of them is an auth failure."""
    if not isinstance(errors, list):
        return None
    found = set()
    for error in errors:
        statuses = {AUTH_ERROR_MARKERS[marker] for marker in _error_markers([error]) if marker in AUTH_ERROR_MARKERS}
        if not statuses:
            return None
        found |= statuses
    return StatusClass.UNAUTHENTICATED if StatusClass.UNAUTHENTICATED in found else StatusClass.FORBIDDEN


def is_client_error(payload: dict) -> bool:
    """Whether the server refused the query itself, e.g. over missing required arguments or wrong types.

    Error labels decide when present, a server-side one overriding any rejection; otherwise resolver errors have
    a `path` or partial `data`.
    """
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    markers = _error_markers(errors)
    if any(marker in SERVER_ERROR_MARKERS for marker in markers):
        return False
    if any(marker in CLIENT_ERROR_MARKERS for marker in markers):
        return True
    data = payload.get("data")
    # Without `path`, the error came from query validation
    return data is None and not (isinstance(errors[0], dict) and "path" in errors[0])


# Depth, cost, alias, directive and token limits; a server that hides its limits sends a generic message instead
POLICY_REJECTION = re.compile(
    r"Syntax Error: (Query depth|Query Cost|Aliases|Directives|Token) limit of \d+ exceeded"
    r"|Syntax Error: Document contains more than \d+ tokens\. Parsing aborted\."
    r"|'[^']*' exceeds maximum operation depth of \d+"
    r"|\d+ aliases found\. Allowed: \d+"
)


def is_policy_rejection(errors: list[GraphQLFormattedError]) -> bool:
    """Whether the server refused the query only over its own limits, which says nothing about the data."""
    return all(isinstance(error, dict) and POLICY_REJECTION.match(error["message"]) for error in errors)


NON_NULLABLE_FIELD_MESSAGES = (
    # graphql-core & graphql-js
    "Cannot return null for non-nullable field ",
    # graphql-java & Spring for GraphQL
    "was declared as a non null type, but the code involved in retrieving data has wrongly returned a null value",
)


# graphql-java labels this condition, so no wording match is needed
NON_NULLABLE_FIELD_CLASSIFICATION = "NullValueInNonNullableField"


def _is_non_nullable_field_error(error: GraphQLFormattedError) -> bool:
    extensions = error.get("extensions")
    if isinstance(extensions, dict) and extensions.get("classification") == NON_NULLABLE_FIELD_CLASSIFICATION:
        return True
    return any(message in error["message"] for message in NON_NULLABLE_FIELD_MESSAGES)


def is_schema_violation(errors: list[GraphQLFormattedError]) -> bool:
    """Whether every error reports a non-nullable field that resolved to null, contradicting the published schema.

    Unrelated errors alongside keep the response a plain server error, so they stay visible.
    """
    return bool(errors) and all(_is_non_nullable_field_error(error) for error in errors)


def validate_graphql_response(case: Case, payload: object) -> None:
    """Raise when the response is malformed or reports errors other than a policy rejection."""
    if not isinstance(payload, dict):
        raise UnexpectedGraphQLResponse(
            operation=case.operation.label,
            message="GraphQL response is not a JSON object",
            type_name=str(type(payload)),
        )

    errors = payload.get("errors")
    if errors:
        if not _are_well_formed(errors):
            raise UnexpectedGraphQLResponse(
                operation=case.operation.label,
                message=(
                    "`errors` in the GraphQL response must be a list of objects with a `message` string "
                    "and valid `locations` and `path`, if present"
                ),
                type_name="errors",
            )
        # Like an HTTP 401 or 403, an auth failure says nothing about the server's health.
        if is_policy_rejection(errors) or auth_rejection(errors) is not None:
            return
        if is_client_error(payload):
            raise GraphQLClientError(operation=case.operation.label, message=errors[0]["message"], errors=errors)
        if len(errors) > 1:
            message = "\n\n".join([f"{idx}. {error['message']}" for idx, error in enumerate(errors, 1)])
        else:
            message = errors[0]["message"]
        # A server that breaks its own schema contract is an objectively diagnosable defect
        if is_schema_violation(errors):
            raise GraphQLSchemaViolation(operation=case.operation.label, message=message, errors=errors)
        raise GraphQLServerError(operation=case.operation.label, message=message, errors=errors)


Selections = Sequence[graphql.SelectionNode]
Path = tuple[str | int, ...]
# Identities of selection nodes, which the parsed query keeps alive.
NodeIds = tuple[int, ...]
# Response key -> field name and the selections merged from every node that requests it.
Fields = dict[str, tuple[str, Selections]]
JsonObject = dict[str, object]

# Execution resolves this field on every type without the schema declaring it.
TYPENAME_FIELD = "__typename"
# Directives that leave deferred fields and streamed items out of the initial payload.
INCREMENTAL_DELIVERY_DIRECTIVES = frozenset({"defer", "stream"})
# JSON types that serialize each built-in scalar; custom scalars can hold anything.
BUILTIN_SCALAR_TYPES: dict[graphql.GraphQLScalarType, tuple[type, ...]] = {
    graphql.GraphQLInt: (int, float),
    graphql.GraphQLFloat: (int, float),
    graphql.GraphQLString: (str,),
    graphql.GraphQLBoolean: (bool,),
    graphql.GraphQLID: (str, int),
}


class Mismatch(NamedTuple):
    # Names the defect in the failure's identity, so it holds no values.
    kind: str
    path: Path
    message: str
    # The field at `path` that is missing or was not requested.
    field: str | None = None

    @property
    def line(self) -> str:
        line = f"`{_format_path(self.path)}`: {self.message}"
        return line if self.field is None else f"{line} `{self.field}`"

    @property
    def location(self) -> str:
        # List indices are dropped, so the same defect on another item is the same failure.
        path = self.path if self.field is None else (*self.path, self.field)
        return f"{self.kind}:{'.'.join(segment for segment in path if isinstance(segment, str))}"


def _not_an_object(path: Path, value: object) -> Mismatch:
    return Mismatch("NotAnObject", path, f"expected an object, got {to_json_type_name(value)}")


def validate_data(case: Case, response: Response) -> bool:
    """Check the `data` of an error-free response against the selection set of the query that produced it.

    `False` if there is no `data` to check.
    """
    # Other statuses may come from a proxy or a framework that sends no GraphQL response at all.
    if not is_success_status(response.status_code):
        return False
    payload = parse_payload(response)
    if not isinstance(payload, dict) or payload.get("errors"):
        return False
    if "data" not in payload:
        raise GraphQLDataMismatch(
            operation=case.operation.label,
            message="Response has neither `data` nor `errors`",
            locations=["MissingData:"],
        )
    data = payload["data"]
    # `null` means nothing was returned, which the missing test data warning reports.
    if data is None:
        return False
    if not isinstance(data, dict):
        _raise(case, [_not_an_object((), data)])
    mismatches = _check_against_query(case, data)
    if mismatches:
        _raise(case, mismatches)
    return True


def _check_against_query(case: Case, data: JsonObject) -> list[Mismatch]:
    if not isinstance(case.body, str):
        return []
    try:
        document = graphql.parse(case.body, no_location=True)
    except graphql.GraphQLSyntaxError:
        return []
    operations = [node for node in document.definitions if isinstance(node, graphql.OperationDefinitionNode)]
    # Queries with variables are skipped: `@skip` and `@include` would need their values to pick the fields.
    if len(operations) != 1 or operations[0].variable_definitions:
        return []
    # Directive names can also appear in field names and strings, so a text match needs a look at the parsed query.
    if any(name in case.body for name in INCREMENTAL_DELIVERY_DIRECTIVES) and _uses_incremental_delivery(document):
        return []
    schema = cast("GraphQLSchema", case.operation.schema).client_schema
    root = _root_type_for(schema, operations[0].operation)
    if root is None:
        return []
    fragments = {
        node.name.value: node for node in document.definitions if isinstance(node, graphql.FragmentDefinitionNode)
    }
    return _DataWalker(schema, fragments).check_object(operations[0].selection_set.selections, root, data, ())


def _raise(case: Case, mismatches: list[Mismatch]) -> NoReturn:
    # The same defect on many list items is one line, as it is one failure.
    groups: dict[str, list[Mismatch]] = {}
    for mismatch in mismatches:
        groups.setdefault(mismatch.location, []).append(mismatch)
    lines = []
    for group in groups.values():
        line = group[0].line
        if len(group) > 1:
            line += f" (and {pluralize(len(group) - 1, 'more item')})"
        lines.append(line)
    raise GraphQLDataMismatch(operation=case.operation.label, message="\n".join(lines), locations=list(groups))


class _IncrementalDelivery(graphql.Visitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def enter_directive(self, node: graphql.DirectiveNode, *args: object) -> None:
        if node.name.value in INCREMENTAL_DELIVERY_DIRECTIVES:
            self.found = True


def _uses_incremental_delivery(document: graphql.DocumentNode) -> bool:
    visitor = _IncrementalDelivery()
    graphql.visit(document, visitor)
    return visitor.found


def _format_path(path: Path) -> str:
    if not path:
        return "data"
    rendered = ""
    for segment in path:
        if isinstance(segment, int):
            rendered += f"[{segment}]"
        else:
            rendered += f".{segment}" if rendered else segment
    return rendered


def _check_scalar(scalar: graphql.GraphQLScalarType, value: object, path: Path) -> list[Mismatch]:
    expected = BUILTIN_SCALAR_TYPES.get(scalar)
    if expected is None:
        return []
    if (
        not isinstance(value, expected)
        # `true` is an `int` in Python, but not a number in JSON.
        or isinstance(value, bool) != (scalar is graphql.GraphQLBoolean)
        # JSON has one number type, so `1.0` is as much an integer as `1`.
        or (scalar is graphql.GraphQLInt and isinstance(value, float) and not value.is_integer())
    ):
        return [Mismatch("WrongScalar", path, f"expected `{scalar.name}`, got {to_json_type_name(value)}")]
    if scalar is graphql.GraphQLInt:
        number = int(cast(float, value))
        if not graphql.GRAPHQL_MIN_INT <= number <= graphql.GRAPHQL_MAX_INT:
            return [Mismatch("IntOutOfRange", path, f"`{number}` is outside the 32-bit range of `Int`")]
    return []


class _DataWalker:
    __slots__ = ("schema", "fragments", "_possible_types", "_fields", "_checked")

    def __init__(self, schema: graphql.GraphQLSchema, fragments: dict[str, graphql.FragmentDefinitionNode]) -> None:
        self.schema = schema
        self.fragments = fragments
        self._possible_types: dict[str, list[graphql.GraphQLObjectType]] = {}
        self._fields: dict[tuple[NodeIds, str], Fields] = {}
        self._checked: dict[tuple[Path, str, NodeIds], list[Mismatch]] = {}

    def check_object(
        self, selections: Selections, object_type: graphql.GraphQLObjectType, value: JsonObject, path: Path
    ) -> list[Mismatch]:
        # A value without `__typename` is checked against every possible type, so nested checks are memoized.
        key = (path, object_type.name, tuple(map(id, selections)))
        checked = self._checked.get(key)
        if checked is not None:
            return checked
        fields = self._collect_fields(selections, object_type)
        mismatches = [
            Mismatch("UnrequestedField", path, "unrequested field", name) for name in value if name not in fields
        ]
        for response_key, (name, sub_selections) in fields.items():
            if response_key not in value:
                mismatches.append(Mismatch("MissingField", path, "missing field", response_key))
                continue
            item = value[response_key]
            if name == TYPENAME_FIELD:
                if item != object_type.name:
                    message = f"expected `{object_type.name}`, got `{item}`"
                    mismatches.append(Mismatch("WrongTypename", (*path, response_key), message))
                continue
            field_definition = object_type.fields.get(name)
            if field_definition is None:
                continue
            mismatches.extend(self.check_value(field_definition.type, sub_selections, item, (*path, response_key)))
        self._checked[key] = mismatches
        return mismatches

    def check_value(
        self, type_: graphql.GraphQLOutputType, selections: Selections, value: object, path: Path
    ) -> list[Mismatch]:
        if isinstance(type_, graphql.GraphQLNonNull):
            if value is None:
                return [Mismatch("NullForNonNull", path, f"null for non-nullable `{type_}`")]
            return self.check_value(type_.of_type, selections, value, path)
        if value is None:
            return []
        if isinstance(type_, graphql.GraphQLList):
            if not isinstance(value, list):
                return [Mismatch("NotAList", path, f"expected a list, got {to_json_type_name(value)}")]
            return [
                mismatch
                for index, item in enumerate(value)
                for mismatch in self.check_value(type_.of_type, selections, item, (*path, index))
            ]
        if isinstance(type_, graphql.GraphQLScalarType):
            return _check_scalar(type_, value, path)
        if isinstance(type_, graphql.GraphQLEnumType):
            if not isinstance(value, str) or value not in type_.values:
                return [Mismatch("UnknownEnumValue", path, f"`{value}` is not a value of enum `{type_.name}`")]
            return []
        if not isinstance(value, dict):
            return [_not_an_object(path, value)]
        if isinstance(type_, graphql.GraphQLObjectType):
            return self.check_object(selections, type_, value, path)
        return self._check_abstract(type_, selections, value, path)

    def _check_abstract(
        self,
        type_: graphql.GraphQLInterfaceType | graphql.GraphQLUnionType,
        selections: Selections,
        value: JsonObject,
        path: Path,
    ) -> list[Mismatch]:
        possible = self._possible_types.get(type_.name)
        if possible is None:
            possible = sorted(self.schema.get_possible_types(type_), key=lambda candidate: candidate.name)
            self._possible_types[type_.name] = possible
        typename = value.get(TYPENAME_FIELD)
        if isinstance(typename, str):
            for candidate in possible:
                if candidate.name == typename:
                    return self.check_object(selections, candidate, value, path)
            message = f"`{typename}` is not a possible type of `{type_.name}`"
            return [Mismatch("ImpossibleTypename", (*path, TYPENAME_FIELD), message)]
        # Without `__typename` the runtime type is unknown, so any possible type the data fits will do.
        failures = []
        for candidate in possible:
            mismatches = self.check_object(selections, candidate, value, path)
            if not mismatches:
                return []
            failures.append(mismatches)
        # Types whose fields match the value's keys tell what is wrong inside it, if they all agree.
        fitting = [
            mismatches
            for mismatches in failures
            if not any(mismatch.field is not None and mismatch.path == path for mismatch in mismatches)
        ] or failures
        if fitting and all(mismatches == fitting[0] for mismatches in fitting):
            return fitting[0]
        return [Mismatch("NoPossibleType", path, f"matches no possible type of `{type_.name}`")]

    def _collect_fields(self, selections: Selections, runtime_type: graphql.GraphQLObjectType) -> Fields:
        """The fields a selection set requests from `runtime_type`, grouped as execution groups them."""
        key = (tuple(map(id, selections)), runtime_type.name)
        fields = self._fields.get(key)
        if fields is None:
            nodes: dict[str, list[graphql.FieldNode]] = {}
            self._collect(selections, runtime_type, nodes, set())
            fields = {
                response_key: (
                    group[0].name.value,
                    tuple(
                        selection for node in group if node.selection_set for selection in node.selection_set.selections
                    ),
                )
                for response_key, group in nodes.items()
            }
            self._fields[key] = fields
        return fields

    def _collect(
        self,
        selections: Selections,
        runtime_type: graphql.GraphQLObjectType,
        fields: dict[str, list[graphql.FieldNode]],
        visited_fragments: set[str],
    ) -> None:
        for selection in selections:
            if not _is_included(selection):
                continue
            if isinstance(selection, graphql.FieldNode):
                response_key = selection.alias.value if selection.alias else selection.name.value
                fields.setdefault(response_key, []).append(selection)
            elif isinstance(selection, graphql.InlineFragmentNode):
                if selection.type_condition is None or self._applies(selection.type_condition, runtime_type):
                    self._collect(selection.selection_set.selections, runtime_type, fields, visited_fragments)
            else:
                name = cast(graphql.FragmentSpreadNode, selection).name.value
                # Each fragment is collected once, which also ends cycles that the server's validation would reject.
                if name in visited_fragments:
                    continue
                visited_fragments.add(name)
                fragment = self.fragments.get(name)
                if fragment is not None and self._applies(fragment.type_condition, runtime_type):
                    self._collect(fragment.selection_set.selections, runtime_type, fields, visited_fragments)

    def _applies(self, condition: graphql.NamedTypeNode, runtime_type: graphql.GraphQLObjectType) -> bool:
        condition_type = self.schema.get_type(condition.name.value)
        if condition_type is runtime_type:
            return True
        return isinstance(condition_type, (graphql.GraphQLInterfaceType, graphql.GraphQLUnionType)) and (
            self.schema.is_sub_type(condition_type, runtime_type)
        )


def _is_included(selection: graphql.SelectionNode) -> bool:
    try:
        skip = get_directive_values(graphql.GraphQLSkipDirective, selection)
        include = get_directive_values(graphql.GraphQLIncludeDirective, selection)
    except graphql.GraphQLError:
        # A server rejects a malformed condition, so the field stays as if the directive were absent.
        return True
    return not (skip is not None and skip["if"]) and not (include is not None and not include["if"])
