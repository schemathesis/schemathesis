import gc
import json
import weakref
from unittest import SkipTest
from unittest.mock import ANY

import hypothesis_graphql
import pytest
import requests
import strawberry
from flask import Flask, Response
from graphql import GraphQLError
from hypothesis import HealthCheck, Phase, given, settings
from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter, QueryDepthLimiter

import schemathesis
from schemathesis.checks import not_a_server_error
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.errors import LoaderError
from schemathesis.core.failures import AcceptedNegativeData, Failure, FailureGroup, MalformedJson
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transport import USER_AGENT, CallOutcome
from schemathesis.engine.events import NonFatalError
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.case import Case
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    FuzzingPhaseData,
    GenerationInfo,
    PhaseInfo,
    TestPhase,
)
from schemathesis.graphql.checks import (
    GraphQLClientError,
    GraphQLSchemaViolation,
    GraphQLServerError,
    UnexpectedGraphQLResponse,
)
from schemathesis.graphql.loaders import extract_schema_from_response, get_introspection_query
from schemathesis.specs.graphql.schemas import _query_strategy
from schemathesis.specs.graphql.validation import is_client_error, validate_graphql_response
from schemathesis.specs.openapi.checks import (
    ensure_resource_availability,
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    response_schema_conformance,
    use_after_free,
)
from schemathesis.transport.prepare import get_default_headers
from schemathesis.transport.wsgi import WSGI_TRANSPORT
from test.apps.catalog.graphql import bookstore
from test.utils import DEEPLY_NESTED_ARRAY, EventStream, assert_requests_call, check_context, find_first, run_given


def _books_schema(ctx):
    return schemathesis.graphql.from_url(ctx.graphql.apps.books().schema_url)


def test_raw_schema(ctx):
    schema = _books_schema(ctx)
    assert schema.specification.name == "GraphQL"


def test_operations_have_no_tags(ctx):
    schema = _books_schema(ctx)
    assert schema["Query"]["getBooks"].tags is None


def test_graphql_positive_case_keeps_its_mode_after_body_change(ctx):
    schema = _books_schema(ctx)
    case = find_first(
        schema["Mutation"]["addBook"].as_strategy(generation_mode=GenerationMode.POSITIVE),
        lambda case: True,
        max_examples=1,
    )
    case.body = "{ __typename }"
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_graphql_operations_need_no_parameter_serializers(ctx):
    assert _books_schema(ctx)["Query"]["getBooks"].get_parameter_serializers() == {}


@pytest.mark.parametrize(
    ("type_name", "field_name", "is_query", "is_mutation"),
    [("Query", "getBooks", True, False), ("Mutation", "addBook", False, True)],
    ids=["query", "mutation"],
)
def test_definition_root_type_flags(ctx, type_name, field_name, is_query, is_mutation):
    definition = _books_schema(ctx)[type_name][field_name].definition
    assert (definition.is_query, definition.is_mutation) == (is_query, is_mutation)


def test_operation_id_filter_selects_nothing(ctx):
    schema = _books_schema(ctx).include(operation_id="getBooks")
    assert list(schema.get_all_operations()) == []


def test_exclude_deprecated_fields():
    schema = schemathesis.graphql.from_file('type Query { active: Int  legacy: Int @deprecated(reason: "old") }')
    operations = schema.exclude(deprecated=True).get_all_operations()
    assert [result.ok().label for result in operations] == ["Query.active"]


def test_filtering_does_not_keep_operations_alive():
    schema = schemathesis.graphql.from_file("type Query { active: Int }")
    operation = next(schema.get_all_operations()).ok()
    reference = weakref.ref(operation)
    del operation
    gc.collect()
    assert reference() is None


def test_no_strategies_from_examples(ctx):
    assert _books_schema(ctx)["Query"]["getBooks"].get_strategies_from_examples() == []


def test_validate_is_noop(ctx):
    assert _books_schema(ctx).validate() is None


@pytest.mark.hypothesis_nested
def test_operation_strategy(ctx):
    schema = _books_schema(ctx)
    strategy = schema["Query"]["getBooks"].as_strategy()

    @run_given(case=strategy, max_examples=10)
    def test(case):
        response = case.call()
        assert response.status_code < 500


def test_operation_strategy_keeps_explicit_components(ctx):
    schema = _books_schema(ctx)
    strategy = schema["Query"]["getBooks"].as_strategy(
        headers={"X-Token": "secret"}, query={"trace": "1"}, cookies={"session": "abc"}
    )

    @run_given(case=strategy, max_examples=1, phases=[Phase.generate])
    def test(case):
        assert (case.headers, case.query, case.cookies) == ({"X-Token": "secret"}, {"trace": "1"}, {"session": "abc"})


@pytest.mark.filterwarnings("ignore:.*method is good for exploring strategies.*")
def test_as_wsgi_kwargs(ctx):
    schema = _books_schema(ctx)
    strategy = schema["Query"]["getBooks"].as_strategy()
    case = strategy.example()
    expected = {
        "method": "POST",
        "path": "/graphql",
        "query_string": {},
        "json": {"query": case.body},
        "headers": {
            **get_default_headers(),
            "User-Agent": USER_AGENT,
            SCHEMATHESIS_TEST_CASE_HEADER: ANY,
            "Content-Type": "application/json",
        },
    }
    assert WSGI_TRANSPORT.serialize_case(case) == expected


@pytest.mark.filterwarnings("ignore:.*method is good for exploring strategies.*")
def test_custom_base_url(ctx):
    schema = _books_schema(ctx)
    schema.config.update(base_url="http://0.0.0.0:1234/something")

    assert schema.base_path == "/something"
    strategy = schema["Query"]["getBooks"].as_strategy()
    case = strategy.example()
    assert case.as_transport_kwargs()["url"] == "http://0.0.0.0:1234/something"


