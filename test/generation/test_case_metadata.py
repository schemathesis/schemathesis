import pytest
from flask import jsonify, request
from hypothesis import Phase
from hypothesis import strategies as st
from requests.structures import CaseInsensitiveDict

from schemathesis.core.mutations import OperatorKind
from schemathesis.core.parameters import DelimitedValue, ParameterLocation
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import (
    MEDIA_TYPE_PROBES,
    CaseMetadata,
    ComponentInfo,
    ExamplesPhaseData,
    FuzzingPhaseData,
    GenerationInfo,
    PhaseInfo,
    TestPhase,
    coverage_scenario,
)
from schemathesis.resources import PoolDraw
from schemathesis.specs.openapi.checks import ignored_auth
from schemathesis.specs.openapi.negative.mutations import Mutation, MutationChannel
from test.utils import bounding_box_operation, find_first, run_given


def make_negative_meta(location, parameter=None, description="Test mutation"):
    return CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.NEGATIVE),
        components={location: ComponentInfo(mode=GenerationMode.NEGATIVE)},
        phase=PhaseInfo(
            name=TestPhase.FUZZING,
            data=FuzzingPhaseData(
                description=description,
                parameter=parameter,
                parameter_location=location,
                location=f"/properties/{parameter}" if parameter else None,
            ),
        ),
    )


def make_positive_meta(location):
    return CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.POSITIVE),
        components={location: ComponentInfo(mode=GenerationMode.POSITIVE)},
        phase=PhaseInfo(
            name=TestPhase.EXAMPLES,
            data=ExamplesPhaseData(None, None, None, None),
        ),
    )


@pytest.fixture
def simple_schema():
    return {
        "openapi": "3.0.0",
        "info": {"title": "Test", "version": "1.0.0"},
        "paths": {
            "/items": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["id"],
                                    "properties": {
                                        "id": {"type": "string"},
                                        "name": {"type": "string"},
                                    },
                                    "additionalProperties": False,
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }


@pytest.fixture
def simple_operation(ctx, simple_schema):
    schema = ctx.openapi.load_schema(simple_schema["paths"], version=simple_schema["openapi"])
    return schema["/items"]["POST"]


def test_direct_assignment_marks_dirty_and_revalidates(simple_operation):
    meta = make_negative_meta(ParameterLocation.BODY, "id", "Missing required property")

    case = simple_operation.Case(
        body={},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    case.body = {"id": "test-123"}
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_probe_metadata_stays_as_sent(ctx):
    # Reporters read recorded cases on other threads; a sent case revalidating there races the worker.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"basicAuth": []}],
                    "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})],
                }
            }
        },
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )

    @app.route("/items")
    def items():
        if request.authorization is None or request.authorization.password != "pass":
            return jsonify({}), 401
        return jsonify([])

    schema = ctx.openapi.load_app_schema(app)
    case = schema["/items"]["GET"].Case(query={"limit": 1}, _meta=make_positive_meta(ParameterLocation.QUERY))
    transport_kwargs = {"auth": ("user", "pass")}
    response = case.call(**transport_kwargs)
    recorder = ScenarioRecorder(label="GET /items")
    recorder.record_case(case=case)

    case.validate_response(response, checks=[ignored_auth], transport_kwargs=transport_kwargs, recorder=recorder)

    probes = [node.value for node in recorder.cases.values() if node.parent_id == case.id]
    assert len(probes) == 2
    for probe in probes:
        probe.query["limit"] = "many"
        assert probe.meta.generation.mode == GenerationMode.POSITIVE