@pytest.mark.parametrize("loader", ["from_file", "from_path"])
def test_explicit_base_url_for_schema_loaded_from_file(ctx, loader):
    sdl = "type Query { hello: String }"
    if loader == "from_path":
        schema = schemathesis.graphql.from_path(ctx.graphql.write_sdl(sdl))
    else:
        schema = ctx.graphql.load_sdl(sdl)
    case = schema["Query"]["hello"].Case(body="{ hello }")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1:1234/graphql")["url"] == "http://127.0.0.1:1234/graphql"


@pytest.mark.parametrize("kwargs", [{"body": "SomeQuery"}, {"body": b'{"query": "SomeQuery"}'}])
def test_make_case(ctx, kwargs):
    schema = _books_schema(ctx)
    case = schema["Query"]["getBooks"].Case(**kwargs)
    assert_requests_call(case)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"content": b"INTERNAL SERVER ERROR", "content_type": "text/plain"}, "JSON deserialization error"),
        ({"content": b"[]"}, "Unexpected GraphQL response"),
    ],
)
def test_response_validation(ctx, response_factory, kwargs, expected):
    schema = _books_schema(ctx)
    response = response_factory.requests(status_code=200, **kwargs)
    case = schema["Query"]["getBooks"].Case(body="Q")
    check_ctx = check_context()
    assert not_a_server_error(check_ctx, response, case) is None
    with pytest.raises(Failure, match=expected):
        response_schema_conformance(check_ctx, response, case)


def test_client_error(ctx):
    schema = _books_schema(ctx)
    case = schema["Query"]["getBooks"].Case(body="invalid query")
    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate()
    assert "Syntax Error: Unexpected Name 'invalid'." in str(exc.value.exceptions[0])


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # Client error: null data, no path
        ({"data": None, "errors": [{"message": "Missing required arg"}]}, True),
        # Client error: no data, no path
        ({"errors": [{"message": "Syntax error"}]}, True),
        # Server error: has path (resolver execution failed)
        ({"data": None, "errors": [{"message": "Resolver error", "path": ["field"]}]}, False),
        # Server error: has partial data
        ({"data": {"field": "value"}, "errors": [{"message": "Error"}]}, False),
        ({"data": {"field": "value"}}, False),
        ({"data": None, "errors": []}, False),
        # A caller-side `code` outweighs the resolver `path`
        (
            {
                "data": None,
                "errors": [{"message": "Bad input", "path": ["addBook"], "extensions": {"code": "BAD_USER_INPUT"}}],
            },
            True,
        ),
        # A server-side `code` outweighs the missing `path`
        ({"data": None, "errors": [{"message": "Boom", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]}, False),
        # A caller-side `classification` outweighs the resolver `path`
        (
            {
                "data": None,
                "errors": [
                    {"message": "Bad query", "path": ["addBook"], "extensions": {"classification": "ValidationError"}}
                ],
            },
            True,
        ),
        # A server-side `classification` outweighs the missing `path`
        (
            {"data": None, "errors": [{"message": "Boom", "extensions": {"classification": "DataFetchingException"}}]},
            False,
        ),
        # Unrecognised markers fall back to the response shape
        ({"data": None, "errors": [{"message": "Nope", "extensions": {"code": "TEAPOT"}}]}, True),
        (
            {"data": None, "errors": [{"message": "Nope", "path": ["addBook"], "extensions": {"code": "TEAPOT"}}]},
            False,
        ),
        (
            {
                "data": None,
                "errors": [
                    {"message": "APQ off", "path": ["addBook"], "extensions": {"code": "PERSISTED_QUERY_NOT_SUPPORTED"}}
                ],
            },
            True,
        ),
        (
            {
                "data": None,
                "errors": [
                    {
                        "message": "No such operation",
                        "path": ["addBook"],
                        "extensions": {"code": "OPERATION_RESOLUTION_FAILURE"},
                    }
                ],
            },
            True,
        ),
        (
            {
                "data": None,
                "errors": [
                    {
                        "message": "Wrongly returned null",
                        "extensions": {"classification": "NullValueInNonNullableField"},
                    }
                ],
            },
            False,
        ),
        (
            {
                "data": None,
                "errors": [
                    {
                        "message": "Mutations are not supported",
                        "path": ["addBook"],
                        "extensions": {"classification": "OperationNotSupported"},
                    }
                ],
            },
            True,
        ),
        # Auth codes say nothing about the data that was sent
        (
            {
                "data": None,
                "errors": [{"message": "Nope", "path": ["addBook"], "extensions": {"code": "UNAUTHENTICATED"}}],
            },
            False,
        ),
        (
            {"data": None, "errors": [{"message": "Nope", "extensions": {"code": "FORBIDDEN"}}]},
            True,
        ),
        # A crash anywhere in the response outweighs a rejection reported beside it
        (
            {
                "data": None,
                "errors": [
                    {"message": "Bad input", "extensions": {"code": "BAD_USER_INPUT"}},
                    {"message": "Boom", "path": ["addBook"], "extensions": {"code": "INTERNAL_SERVER_ERROR"}},
                ],
            },
            False,
        ),
        # Error entries that are not objects must not crash the classification
        ({"data": None, "errors": ["Boom"]}, True),
    ],
    ids=[
        "client_error_no_data_no_path",
        "client_error_missing_data_key",
        "server_error_has_path",
        "server_error_has_partial_data",
        "no_errors",
        "empty_errors_array",
        "apollo_caller_side_code",
        "apollo_server_side_code",
        "graphql_java_caller_side_classification",
        "graphql_java_server_side_classification",
        "unknown_code_without_path",
        "unknown_code_with_path",
        "apollo_persisted_query_not_supported",
        "apollo_operation_resolution_failure",
        "graphql_java_non_null_violation",
        "graphql_java_operation_not_supported",
        "auth_code_with_path_falls_back_to_shape",
        "auth_code_without_path_falls_back_to_shape",
        "server_side_marker_outweighs_caller_side_one",
        "non_object_error_entry",
    ],
)
def test_is_client_error(payload, expected):
    assert is_client_error(payload) == expected


def test_server_error(ctx):
    @strawberry.type
    class Author:
        name: str

    @strawberry.type
    class Query:
        @strawberry.field
        def showBug1(self, name: str) -> Author:
            raise ZeroDivisionError("Hidden 1 / 0 bug")

        @strawberry.field
        def showBug2(self, name: str) -> Author:
            raise AssertionError("Another bug")

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    schema = schemathesis.graphql.from_url(api.schema_url)

    with pytest.raises(FailureGroup) as exc:

        @run_given(case=schema["Query"]["showBug1"].as_strategy(), max_examples=1, phases=[Phase.generate])
        def test(case):
            case.call_and_validate()

    assert "Hidden 1 / 0 bug" in str(exc.value.exceptions[0])


def test_multiple_server_error(ctx):
    schema = _books_schema(ctx)
    case = schema["Mutation"]["addBook"].Case()
    payload = {
        "data": None,
        "errors": [
            {"message": "Hidden 1 / 0 bug", "locations": [{"line": 2, "column": 3}], "path": ["showBug1"]},
            {"message": "Another bug", "locations": [{"line": 2, "column": 3}], "path": ["showBug2"]},
            {"message": "Third bug", "path": ["showBug2"]},
        ],
    }
    with pytest.raises(Failure, match="GraphQL server error") as exc:
        validate_graphql_response(case, payload)

    assert exc.value.message == "1. Hidden 1 / 0 bug\n\n2. Another bug\n\n3. Third bug"


def test_error_identity_with_multiple_locations(ctx):
    case = _books_schema(ctx)["Mutation"]["addBook"].Case()
    locations = [{"line": 2, "column": 3}, {"line": 1, "column": 4}]

    with pytest.raises(GraphQLServerError) as first:
        validate_graphql_response(
            case,
            {"data": None, "errors": [{"message": "Boom", "locations": locations, "path": ["addBook"]}]},
        )
    with pytest.raises(GraphQLServerError) as second:
        validate_graphql_response(
            case,
            {"data": None, "errors": [{"message": "Boom", "locations": locations[::-1], "path": ["addBook"]}]},
        )

    assert first.value == second.value


def test_error_identity_with_null_location_and_path(ctx):
    case = _books_schema(ctx)["Mutation"]["addBook"].Case()
    failures = []
    for extra in ({}, {"locations": None, "path": None}):
        with pytest.raises(GraphQLServerError) as exc:
            validate_graphql_response(case, {"data": {"addBook": None}, "errors": [{"message": "Boom", **extra}]})
        failures.append(exc.value)
    assert failures[0] == failures[1]


def test_non_object_responses_of_different_types_are_distinct(ctx):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    failures = []
    for payload in ([], 42):
        with pytest.raises(UnexpectedGraphQLResponse, match="GraphQL response is not a JSON object") as exc:
            validate_graphql_response(case, payload)
        failures.append(exc.value)
    assert failures[0] != failures[1]


GRAPHQL_CORE_NON_NULL_ERROR = "Cannot return null for non-nullable field Query.getBooks."
GRAPHQL_JAVA_NON_NULL_ERROR = (
    "The field at path '/getBooks' was declared as a non null type, but the code involved in retrieving data has "
    "wrongly returned a null value.  The graphql specification requires that the parent field be set to null, or if "
    "that is non nullable that it bubble up null to its parent and so on. The non-nullable type is 'Book' within "
    "parent type 'Query'"
)


@pytest.mark.parametrize(
    "error_message",
    [GRAPHQL_CORE_NON_NULL_ERROR, GRAPHQL_JAVA_NON_NULL_ERROR],
    ids=["graphql-core", "graphql-java"],
)
def test_schema_violation(ctx, error_message):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    with pytest.raises(GraphQLSchemaViolation, match="Null in non-nullable GraphQL field"):
        validate_graphql_response(case, {"data": None, "errors": [{"message": error_message, "path": ["getBooks"]}]})


def test_schema_violation_from_classification(ctx):
    # Servers that label the error say so in a language the message text cannot be relied on to include.
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    payload = {
        "data": None,
        "errors": [
            {
                "message": "Le champ ne peut pas etre null",
                "path": ["getBooks"],
                "extensions": {"classification": "NullValueInNonNullableField"},
            }
        ],
    }
    with pytest.raises(GraphQLSchemaViolation, match="Null in non-nullable GraphQL field"):
        validate_graphql_response(case, payload)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"data": None, "errors": [{"message": "Cannot read property 'name' of null", "path": ["getBooks"]}]},
            GraphQLServerError,
        ),
        (
            {
                "data": None,
                "errors": [
                    {"message": GRAPHQL_CORE_NON_NULL_ERROR, "path": ["getBooks"]},
                    {"message": "Hidden 1 / 0 bug", "path": ["getAuthors"]},
                ],
            },
            GraphQLServerError,
        ),
        (
            {
                "data": None,
                "errors": [
                    {
                        "message": "Boom",
                        "path": ["getBooks"],
                        "extensions": {"classification": "DataFetchingException"},
                    }
                ],
            },
            GraphQLServerError,
        ),
        ({"errors": [{"message": "Cannot query field 'nope' on type 'Query'."}]}, GraphQLClientError),
    ],
    ids=[
        "resolver_error_mentioning_null",
        "mixed_with_resolver_error",
        "resolver_crash_classification",
        "unknown_field",
    ],
)
def test_not_a_schema_violation(ctx, payload, expected):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    with pytest.raises(expected):
        validate_graphql_response(case, payload)