def test_inplace_modification_detected_and_revalidated(simple_operation):
    meta = make_negative_meta(ParameterLocation.BODY, "id", "Missing required property")

    case = simple_operation.Case(
        body={},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    case.body["id"] = "test-456"
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_making_valid_case_invalid_detected(simple_operation):
    meta = make_positive_meta(ParameterLocation.BODY)

    case = simple_operation.Case(
        body={"id": "valid"},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.POSITIVE
    case.body["invalid_extra"] = "not allowed"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE


def test_no_metadata_no_crash(simple_operation):
    case = simple_operation.Case(
        body={"id": "test"},
        media_type="application/json",
        _meta=None,
    )

    case.body["name"] = "test-name"
    assert case.meta is None
    assert case.generation_mode is None


def test_generation_mode_follows_edits(simple_operation):
    case = simple_operation.Case(
        body={},
        media_type="application/json",
        _meta=make_negative_meta(ParameterLocation.BODY, "id", "Missing required property"),
    )

    assert case.generation_mode == GenerationMode.NEGATIVE
    case.body["id"] = "fixed"
    assert case.generation_mode == GenerationMode.POSITIVE


@pytest.mark.hypothesis_nested
def test_body_under_undeclared_media_type_becomes_negative(simple_operation):
    @run_given(case=simple_operation.as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=1)
    def test(case):
        case.media_type = "text/plain"
        case.body = {"id": "valid"}
        assert case.meta.generation.mode == GenerationMode.NEGATIVE


def test_nested_dict_modification_detected(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["config"],
                    "properties": {
                        "config": {
                            "type": "object",
                            "properties": {
                                "enabled": {"type": "boolean"},
                            },
                        },
                    },
                    "additionalProperties": False,
                }
            ),
        },
    )

    meta = make_positive_meta(ParameterLocation.BODY)

    case = operation.Case(
        body={"config": {"enabled": True}},
        media_type="application/json",
        _meta=meta,
    )

    case.body["extra"] = "not allowed"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE


def test_hook_modifies_query_with_prefix_items_revalidates(ctx):
    # OpenAPI 3.1 query schemas with `prefixItems` must not crash Draft 2020-12 revalidation.
    operation = bounding_box_operation(ctx)

    meta = make_positive_meta(ParameterLocation.QUERY)
    case = operation.Case(
        query={"box": [0, 0, 1, 1]},
        _meta=meta,
    )

    # Reassigning the container, as a hook does, triggers revalidation.
    case.query = {"box": [0, 0, 1, 1]}
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_hook_self_assigns_stringified_query_keeps_positive(ctx):
    # See GH-4101: stringified query values validate against the typed snapshot, so a no-op reassignment stays POSITIVE.
    schema = ctx.openapi.load_schema(
        {
            "/point": {
                "parameters": [
                    ctx.openapi.parameter("query", "lat", {"type": "number", "minimum": -90, "maximum": 90}),
                    ctx.openapi.parameter("query", "lon", {"type": "number", "minimum": -180, "maximum": 180}),
                ],
                "get": {},
            },
        },
        version="3.1.0",
    )
    operation = schema["/point"]["GET"]

    meta = make_positive_meta(ParameterLocation.QUERY)
    meta.raw_containers[ParameterLocation.QUERY] = {"lat": 0, "lon": 0}
    case = operation.Case(
        query={"lat": "0", "lon": "0"},
        _meta=meta,
    )

    case.query = case.query
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_hook_adds_required_field_metadata_updates(ctx):
    # See GH-3073
    operation = ctx.openapi.load_operation(
        "POST /locations",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["name", "address_id"],
                    "properties": {
                        "name": {
                            "type": "string",
                            "pattern": "^[A-Za-z]{4,254}$",
                            "minLength": 4,
                        },
                        "address_id": {
                            "type": "string",
                            "format": "uuid",
                        },
                        "purpose": {"type": "string", "default": ""},
                        "costs": {"type": "number", "default": 0},
                        "revenue": {"type": "number", "default": 0},
                        "debt": {"type": "number", "default": 0},
                    },
                    "additionalProperties": False,
                }
            ),
            "responses": {"201": {"description": "Created"}},
        },
    )

    meta = make_negative_meta(ParameterLocation.BODY, "address_id", "Required property removed")

    case = operation.Case(
        body={"name": "ABCD", "costs": 0, "debt": 0, "revenue": 0, "purpose": ""},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    case.body["address_id"] = "9d0b8c88-a4aa-42b6-9a12-d0e4919c924f"

    updated_meta = case.meta
    assert updated_meta.generation.mode == GenerationMode.POSITIVE
    assert updated_meta.components[ParameterLocation.BODY].mode == GenerationMode.POSITIVE


@pytest.mark.hypothesis_nested
def test_before_call_hook_with_negative_cases(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["id"],
                            "properties": {
                                "id": {"type": "string"},
                            },
                            "additionalProperties": False,
                        }
                    ),
                }
            }
        }
    )
    operation = schema["/items"]["POST"]

    @schema.hook
    def before_generate_body(context, strategy):
        return st.just({})

    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    @run_given(case=strategy, max_examples=3, phases=[Phase.generate])
    def test_case(case):
        if case.meta and isinstance(case.body, dict):
            initial_mode = case.meta.generation.mode

            case.body["id"] = "hook-added-id"

            assert case.meta.generation.mode == GenerationMode.POSITIVE
            if initial_mode == GenerationMode.NEGATIVE:
                assert case.meta.components[ParameterLocation.BODY].mode == GenerationMode.POSITIVE