def test_server_errors_differing_in_locations_are_distinct(ctx):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    failures = []
    for error in ({"message": "Boom", "locations": [{"line": 1, "column": 2}]}, {"message": "Boom"}):
        with pytest.raises(GraphQLServerError) as exc:
            validate_graphql_response(case, {"data": {"getBooks": []}, "errors": [error]})
        failures.append(exc.value)
    assert failures[0] != failures[1]


def test_schema_violation_on_real_server(ctx):
    @strawberry.type
    class Query:
        @strawberry.field
        def author_name(self) -> str:
            return None

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    schema = schemathesis.graphql.from_url(api.schema_url)

    with pytest.raises(FailureGroup) as exc:

        @run_given(case=schema["Query"]["authorName"].as_strategy(), max_examples=1, phases=[Phase.generate])
        def test(case):
            case.call_and_validate()

    assert isinstance(exc.value.exceptions[0], GraphQLSchemaViolation)


def test_no_query(ctx):
    api = ctx.graphql.apps.books()
    response = requests.post(api.schema_url, json={"query": get_introspection_query()}, timeout=10)
    decoded = response.json()
    raw_schema = decoded["data"]
    raw_schema["__schema"]["queryType"] = None
    raw_schema["__schema"]["mutationType"] = None
    schema = ctx.graphql.load_introspection(raw_schema)
    assert list(schema.get_all_operations()) == []
    assert schema.statistic.operations.total == 0


@pytest.mark.parametrize("with_data_key", [True, False])
def test_data_key(ctx, with_data_key):
    api = ctx.graphql.apps.books()
    response = requests.post(api.schema_url, json={"query": get_introspection_query()}, timeout=10)
    decoded = response.json()
    if not with_data_key:
        decoded = decoded["data"]
    schema = ctx.graphql.load_introspection(decoded)
    assert schema.statistic.operations.total == 4


def test_malformed_response(ctx):
    api = ctx.graphql.apps.books()
    response = requests.post(api.schema_url, json={"query": get_introspection_query()}, timeout=10)
    response._content += b"42"
    with pytest.raises(LoaderError, match="Received unsupported content while expecting a JSON payload for GraphQL"):
        extract_schema_from_response(response, lambda r: r.json())


def test_operations_count(ctx):
    api = ctx.graphql.apps.books()
    response = requests.post(api.schema_url, json={"query": get_introspection_query()}, timeout=10)
    decoded = response.json()
    raw_schema = decoded["data"]
    schema = ctx.graphql.load_introspection(raw_schema)
    assert schema.statistic.operations.total == 4


def test_federation_infrastructure_is_not_tested(ctx):
    api = ctx.graphql.apps.federated_subgraph()
    schema = schemathesis.graphql.from_url(api.schema_url)
    assert [operation.ok().label for operation in schema.get_all_operations()] == ["Query.getBooks"]
    assert (schema.statistic.operations.total, schema.statistic.operations.selected) == (1, 1)


def test_federation_infrastructure_is_tested_when_selected(ctx):
    api = ctx.graphql.apps.federated_subgraph()
    schema = schemathesis.graphql.from_url(api.schema_url).include(name="Query._entities")
    assert [operation.ok().label for operation in schema.get_all_operations()] == ["Query._entities"]
    assert (schema.statistic.operations.total, schema.statistic.operations.selected) == (2, 1)


def test_federated_subgraph_cli(ctx, cli, snapshot_cli):
    api = ctx.graphql.apps.federated_subgraph()
    assert cli.run(api.schema_url, "--max-examples=5") == snapshot_cli


CUSTOM_QUERY_NAME = "MyQuery"
CUSTOM_MUTATION_NAME = "MyMutation"


@pytest.mark.parametrize("name", [CUSTOM_QUERY_NAME, CUSTOM_MUTATION_NAME])
def test_type_names(ctx, name):
    raw_schema = f"""
    schema {{
       query: {CUSTOM_QUERY_NAME}
       mutation: {CUSTOM_MUTATION_NAME}
    }}

    type {CUSTOM_QUERY_NAME} {{
       v: String
    }}
    type {CUSTOM_MUTATION_NAME} {{
       v(i: Int): String
    }}
    """
    schema = ctx.graphql.load_sdl(raw_schema)

    @run_given(case=schema[name]["v"].as_strategy(), max_examples=1)
    def test(case):
        pass


@pytest.mark.parametrize(
    ("schema", "extension"),
    [
        (
            """
type Query {
  func(created: Unknown!): Int!
}""",
            ".gql",
        ),
        (
            """
type Query {
  123(created: Int!): Int!
}""",
            ".whatever",
        ),
        pytest.param(
            """
# openapi: 3.0.0
"openapi: 3.0.0"
type Query {
  openapi: String
  123: Int
}""",
            ".txt",
            id="mentions-openapi",
        ),
    ],
)
def test_schema_error(ctx, cli, snapshot_cli, schema, extension):
    schema_file = ctx.graphql.write_sdl(schema.strip(), filename=f"schema{extension}")
    api = ctx.graphql.apps.books()
    assert cli.run(str(schema_file), f"--url={api.schema_url}") == snapshot_cli