@pytest.mark.hypothesis_nested
def test_map_case_hook_with_metadata(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/users/{user_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string", "pattern": "^[0-9]+$"})],
                }
            }
        }
    )
    operation = schema["/users/{user_id}"]["GET"]

    @schema.hook
    def map_case(ctx, case):
        if case.path_parameters.get("user_id"):
            case.path_parameters["user_id"] = "999"
        return case

    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    @run_given(case=strategy, max_examples=3, phases=[Phase.generate])
    def test_case(case):
        assert case.meta.components[ParameterLocation.PATH].mode == GenerationMode.POSITIVE


def test_query_parameter_modification_revalidates(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users",
        {
            "parameters": [ctx.openapi.parameter("query", "include_deleted", {"type": "boolean"}, required=None)],
        },
    )

    meta = make_negative_meta(ParameterLocation.QUERY, "include_deleted", "Invalid type")

    case = operation.Case(
        query={"include_deleted": "not-a-boolean"},
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    case.query["include_deleted"] = True
    assert case.meta.generation.mode == GenerationMode.POSITIVE
    assert case.meta.components[ParameterLocation.QUERY].mode == GenerationMode.POSITIVE


def test_pipe_delimited_query_parameters_revalidate_after_edit(ctx):
    parameters = [
        {
            "name": name,
            "in": "query",
            "required": True,
            "style": "pipeDelimited",
            "explode": False,
            "schema": {"type": "array", "items": {"type": "string"}, "minItems": 2},
        }
        for name in ("tags", "labels")
    ]
    operation = ctx.openapi.load_operation("GET /items", {"parameters": parameters})
    case = find_first(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1)

    assert case.meta.components[ParameterLocation.QUERY].mode == GenerationMode.POSITIVE
    case.query["unknown"] = "x"
    assert case.meta.components[ParameterLocation.QUERY].mode == GenerationMode.NEGATIVE


@pytest.mark.parametrize("query", [None, {"id": "abc"}], ids=["none", "wrong-type"])
def test_replacing_query_container_revalidates_as_negative(ctx, query):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})],
        },
    )
    case = find_first(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1)
    case.query = query
    assert case.meta.components[ParameterLocation.QUERY].mode == GenerationMode.NEGATIVE


@pytest.mark.parametrize("location", ["query", "header", "cookie"])
def test_removing_optional_parameters_keeps_case_positive(ctx, location):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [ctx.openapi.parameter(location, "key", {"type": "string", "enum": ["a"]}, required=False)]},
    )
    case = find_first(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1)
    setattr(case, ParameterLocation(location).container_name, None)
    assert case.generation_mode == GenerationMode.POSITIVE


def test_header_case_insensitive_dict_hash(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users",
        {
            "parameters": [ctx.openapi.parameter("header", "X-API-Version", {"type": "string"})],
        },
    )

    meta = make_positive_meta(ParameterLocation.HEADER)

    case = operation.Case(
        headers=CaseInsensitiveDict({"X-API-Version": "v1"}),
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.POSITIVE
    case.headers["X-Custom"] = "value"
    # Metadata access after the change must not crash.
    _ = case.meta.generation.mode


@pytest.fixture
def header_operation(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("header", "authorization", {"type": "string"}, required=None),
                ctx.openapi.parameter("header", "x-count", {"type": "string", "pattern": "^[0-9]+$"}),
            ],
        },
    )
    return operation


@pytest.mark.parametrize("name", ["Authorization", "X-Other"], ids=["declared-in-other-case", "undeclared"])
def test_header_added_by_hook_keeps_case_positive(header_operation, name):
    case = find_first(
        header_operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1
    )
    case.headers = case.headers or {}
    case.headers[name] = "Bearer token"
    assert case.meta.generation.mode == GenerationMode.POSITIVE
    assert case.meta.components[ParameterLocation.HEADER].mode == GenerationMode.POSITIVE