@pytest.mark.parametrize("wrap", [lambda data: data, lambda data: {"data": data}], ids=["bare", "data"])
def test_introspection_json_file(ctx, cli, snapshot_cli, tmp_path, wrap):
    api = ctx.graphql.apps.books()
    path = tmp_path / "introspection.json"
    path.write_text(json.dumps(wrap(_books_schema(ctx).raw_schema)))
    assert cli.run(str(path), f"--url={api.schema_url}", "--max-examples=1", "--phases=fuzzing") == snapshot_cli


# YAML reads a definition on a single line as a mapping, or as a string without a space after the colon.
SINGLE_LINE_SDL = "type Query { a: Int }"


@pytest.mark.parametrize(
    ("filename", "definition"),
    [("schema.txt", SINGLE_LINE_SDL), ("schema.yaml", SINGLE_LINE_SDL), ("schema.txt", "type Query {a:Int}")],
    ids=["txt", "yaml", "without-spaces"],
)
def test_single_line_sdl_file(ctx, cli, snapshot_cli, filename, definition):
    path = ctx.graphql.write_sdl(definition, filename=filename)
    api = ctx.graphql.apps.canned_response({"data": {"a": 1}})
    assert cli.run(str(path), f"--url={api.schema_url}", "--max-examples=1", "--phases=fuzzing") == snapshot_cli


def test_single_line_sdl_file_with_invalid_wfc_auth(ctx, cli, snapshot_cli, tmp_path):
    path = ctx.graphql.write_sdl(SINGLE_LINE_SDL, filename="schema.txt")
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    assert cli.run(str(path), "--url=http://127.0.0.1:1/graphql", f"--auth-wfc={auth}") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_disallow_null(ctx, cli, snapshot_cli):
    schema = """type Query {
    getValue(value: Int): Int
}
"""
    schema_file = ctx.graphql.write_sdl(schema, filename="schema.gql")
    module = ctx.write_pymodule(
        """
import schemathesis

@schemathesis.hook
def filter_body(context, body):
    node = body.definitions[0].selection_set.selections[0]
    assert node.arguments[0].value.__class__.__name__ != "NullValueNode"
    return True
"""
    )
    api = ctx.graphql.apps.books()
    assert (
        cli.run(
            str(schema_file),
            f"--url={api.schema_url}",
            "--generation-graphql-allow-null=false",
            hooks=module,
        )
        == snapshot_cli
    )


def test_unknown_type_name(ctx):
    schema = _books_schema(ctx)
    with pytest.raises(LookupError, match="`Qwery` type not found. Did you mean `Query`?"):
        schema["Qwery"]["getBooks"]


def test_unknown_type_name_without_close_match(ctx):
    schema = _books_schema(ctx)
    with pytest.raises(LookupError, match="^`Zzzzzz` type not found$"):
        schema["Zzzzzz"]


def test_query_only_schema_lists_query_type(ctx):
    @strawberry.type
    class Query:
        @strawberry.field
        def ping(self) -> str:
            return "pong"

    schema = schemathesis.graphql.from_url(ctx.graphql.apps.from_schema(strawberry.Schema(Query)).schema_url)
    assert list(schema) == ["Query"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("getBookz", "`getBookz` field not found. Did you mean `getBooks`?"),
        ("abcdef", "`abcdef` field not found"),
    ],
)
def test_unknown_field_name(ctx, name, expected):
    schema = _books_schema(ctx)
    with pytest.raises(LookupError, match=expected):
        schema["Query"][name]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("RootQuery.book", "RootQuery.book"),
        ("RootMutation.addBook", "RootMutation.addBook"),
        ("Query.book", None),
        ("RootQuery.unknown", None),
        ("RootQuery", None),
    ],
    ids=["query", "mutation", "conventional-name", "unknown-field", "no-field"],
)
def test_find_operation_by_label_with_custom_root_types(ctx, label, expected):
    schema = ctx.graphql.load_sdl(
        "schema { query: RootQuery mutation: RootMutation } "
        "type RootQuery { book: Int } type RootMutation { addBook: Int }"
    )
    operation = schema.find_operation_by_label(label)
    assert (operation.label if operation is not None else None) == expected


def test_field_map_operations(ctx):
    schema = _books_schema(ctx)
    assert len(schema["Query"]) == 2
    assert list(iter(schema["Query"])) == ["getBooks", "getAuthors"]
    assert schema.find_operation_by_label("Query.getBooks") is not None
    assert schema.find_operation_by_label("Query.getBookz") is None
    assert schema.find_operation_by_label("getBookz") is None


def test_repr(ctx):
    schema = _books_schema(ctx)
    assert repr(schema) == "<GraphQLSchema>"


@pytest.mark.parametrize("type_name", ["Query", "Mutation"])
def test_type_as_strategy(ctx, type_name):
    schema = _books_schema(ctx)
    operations = schema[type_name]
    strategy = operations.as_strategy()
    for operation in operations.values():
        find_first(
            strategy,
            lambda x, operation=operation: operation.definition.field_name in x.body,
            max_examples=100,
        )


def test_schema_as_strategy(ctx):
    schema = _books_schema(ctx)
    strategy = schema.as_strategy()
    for operations in schema.values():
        for operation in operations.values():
            find_first(
                strategy,
                lambda x, operation=operation: operation.definition.field_name in x.body,
                max_examples=100,
            )


@pytest.mark.parametrize(
    "check",
    [use_after_free, ensure_resource_availability, ignored_auth],
)
def test_ignored_checks(ctx, check):
    schema = _books_schema(ctx)
    case = schema["Query"]["getBooks"].Case()
    assert check(None, None, case)


def test_coverage_phase_cli(ctx, cli, snapshot_cli):
    api = ctx.graphql.serve(bookstore.coverage_inputs())
    assert cli.run(api.schema_url, "--phases=coverage", "--checks=all") == snapshot_cli


def test_negative_mode_cli(ctx, cli, snapshot_cli):
    # Mutations with required arguments get invalid queries.
    api = ctx.graphql.apps.books()
    assert cli.run(api.schema_url, "--max-examples=1", "--mode=negative") == snapshot_cli


def test_negative_mode_skip_when_impossible(ctx):
    schema = _books_schema(ctx)
    operation = schema["Query"]["getBooks"]
    schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    with pytest.raises(SkipTest, match="Impossible to generate negative test cases"):

        @given(strategy)
        @settings(max_examples=1, suppress_health_check=list(HealthCheck))
        def test_(case):
            pass

        test_()


def test_negative_mode_fallback_to_positive(ctx):
    schema = _books_schema(ctx)
    operation = schema["Query"]["getBooks"]
    schema.config.generation.update(modes=[GenerationMode.POSITIVE, GenerationMode.NEGATIVE])
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    @run_given(strategy, max_examples=10)
    def test_(case):
        assert "getBooks" in case.body
        assert case.meta.generation.mode == GenerationMode.POSITIVE

    generation = schema.config.generation_for(operation=operation, phase="fuzzing")
    for mode in (hypothesis_graphql.Mode.NEGATIVE, hypothesis_graphql.Mode.POSITIVE):
        assert _query_strategy(operation, generation, mode) is _query_strategy(operation, generation, mode)


def _make_graphql_case_with_mode(
    schema, mode, *, operation=None, body='{ addBook(title: "test", author: "test") { id } }', description=None
):
    operation = operation if operation is not None else schema["Mutation"]["addBook"]
    if description is None:
        description = "Negative test case" if mode == GenerationMode.NEGATIVE else "Positive test case"
    meta = CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=mode),
        components={ParameterLocation.BODY: ComponentInfo(mode=mode)},
        phase=PhaseInfo(
            name=TestPhase.FUZZING,
            data=FuzzingPhaseData(
                description=description,
                parameter=None,
                parameter_location=ParameterLocation.BODY,
                location=None,
            ),
        ),
    )
    return Case(
        operation=operation,
        method="POST",
        path="/graphql",
        body=body,
        media_type="application/json",
        meta=meta,
    )


GRAPHQL_RESPONSE_CHECKS = [
    not_a_server_error,
    negative_data_rejection,
    positive_data_acceptance,
    response_schema_conformance,
]
CLIENT_ERROR = {"data": None, "errors": [{"message": "Field 'addBook' argument 'title' is required"}]}
RESOLVER_ERROR = {"data": None, "errors": [{"message": "Internal error in resolver", "path": ["addBook"]}]}