@pytest.mark.parametrize(
    "headers",
    [{"X-Count": "abc"}, {"Authorization": "Bearer token"}],
    ids=["invalid-value", "missing-required"],
)
def test_header_replaced_by_hook_with_invalid_value_is_negative(header_operation, headers):
    case = find_first(
        header_operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1
    )
    case.headers = headers
    assert case.meta.generation.mode == GenerationMode.NEGATIVE


def test_derived_case_revalidation_leaves_original_metadata_intact(header_operation):
    case = find_first(
        header_operation.as_strategy(generation_mode=GenerationMode.POSITIVE), lambda case: True, max_examples=1
    )
    meta = case.meta
    derived = case.derive(headers=CaseInsensitiveDict({"X-Count": "abc"}))
    assert derived.meta.generation.mode == GenerationMode.NEGATIVE
    assert meta.generation.mode == GenerationMode.POSITIVE
    assert not meta.is_dirty()


def test_derived_case_keeps_mode_of_value_changed_by_hook(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer", "minimum": 5}, required=True)]},
    )
    case = next(
        operation.schema.iter_coverage_cases(
            operation,
            generation_modes=[GenerationMode.POSITIVE],
            generation_config=operation.schema.config.generation,
        )
    )
    case.query["limit"] = "1"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    assert case.derive().meta.generation.mode == GenerationMode.NEGATIVE


@pytest.fixture
def json_body_operation(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["name"],
                    "properties": {"name": {"type": "string"}},
                }
            ),
            "responses": {"201": {"description": "Created"}},
        },
    )
    return operation


def test_content_type_probe_stays_negative_when_a_hook_adds_a_header(json_body_operation):
    schema = json_body_operation.schema
    cases = schema.iter_coverage_cases(
        json_body_operation, generation_modes=[GenerationMode.NEGATIVE], generation_config=schema.config.generation
    )
    probes = [case for case in cases if coverage_scenario(case) in MEDIA_TYPE_PROBES]
    assert {coverage_scenario(case) for case in probes} == MEDIA_TYPE_PROBES
    for case in probes:
        case.headers["X-Test-Mode"] = "true"
        assert case.meta.generation.mode == GenerationMode.NEGATIVE
        assert case.meta.components[ParameterLocation.HEADER].mode == GenerationMode.NEGATIVE


def test_case_hash_is_case_insensitive_for_headers(ctx):
    operation = ctx.openapi.load_operation("GET /users")

    lower_case = operation.Case(headers={"x-token": "a"})
    upper_case = operation.Case(headers={"X-Token": "a"})

    assert lower_case == upper_case
    assert len({lower_case, upper_case}) == 1


def test_path_parameter_modification_revalidates(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users/{user_id}",
        {
            "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string", "pattern": "^[0-9]+$"})],
        },
    )

    meta = make_negative_meta(ParameterLocation.PATH, "user_id", "Invalid pattern")

    case = operation.Case(
        path_parameters={"user_id": "not-a-number"},
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE
    case.path_parameters["user_id"] = "12345"
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_multiple_components_modified_all_revalidate(ctx):
    operation = ctx.openapi.load_operation(
        "POST /users/{user_id}",
        {
            "parameters": [ctx.openapi.parameter("path", "user_id", {"type": "string", "pattern": "^[0-9]+$"})],
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["email"],
                    "properties": {
                        "email": {"type": "string", "format": "email"},
                        "name": {"type": "string", "minLength": 2},
                    },
                    "additionalProperties": False,
                }
            ),
        },
    )

    meta = CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.NEGATIVE),
        components={
            ParameterLocation.PATH: ComponentInfo(mode=GenerationMode.NEGATIVE),
            ParameterLocation.BODY: ComponentInfo(mode=GenerationMode.NEGATIVE),
        },
        phase=PhaseInfo(
            name=TestPhase.FUZZING,
            data=FuzzingPhaseData("Multiple invalid fields", None, None, None),
        ),
    )

    case = operation.Case(
        path_parameters={"user_id": "abc"},
        body={"extra": "field"},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.NEGATIVE

    case.path_parameters["user_id"] = "123"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE

    case.body = {"email": "test@example.com", "name": "John"}
    assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_chained_modifications_all_tracked(simple_operation):
    meta = make_positive_meta(ParameterLocation.BODY)

    case = simple_operation.Case(
        body={"id": "test@example.com"},
        media_type="application/json",
        _meta=meta,
    )

    assert case.meta.generation.mode == GenerationMode.POSITIVE

    case.body["invalid"] = "field"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE

    del case.body["invalid"]
    assert case.meta.generation.mode == GenerationMode.POSITIVE

    case.body["name"] = "Alice"
    assert case.meta.generation.mode == GenerationMode.POSITIVE

    # `additionalProperties: false` rejects the extra key.
    case.body["extra_field"] = "invalid"
    assert case.meta.generation.mode == GenerationMode.NEGATIVE


@pytest.mark.hypothesis_nested
def test_graphql_schema_ignores_modifications(ctx):
    graphql_schema = """
type User {
  id: ID!
  name: String!
}

type Query {
  user(id: ID!): User
}
"""

    schema = ctx.graphql.load_sdl(graphql_schema)
    operation = schema["Query"]["user"]

    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=5, phases=[Phase.generate])
    def test_case(case):
        assert case.meta is not None
        assert case.meta.generation.mode == GenerationMode.POSITIVE

        case.body = '{"query": "invalid syntax {{{"}'
        # GraphQL schemas skip validation, so the mode stays POSITIVE.
        assert case.meta.generation.mode == GenerationMode.POSITIVE


def test_case_without_metadata_no_crash(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "required": ["id"],
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                    },
                }
            ),
        },
    )

    # Cases built by users have no metadata.
    case = operation.Case(
        body={"id": "test"},
        media_type="application/json",
    )

    assert case.meta is None
    case.body["name"] = "Test Item"
    assert case.meta is None
    case.body = {"id": "updated"}
    assert case.meta is None
    case.query = {"filter": "active"}
    assert case.meta is None
    case.headers["X-Custom"] = "value"
    assert case.meta is None


def test_revalidation_with_openapi_30_boolean_exclusive_minimum(ctx):
    # OpenAPI 3.0 allows a boolean `exclusiveMinimum`; revalidation must use the 3.0 validator, not a newer draft.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "Pitch": {
                            "type": "number",
                            "minimum": 0,
                            "exclusiveMinimum": True,
                        }
                    },
                }
            ),
        },
    )

    meta = make_positive_meta(ParameterLocation.BODY)

    case = operation.Case(
        body={"Pitch": 5},
        media_type="application/json",
        _meta=meta,
    )

    case.body = {"Pitch": 10}

    assert case.meta.components[ParameterLocation.BODY].mode == GenerationMode.POSITIVE


def test_case_metadata_round_trip_preserves_fuzzing_mutations():
    # xdist controller recorders rebuild metadata from dicts, so `mutations` must survive serialization.
    mutation = Mutation(
        path=("user", "email"),
        parameter_location=ParameterLocation.BODY,
        schema_pointer="/properties/user/properties/email",
        channel=MutationChannel.VALUE,
        operator=OperatorKind.VALUE_VIOLATOR,
        keywords=("format:email",),
        parameter="email",
        original_value="user@example.com",
        new_value="useratexample.com",
    )
    meta = CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.NEGATIVE),
        components={ParameterLocation.BODY: ComponentInfo(mode=GenerationMode.NEGATIVE)},
        phase=PhaseInfo(
            name=TestPhase.FUZZING,
            data=FuzzingPhaseData(
                description="Violates `format:email`",
                parameter="email",
                parameter_location=ParameterLocation.BODY,
                location="/properties/user/properties/email",
                mutations=(mutation,),
            ),
        ),
    )

    restored = CaseMetadata.from_dict(meta.to_dict())

    assert restored.phase.data.mutations == (mutation,)


@pytest.mark.parametrize("value", ["2", DelimitedValue("a b,c", "a%20b,c")], ids=["text", "joined-array"])
def test_case_metadata_round_trip_preserves_pool_draw_provenance(value):
    draw = PoolDraw(
        "path", "order_id", "Order", "id", "POST /orders/{order_id}/notes", 201, "alice", True, {"page": value}
    )
    meta = CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.POSITIVE),
        components={},
        phase=PhaseInfo(name=TestPhase.FUZZING, data=FuzzingPhaseData("", None, None, None)),
        pool_draws=(draw,),
    )

    assert CaseMetadata.from_dict(meta.to_dict()).pool_draws == (draw,)