def rejection(message):
    # Servers label limit rejections like any other validation failure
    return {"errors": [{"message": message, "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}


DEPTH_LIMIT = rejection("Syntax Error: Query depth limit of 6 exceeded, found 7.")


@pytest.mark.parametrize(
    ("mode", "payload", "expected"),
    [
        (
            GenerationMode.NEGATIVE,
            {"data": {"addBook": {"id": "1"}}},
            {"negative_data_rejection": AcceptedNegativeData},
        ),
        (GenerationMode.NEGATIVE, CLIENT_ERROR, {}),
        (GenerationMode.POSITIVE, CLIENT_ERROR, {"positive_data_acceptance": GraphQLClientError}),
        (GenerationMode.NEGATIVE, RESOLVER_ERROR, {"not_a_server_error": GraphQLServerError}),
        (GenerationMode.POSITIVE, RESOLVER_ERROR, {"not_a_server_error": GraphQLServerError}),
        (
            GenerationMode.POSITIVE,
            {"data": None, "errors": [{"message": GRAPHQL_CORE_NON_NULL_ERROR, "path": ["getBooks"]}]},
            {"response_schema_conformance": GraphQLSchemaViolation},
        ),
        (GenerationMode.POSITIVE, [], {"response_schema_conformance": UnexpectedGraphQLResponse}),
        (GenerationMode.NEGATIVE, "text", {"response_schema_conformance": UnexpectedGraphQLResponse}),
        (GenerationMode.POSITIVE, None, {"response_schema_conformance": UnexpectedGraphQLResponse}),
        (GenerationMode.POSITIVE, DEPTH_LIMIT, {}),
        (GenerationMode.NEGATIVE, DEPTH_LIMIT, {}),
        (GenerationMode.POSITIVE, rejection("Syntax Error: Query Cost limit of 5000 exceeded, found 5001."), {}),
        (GenerationMode.POSITIVE, rejection("Syntax Error: Aliases limit of 15 exceeded, found 16."), {}),
        (GenerationMode.POSITIVE, rejection("Syntax Error: Directives limit of 50 exceeded, found 51."), {}),
        (GenerationMode.POSITIVE, rejection("Syntax Error: Token limit of 1000 exceeded."), {}),
        (
            GenerationMode.POSITIVE,
            rejection("Syntax Error: Query validation error."),
            {"positive_data_acceptance": GraphQLClientError},
        ),
        (
            GenerationMode.POSITIVE,
            rejection('Cannot query field "x" on type "Y". [Suggestion hidden]'),
            {"positive_data_acceptance": GraphQLClientError},
        ),
        (
            GenerationMode.POSITIVE,
            {"data": None, "errors": [*DEPTH_LIMIT["errors"], *RESOLVER_ERROR["errors"]]},
            {"positive_data_acceptance": GraphQLClientError},
        ),
        *(
            (mode, {"data": data, "errors": errors}, {"response_schema_conformance": UnexpectedGraphQLResponse})
            for mode, data, errors in (
                (GenerationMode.POSITIVE, None, ["boom"]),
                (GenerationMode.NEGATIVE, {"addBook": None}, [{"code": 1}]),
                (GenerationMode.POSITIVE, None, [{"message": None}]),
                (GenerationMode.POSITIVE, None, {"message": "boom"}),
                (GenerationMode.NEGATIVE, None, 1),
                (GenerationMode.POSITIVE, None, [{"message": "boom", "locations": [1]}]),
                (GenerationMode.POSITIVE, None, [{"message": "boom", "path": 1}]),
            )
        ),
    ],
    ids=[
        "accepted-invalid-query",
        "rejected-invalid-query",
        "rejected-valid-query",
        "resolver-error-negative",
        "resolver-error-positive",
        "non-null-violation",
        "list",
        "string",
        "null",
        "depth-limit-positive",
        "depth-limit-negative",
        "cost-limit",
        "aliases-limit",
        "directives-limit",
        "token-limit",
        "hidden-limit",
        "hidden-suggestion",
        "limit-beside-resolver-error",
        "errors-of-strings",
        "error-without-message",
        "error-with-null-message",
        "errors-object",
        "errors-number",
        "error-with-malformed-location",
        "error-with-malformed-path",
    ],
)
def test_graphql_failure_is_reported_by_its_check(ctx, response_factory, mode, payload, expected):
    case = _make_graphql_case_with_mode(_books_schema(ctx), mode)
    response = response_factory.core(content=json.dumps(payload).encode())
    check_ctx = check_context()
    raised = {}
    for check in GRAPHQL_RESPONSE_CHECKS:
        try:
            check(check_ctx, response, case)
        except Failure as exc:
            raised[check.__name__] = type(exc)
    assert raised == expected


@strawberry.type
class LimitedNode:
    id: int = 1

    @strawberry.field
    def child(self) -> "LimitedNode":
        return LimitedNode()


@strawberry.type(name="Query")
class LimitedQuery:
    @strawberry.field
    def node(self) -> LimitedNode:
        return LimitedNode()


@pytest.mark.parametrize(
    ("extension", "query", "error"),
    [
        pytest.param(
            lambda: QueryDepthLimiter(max_depth=2),
            "{ node { child { child { id } } } }",
            {
                "message": "'anonymous' exceeds maximum operation depth of 2",
                "locations": [{"line": 1, "column": 26}],
            },
            id="depth",
        ),
        pytest.param(
            lambda: MaxAliasesLimiter(max_alias_count=1),
            "{ a: node { id } b: node { id } }",
            {"message": "2 aliases found. Allowed: 1"},
            id="aliases",
        ),
        pytest.param(
            lambda: MaxTokensLimiter(max_token_count=5),
            "{ node { child { id } } }",
            {
                "message": "Syntax Error: Document contains more than 5 tokens. Parsing aborted.",
                "locations": [{"line": 1, "column": 18}],
            },
            id="tokens",
        ),
    ],
)
def test_limit_rejection_of_valid_query_is_not_a_failure(ctx, extension, query, error):
    # The limits also reject the introspection query, so the schema comes from an unlimited copy
    schema = schemathesis.graphql.from_url(ctx.graphql.apps.from_schema(strawberry.Schema(LimitedQuery)).schema_url)
    limited = ctx.graphql.apps.from_schema(strawberry.Schema(LimitedQuery, extensions=[extension]))
    case = _make_graphql_case_with_mode(schema, GenerationMode.POSITIVE, operation=schema["Query"]["node"], body=query)
    assert case.call_and_validate(base_url=limited.base_url).json() == {"data": None, "errors": [error]}


def test_negative_mode_resolver_rejection_marked_by_extensions(ctx):
    # A resolver that rejects bad input reports a `path`, so only its `extensions` tell a rejection from a crash.
    @strawberry.type
    class Book:
        title: str

    @strawberry.type
    class Query:
        @strawberry.field
        def bookByTitle(self, title: str) -> Book:
            raise GraphQLError("Title must not be empty", extensions={"code": "BAD_USER_INPUT"})

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    schema = schemathesis.graphql.from_url(api.schema_url)
    case = _make_graphql_case_with_mode(
        schema,
        GenerationMode.NEGATIVE,
        operation=schema["Query"]["bookByTitle"],
        body='{ bookByTitle(title: "") { title } }',
    )

    assert case.call_and_validate().json()["errors"][0]["path"] == ["bookByTitle"]


def test_not_a_server_error_graphql_positive_mode_server_side_extensions_code_raises(ctx, response_factory):
    schema = _books_schema(ctx)
    case = _make_graphql_case_with_mode(schema, GenerationMode.POSITIVE)
    response = response_factory.requests(
        content=json.dumps(
            {
                "data": None,
                "errors": [
                    {
                        "message": "Internal error in resolver",
                        "path": ["addBook"],
                        "extensions": {"code": "INTERNAL_SERVER_ERROR"},
                    }
                ],
            }
        ).encode()
    )
    check_ctx = check_context()

    with pytest.raises(GraphQLServerError, match="Internal error in resolver"):
        not_a_server_error(check_ctx, response, case)


@pytest.mark.parametrize(
    ("description", "suffix"),
    [("Negative test case", "\nNegative test case"), ("", "")],
    ids=["with-description", "without-description"],
)
def test_negative_data_rejection_graphql_includes_description(ctx, response_factory, description, suffix):
    schema = _books_schema(ctx)
    case = _make_graphql_case_with_mode(schema, GenerationMode.NEGATIVE, description=description)
    response = response_factory.core(content=json.dumps({"data": {"addBook": {"id": "1"}}}).encode())
    check_ctx = check_context()

    with pytest.raises(AcceptedNegativeData) as exc_info:
        negative_data_rejection(check_ctx, response, case)

    failure = exc_info.value
    assert (failure.operation, failure.message, failure.status_code, failure.expected_statuses) == (
        "Mutation.addBook",
        f"Invalid data should have been rejected by GraphQL schema validation{suffix}",
        200,
        [],
    )


@pytest.mark.parametrize(
    ("payload", "failure", "message"),
    [
        ([], UnexpectedGraphQLResponse, "GraphQL response is not a JSON object"),
        (CLIENT_ERROR, GraphQLClientError, "Field 'addBook' argument 'title' is required"),
        (RESOLVER_ERROR, GraphQLServerError, "Internal error in resolver"),
        (
            {
                "data": None,
                "errors": [{"message": "Cannot return null for non-nullable field Book.id.", "path": ["x"]}],
            },
            GraphQLSchemaViolation,
            "Cannot return null for non-nullable field Book.id.",
        ),
    ],
    ids=["non-object", "client-error", "server-error", "schema-violation"],
)
def test_validate_graphql_response_failure(ctx, payload, failure, message):
    case = _books_schema(ctx)["Mutation"]["addBook"].Case()
    with pytest.raises(failure) as exc:
        validate_graphql_response(case, payload)
    assert (exc.value.operation, exc.value.message) == ("Mutation.addBook", message)


def test_validate_graphql_response_accepts_empty_errors(ctx):
    case = _books_schema(ctx)["Mutation"]["addBook"].Case()
    assert validate_graphql_response(case, {"data": {"addBook": None}, "errors": []}) is None


def test_response_nested_too_deeply(ctx, app_runner):
    app = Flask(__name__)

    @app.route("/graphql", methods=["GET", "POST"])
    def endpoint():
        return Response(f'{{"data": {DEEPLY_NESTED_ARRAY}}}', content_type="application/json")

    schema = ctx.graphql.load_sdl("type Query { user(id: ID!): User } type User { id: ID! }")
    schema.config.update(base_url=app_runner.openapi_url(app, path="/graphql"))
    stream = EventStream(schema, phases=[PhaseName.FUZZING], max_examples=1).execute()

    assert [str(event.value) for event in stream.find_all(NonFatalError)] == ["JSON is nested too deeply to parse"]


# A 5xx is reported by its status, so its body is not checked as GraphQL.
def test_non_json_response_body_is_checked_only_below_500(ctx, response_factory):
    case = _books_schema(ctx)["Mutation"]["addBook"].Case()
    server_error = response_factory.requests(status_code=500, content=b"oops", content_type="text/plain")
    assert response_schema_conformance(check_context(), server_error, case) is None
    success = response_factory.requests(status_code=200, content=b"oops", content_type="text/plain")
    with pytest.raises(MalformedJson, match="JSON deserialization error") as exc:
        response_schema_conformance(check_context(), success, case)
    assert exc.value.operation == "Mutation.addBook"


def test_positive_data_acceptance_graphql_without_meta(ctx, response_factory):
    schema = _books_schema(ctx)
    case = schema["Mutation"]["addBook"].Case()
    response = response_factory.core(content=json.dumps(CLIENT_ERROR).encode())
    check_ctx = check_context()

    # Without meta, a rejection counts as a rejected positive case.
    with pytest.raises(GraphQLClientError):
        positive_data_acceptance(check_ctx, response, case)


@pytest.mark.parametrize(
    "charset", ["bogus-xyz", "undefined", "ab\x00cd"], ids=["unknown-charset", "undefined-codec", "nul-in-charset"]
)
def test_not_a_server_error_graphql_bad_charset(ctx, response_factory, charset):
    # A response lying about its charset over valid GraphQL JSON must validate normally, not crash.
    schema = _books_schema(ctx)
    case = schema["Mutation"]["addBook"].Case()
    response = response_factory.core(
        content=json.dumps({"data": {"addBook": {"id": "1"}}}).encode(),
        content_type=f"application/json; charset={charset}",
        encoding=charset,
    )
    check_ctx = check_context()

    assert not_a_server_error(check_ctx, response, case) is None


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b'{"data": {"getBooks": []}}', CallOutcome.ACCEPTED),
        (b'{"data": null, "errors": [{"message": "Boom", "path": ["getBooks"]}]}', CallOutcome.REJECTED),
        (b'{"data": {"getBooks": []}, "errors": [{"message": "Boom"}]}', CallOutcome.REJECTED),
        (b'{"data": null}', CallOutcome.REJECTED),
        (b'{"data": {"getBooks": []}, "errors": []}', CallOutcome.ACCEPTED),
        (b"INTERNAL SERVER ERROR", CallOutcome.UNINFORMATIVE),
        (b"[]", CallOutcome.UNINFORMATIVE),
        (b'{"data": null, "errors": 1}', CallOutcome.REJECTED),
    ],
    ids=[
        "data",
        "errors",
        "partial-data",
        "null-data",
        "empty-errors",
        "not-a-graphql-response",
        "non-object",
        "malformed-errors",
    ],
)
def test_classify_call_outcome(ctx, response_factory, content, expected):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    assert case.operation.schema.classify_call_outcome(case, response_factory.requests(content=content)) is expected


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_classify_call_outcome_ignores_uninformative_responses(ctx, response_factory, status_code):
    case = _books_schema(ctx)["Query"]["getBooks"].Case()
    response = response_factory.requests(status_code=status_code, content=b'{"errors": [{"message": "Nope"}]}')
    assert case.operation.schema.classify_call_outcome(case, response) is CallOutcome.UNINFORMATIVE
