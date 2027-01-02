import datetime
import json
import re
import sys
import threading

import pytest
import requests
import yaml
from flask import Flask, jsonify, request
from jsonschema_rs import Draft4Validator

import schemathesis
from schemathesis import Case
from schemathesis.checks import not_a_server_error
from schemathesis.config import ChecksConfig, ConfigError, DynamicTokenAuthConfig, SchemathesisConfig
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.failures import AcceptedNegativeData, Failure, FailureGroup, MalformedJson
from schemathesis.core.mutations import MutationMetadata, OperatorKind
from schemathesis.core.parameters import LOCATION_TO_CONTAINER, EncodedPath, ParameterLocation
from schemathesis.core.transforms import deepclone
from schemathesis.core.transport import Response
from schemathesis.engine import events
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    CoveragePhaseData,
    CoverageScenario,
    FuzzingPhaseData,
    GenerationInfo,
    PhaseInfo,
    StatefulPhaseData,
    TestPhase,
)
from schemathesis.generation.overrides import Override
from schemathesis.openapi.checks import (
    AllowHeaderMismatch,
    ContentDeserializationError,
    DiscriminatorMismatch,
    JsonSchemaError,
    MalformedMediaType,
    MissingContentType,
    MissingHeaderNotRejected,
    MissingHeaders,
    RejectedPositiveData,
    UndefinedContentType,
    UndefinedStatusCode,
    UnsupportedMethodResponse,
    UseAfterFree,
)
from schemathesis.specs.openapi.checks import (
    ResourcePath,
    _additional_properties_hint,
    _coerce_header_value,
    _is_prefix_operation,
    allow_header_conformance,
    content_type_conformance,
    ensure_resource_availability,
    missing_required_header,
    negative_data_rejection,
    positive_data_acceptance,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
    unsupported_method,
    use_after_free,
)
from schemathesis.specs.openapi.negative.mutations import Mutation, MutationChannel
from schemathesis.specs.openapi.validation import _check_discriminator
from test.apps import builders
from test.utils import EventStream, check_context, make_case, run_given, shared_branches


@pytest.mark.parametrize(
    ("lhs", "lhs_vars", "rhs", "rhs_vars", "expected"),
    [
        ("/users/123", {}, "/users/123", {}, True),
        ("/users/123", {}, "/users/456", {}, False),
        # Different variable names
        ("/users/{id}", {"id": "123"}, "/users/{user_id}", {"user_id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{user_id}", {"user_id": "456"}, False),
        # Singular vs. plural
        ("/user/{id}", {"id": "123"}, "/users/{id}", {"id": "123"}, True),
        ("/user/{id}", {"id": "123"}, "/users/{id}", {"id": "456"}, False),
        ("/users/{id}", {"id": "123"}, "/user/{id}", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/user/{id}", {"id": "456"}, False),
        ("/users/{id}/", {"id": "123"}, "/users/{id}", {"id": "123"}, True),
        ("/users/{id}/", {"id": "123"}, "/users/{id}", {"id": "456"}, False),
        ("/users/{id}", {"id": "123"}, "/users/{id}/", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{id}/", {"id": "456"}, False),
        ("/users/", {}, "/users", {}, True),
        ("/users", {}, "/users/", {}, True),
        ("", {}, "", {}, True),
        ("", {}, "/", {}, True),
        ("/", {}, "", {}, True),
        ("/users/{id}", {"id": "123"}, "/products/{id}", {"id": "456"}, False),
        ("/users/{id}", {"id": "123"}, "/users/{name}", {"name": "John"}, False),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details", {"id": "456"}, False),
        ("/users/{id}", {"id": "123"}, "/users/{id}/{name}", {"id": "123", "name": "John"}, True),
        (
            "/users/{id}",
            {"id": "123"},
            "/users/{id}/{name}/{email}",
            {"id": "123", "name": "John", "email": "john@example.com"},
            True,
        ),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details", {"id": 123}, True),
        ("/users/{id}", {"id": 123}, "/users/{id}/details", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details/view", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details/view", {"id": "456"}, False),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details/view/edit", {"id": "123"}, True),
        ("/users/{id}", {"id": "123"}, "/users/{id}/details/view/edit", {"id": "456"}, False),
        ("/one/two/three/four/{id}", {"id": "123"}, "/users/{id}/details", {"id": "456"}, False),
    ],
)
def test_is_prefix_operation(lhs, lhs_vars, rhs, rhs_vars, expected):
    assert _is_prefix_operation(ResourcePath(lhs, lhs_vars), ResourcePath(rhs, rhs_vars)) == expected


def build_metadata(
    path_parameters=None,
    query=None,
    headers=None,
    cookies=None,
    body=None,
    generation_modes=(GenerationMode.POSITIVE,),
    description="",
    parameter=None,
    parameter_location=None,
    location=None,
    mutations=None,
    phase=TestPhase.FUZZING,
):
    # Pair a type-mutation description with the mutation record the engine attaches to such a case.
    if mutations is None:
        mutations = ()
        if description.startswith("Invalid type") and parameter is not None:
            mutations = (
                Mutation(
                    path=(parameter,),
                    parameter_location=parameter_location or ParameterLocation.QUERY,
                    schema_pointer=f"/properties/{parameter}",
                    channel=MutationChannel.SCHEMA,
                    operator=OperatorKind.CHANGE_TYPE,
                    keywords=("type",),
                    parameter=parameter,
                    original_value=None,
                    new_value=None,
                ),
            )
    elif not description:
        # Derive the description from the mutations, as the engine does.
        description = MutationMetadata(mutations=mutations).description
    return CaseMetadata(
        generation=GenerationInfo(
            time=0.1,
            mode=generation_modes[0],
        ),
        components={
            kind: ComponentInfo(mode=value)
            for kind, value in [
                (ParameterLocation.QUERY, query),
                (ParameterLocation.PATH, path_parameters),
                (ParameterLocation.HEADER, headers),
                (ParameterLocation.COOKIE, cookies),
                (ParameterLocation.BODY, body),
            ]
            if value is not None
        },
        phase=PhaseInfo(
            name=phase,
            data=(StatefulPhaseData if phase == TestPhase.STATEFUL else FuzzingPhaseData)(
                description=description,
                parameter=parameter,
                parameter_location=parameter_location,
                location=location,
                mutations=mutations,
            ),
        ),
    )


def _assert_rejection(case, response, *, reported, context=None):
    context = check_context() if context is None else context
    if reported:
        with pytest.raises(AcceptedNegativeData):
            negative_data_rejection(context, response, case)
    else:
        assert negative_data_rejection(context, response, case) is None


def _assert_path_rejection(ctx, response_factory, path, parameters, values, *, reported, version="3.0.2"):
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": parameters}, version=version)
    case = operation.Case(
        _meta=build_metadata(path_parameters=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        path_parameters=values,
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


def sample_paths():
    return {
        "/test": {
            "post": {
                "parameters": [
                    {
                        "name": "key",
                        "in": "query",
                        "schema": {"type": "integer", "minimum": 5},
                    },
                    {
                        "name": "X-Key",
                        "in": "header",
                        "schema": {"type": "integer", "minimum": 5},
                    },
                ]
            }
        }
    }


@pytest.fixture
def sample_raw_schema(ctx):
    return ctx.openapi.build_schema(sample_paths())


@pytest.fixture
def sample_schema(ctx):
    return ctx.openapi.load_schema(sample_paths())


def _mutation(operator, keywords, parameter=None, location=ParameterLocation.QUERY):
    return Mutation(
        path=(parameter,) if parameter else (),
        parameter_location=location,
        schema_pointer=f"/properties/{parameter}" if parameter else "",
        channel=MutationChannel.SCHEMA if operator == OperatorKind.NEGATE_CONSTRAINTS else MutationChannel.VALUE,
        operator=operator,
        keywords=tuple(keywords),
        parameter=parameter,
        original_value=None,
        new_value=None,
    )


_ADDITIONAL_PROPERTIES_MUTATION = _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("additionalProperties",))
_BODY_MIN_LENGTH_MUTATION = _mutation(OperatorKind.VALUE_VIOLATOR, ("minLength",), parameter="field")


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # Issue #3730 reproducer: engine adds a nameless query param (`?=val`).
        pytest.param(
            {
                "query": {"key": 5, "": "0"},
                "_meta": build_metadata(
                    query=GenerationMode.NEGATIVE,
                    path_parameters=GenerationMode.NEGATIVE,
                    generation_modes=[GenerationMode.NEGATIVE],
                    parameter_location=ParameterLocation.QUERY,
                    mutations=(_ADDITIONAL_PROPERTIES_MUTATION,),
                ),
            },
            True,
            id="empty-name-query-extra-suppresses",
        ),
        pytest.param(
            {
                "query": {"key": 5, "unknown": 3},
                "_meta": build_metadata(
                    body=GenerationMode.NEGATIVE,
                    generation_modes=[GenerationMode.NEGATIVE],
                    parameter_location=ParameterLocation.BODY,
                    mutations=(_BODY_MIN_LENGTH_MUTATION,),
                ),
            },
            False,
            id="real-body-mutation-still-denies",
        ),
        # Mutating several locations leaves no single targeted location on the case.
        pytest.param(
            {
                "path_parameters": {"id": "x"},
                "query": {"key": 5, "": "null"},
                "_meta": build_metadata(
                    query=GenerationMode.NEGATIVE,
                    path_parameters=GenerationMode.NEGATIVE,
                    generation_modes=[GenerationMode.NEGATIVE],
                    mutations=(
                        _ADDITIONAL_PROPERTIES_MUTATION,
                        _mutation(
                            OperatorKind.NEGATE_CONSTRAINTS,
                            ("pattern",),
                            parameter="id",
                            location=ParameterLocation.PATH,
                        ),
                    ),
                ),
            },
            False,
            id="path-mutation-beside-query-extra-denies",
        ),
    ],
)
def test_negative_data_rejection_with_undeclared_parameters_mutations_aware(ctx, response_factory, kwargs, expected):
    operation = ctx.openapi.load_operation(
        "POST /test/{id}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "id", {"type": "integer"}),
                ctx.openapi.parameter("query", "key", {"type": "integer", "minimum": 5}, required=None),
            ]
        },
    )
    case = operation.Case(**{"path_parameters": {"id": 7}, **kwargs})
    _assert_rejection(case, response_factory.requests(), reported=not expected)


def _coverage_negative_metadata(parameter, location):
    return CaseMetadata(
        generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
        components={location: ComponentInfo(mode=GenerationMode.NEGATIVE)},
        phase=PhaseInfo(
            name=TestPhase.COVERAGE,
            data=CoveragePhaseData(
                scenario=CoverageScenario.INCORRECT_TYPE,
                description="Incorrect type",
                location=location.value,
                parameter=parameter,
                parameter_location=location,
            ),
        ),
    )


_TAG_AND_LIMIT_PARAMETERS = [
    {"name": "tag", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}},
    {"name": "limit", "in": "query", "schema": {"type": "integer"}},
    {"name": "X-Limit", "in": "header", "schema": {"type": "integer"}},
]


@pytest.mark.parametrize(
    ("parameters", "kwargs", "expected"),
    [
        pytest.param(
            _TAG_AND_LIMIT_PARAMETERS,
            {
                "query": {"tag": ["a"], "limit": "abc"},
                "_meta": _coverage_negative_metadata("limit", ParameterLocation.QUERY),
            },
            False,
            id="coverage-scalar-beside-array",
        ),
        pytest.param(
            _TAG_AND_LIMIT_PARAMETERS,
            {
                "query": {"tag": "abc", "limit": 1},
                "_meta": _coverage_negative_metadata("tag", ParameterLocation.QUERY),
            },
            True,
            id="coverage-array",
        ),
        pytest.param(
            [{"name": "title", "in": "query", "schema": {"type": "string"}}],
            {
                "query": {"title": "null", "unknown": "x"},
                "_meta": build_metadata(
                    query=GenerationMode.NEGATIVE,
                    generation_modes=[GenerationMode.NEGATIVE],
                    mutations=(_ADDITIONAL_PROPERTIES_MUTATION,),
                ),
            },
            True,
            id="null-text-for-string",
        ),
        pytest.param(
            [{"name": "filter", "in": "query", "schema": {"type": "object"}}],
            {
                "query": {"filter": "abc"},
                "_meta": build_metadata(
                    query=GenerationMode.NEGATIVE,
                    generation_modes=[GenerationMode.NEGATIVE],
                    mutations=(_mutation(OperatorKind.CHANGE_TYPE, ("type",), "filter"),),
                ),
            },
            True,
            id="object-type-mutation",
        ),
    ],
)
def test_negative_data_rejection_with_undeclared_parameters_reads_parameters_as_sent(
    ctx, response_factory, parameters, kwargs, expected
):
    operation = ctx.openapi.load_operation("GET /tags", {"parameters": parameters})
    _assert_rejection(operation.Case(**kwargs), response_factory.requests(), reported=not expected)


def _scalar_parameter_case(ctx, location, schema, value):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "parameters": [
                ctx.openapi.parameter(location.value, "flag", schema),
            ]
        },
    )
    return operation.Case(
        _meta=build_metadata(
            generation_modes=[GenerationMode.NEGATIVE],
            parameter_location=location,
            mutations=(_mutation(OperatorKind.NEGATE_CONSTRAINTS, ("additionalProperties",), location=location),),
            **{location.container_name: GenerationMode.NEGATIVE},
        ),
        **{location.container_name: {"flag": value, "unknown": "junk"}},
    )


_SCALAR_PARAMETER_LOCATIONS = [ParameterLocation.QUERY, ParameterLocation.HEADER, ParameterLocation.COOKIE]


@pytest.mark.parametrize("location", _SCALAR_PARAMETER_LOCATIONS, ids=["query", "header", "cookie"])
@pytest.mark.parametrize(
    ("schema", "value"),
    [({"type": "boolean"}, "false"), ({"type": "integer", "minimum": 1}, "1"), ({"type": "number"}, "0.5")],
    ids=["boolean", "integer", "number"],
)
def test_negative_data_rejection_ignores_extras_next_to_scalar_wire_value(
    ctx, response_factory, location, schema, value
):
    # Scalars reach the check already as the text the wire sends.
    case = _scalar_parameter_case(ctx, location, schema, value)
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


@pytest.mark.parametrize("location", _SCALAR_PARAMETER_LOCATIONS, ids=["query", "header", "cookie"])
@pytest.mark.parametrize(
    ("schema", "value"),
    [({"type": "boolean"}, "maybe"), ({"type": "integer", "minimum": 1}, "0"), ({"type": "number"}, "half")],
    ids=["boolean", "integer", "number"],
)
def test_negative_data_rejection_reports_invalid_scalar_next_to_extras(ctx, response_factory, location, schema, value):
    case = _scalar_parameter_case(ctx, location, schema, value)
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


_INTEGER_REFERENCE = {"$ref": "#/components/schemas/Integer"}
_LIMIT_PARAMETER = {"name": "limit", "required": True, "schema": {"$ref": "#/components/schemas/Limit"}}
_TAGS_PARAMETER = {"name": "tags", "schema": {"type": "array", "items": {"type": "string"}}}


@pytest.mark.parametrize("location", ["query", "header", "cookie"])
@pytest.mark.parametrize(
    ("parameters", "phase"),
    [
        ([_LIMIT_PARAMETER], PhaseName.FUZZING),
        ([_LIMIT_PARAMETER], PhaseName.COVERAGE),
        (
            [
                {
                    "name": "limit",
                    "required": True,
                    "schema": {"allOf": [_INTEGER_REFERENCE, {"description": "Page size"}]},
                }
            ],
            PhaseName.COVERAGE,
        ),
        ([{"name": "limit", "required": True, "schema": {"oneOf": [_INTEGER_REFERENCE]}}], PhaseName.COVERAGE),
        ([{"name": "limit", "required": True, "schema": {"allOf": [{"type": "integer"}]}}], PhaseName.COVERAGE),
        ([{"name": "limit", "schema": {"$ref": "#/components/schemas/Name"}}], PhaseName.COVERAGE),
        ([{"name": "limit", "schema": {"allOf": [{"$ref": "#/components/schemas/Name"}]}}], PhaseName.COVERAGE),
        ([{"name": "limit", "schema": {"allOf": [{"type": "string", "minLength": 1}]}}], PhaseName.COVERAGE),
        ([_LIMIT_PARAMETER, _TAGS_PARAMETER], PhaseName.FUZZING),
        ([_LIMIT_PARAMETER, _TAGS_PARAMETER], PhaseName.COVERAGE),
    ],
    ids=[
        "alias-fuzzing",
        "alias-coverage",
        "all-of-reference-with-description-coverage",
        "one-of-reference-coverage",
        "all-of-coverage",
        "optional-string-alias-coverage",
        "all-of-reference-optional-string-coverage",
        "all-of-optional-string-coverage",
        "alias-beside-array-fuzzing",
        "alias-beside-array-coverage",
    ],
)
def test_negative_data_rejection_reports_scalar_parameter_behind_reference(ctx, location, parameters, phase):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [{"in": location, **parameter} for parameter in parameters],
                }
            }
        },
        version="3.1.0",
        components={
            "schemas": {
                "Limit": _INTEGER_REFERENCE,
                "Integer": {"type": "integer"},
                "Name": {"$ref": "#/components/schemas/String"},
                "String": {"type": "string", "minLength": 1},
            }
        },
    )

    @app.route("/items")
    def items():
        return jsonify({})

    stream = EventStream(
        schemathesis.openapi.from_wsgi("/openapi.json", app),
        checks=[negative_data_rejection],
        phases=[phase],
        modes=[GenerationMode.NEGATIVE],
        max_examples=10,
    ).execute()
    assert stream.failures_count == 1


def test_negative_data_rejection_ignores_extras_next_to_allow_empty_value_string(ctx, response_factory):
    # "0" is a valid string even under `allowEmptyValue`, which also allows non-string types.
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "parameters": [
                {"name": "title", "in": "query", "allowEmptyValue": True, "schema": {"type": "string"}},
            ]
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter_location=ParameterLocation.QUERY,
            mutations=(_ADDITIONAL_PROPERTIES_MUTATION,),
        ),
        query={"title": "0", "unknown": "null"},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def _array_query_case(ctx, query, mutation, phase, declared_type="array"):
    operation = ctx.openapi.load_operation(
        "GET /tags",
        {
            "parameters": [
                {
                    "name": "tag",
                    "in": "query",
                    "required": True,
                    "style": "form",
                    "explode": True,
                    "schema": {"type": declared_type, "items": {"type": "string"}, "maxItems": 1},
                },
            ]
        },
    )
    return operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter=mutation.parameter,
            parameter_location=ParameterLocation.QUERY,
            mutations=(mutation,),
            phase=phase,
        ),
        query=query,
    )


@pytest.mark.parametrize(
    ("declared_type", "phase"),
    [("array", TestPhase.FUZZING), ("array", TestPhase.STATEFUL), (["array", "string"], TestPhase.FUZZING)],
    ids=["array-fuzzing", "array-stateful", "array-or-string-fuzzing"],
)
def test_negative_data_rejection_reports_negated_array_query_parameter(ctx, response_factory, declared_type, phase):
    case = _array_query_case(
        ctx, {"tag": ["", ""]}, _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("maxItems",), "tag"), phase, declared_type
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


@pytest.mark.parametrize("phase", [TestPhase.FUZZING, TestPhase.STATEFUL], ids=["fuzzing", "stateful"])
def test_negative_data_rejection_ignores_extras_next_to_array_query_parameter(ctx, response_factory, phase):
    case = _array_query_case(ctx, {"tag": ["a"], "unknown": "junk"}, _ADDITIONAL_PROPERTIES_MUTATION, phase)
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_reports_scalar_query_mutation_beside_array_parameter(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /tags",
        {
            "parameters": [
                ctx.openapi.parameter("query", "tag", {"type": "array", "items": {"type": "string"}}, required=None),
                ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None),
            ]
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter="limit",
            parameter_location=ParameterLocation.QUERY,
            mutations=(_mutation(OperatorKind.CHANGE_TYPE, ("type",), "limit"),),
        ),
        query={"tag": ["a"], "limit": "abc"},
    )
    with pytest.raises(
        AcceptedNegativeData, match=r"parameter `limit` in query - violates `type` at /properties/limit"
    ):
        negative_data_rejection(check_context(), response_factory.requests(), case)


OBJECT_PARAMETER = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
ARRAY_PARAMETER = {"type": "array", "items": {"type": "integer"}}
INTEGER_AND_STRING = {"type": "array", "items": [{"type": "integer"}, {"type": "string"}], "maxItems": 2}
INTEGER_THEN_STRINGS = {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}}
INTEGER_STRING_TUPLE = {"type": "array", "prefixItems": INTEGER_AND_STRING["items"], "maxItems": 2}


@pytest.mark.parametrize(
    ("location", "schema", "sent", "reported"),
    [
        (ParameterLocation.HEADER, OBJECT_PARAMETER, {}, True),
        (ParameterLocation.HEADER, ARRAY_PARAMETER, {}, True),
        (ParameterLocation.COOKIE, OBJECT_PARAMETER, {}, True),
        (ParameterLocation.COOKIE, ARRAY_PARAMETER, {}, True),
        (ParameterLocation.HEADER, OBJECT_PARAMETER, {"x-filter": "a,1"}, False),
        (ParameterLocation.HEADER, ARRAY_PARAMETER, {"x-filter": "1"}, False),
    ],
    ids=[
        "missing-object-header",
        "missing-array-header",
        "missing-object-cookie",
        "missing-array-cookie",
        "object-header-in-other-case",
        "array-header-in-other-case",
    ],
)
def test_negative_data_rejection_missing_required_container_parameter(
    ctx, app_runner, location, schema, sent, reported
):
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200))
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter(location.value, "X-Filter", schema)]}
    )
    case = operation.Case(
        _meta=build_metadata(
            headers=GenerationMode.NEGATIVE if location == ParameterLocation.HEADER else None,
            cookies=GenerationMode.NEGATIVE if location == ParameterLocation.COOKIE else None,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter_location=location,
            mutations=(_mutation(OperatorKind.NEGATE_CONSTRAINTS, ("required",), "X-Filter", location),),
        ),
        headers=sent if location == ParameterLocation.HEADER else None,
        cookies=sent if location == ParameterLocation.COOKIE else None,
    )
    response = case.call(base_url=app_runner.openapi_url(app, path=""))
    _assert_rejection(case, response, reported=reported)


_REQUIRED_MUTATION = (OperatorKind.NEGATE_CONSTRAINTS, ("required",))
_CHANGE_TYPE_MUTATION = (OperatorKind.CHANGE_TYPE, ("type",))


@pytest.mark.parametrize(
    ("location", "schema", "sent", "mutation", "reported"),
    [
        (ParameterLocation.HEADER, OBJECT_PARAMETER, "", _REQUIRED_MUTATION, True),
        (ParameterLocation.HEADER, OBJECT_PARAMETER, ",VF1g", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.HEADER, OBJECT_PARAMETER, "a", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.HEADER, {**ARRAY_PARAMETER, "minItems": 1}, "", _REQUIRED_MUTATION, True),
        (ParameterLocation.HEADER, ARRAY_PARAMETER, "t", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.COOKIE, OBJECT_PARAMETER, "", _REQUIRED_MUTATION, True),
        (ParameterLocation.COOKIE, OBJECT_PARAMETER, "=VF1g", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.COOKIE, OBJECT_PARAMETER, "VF1g", _CHANGE_TYPE_MUTATION, True),
        (
            ParameterLocation.HEADER,
            {"type": "object", "properties": {"a": {"type": "integer"}}},
            "foo,bar",
            _CHANGE_TYPE_MUTATION,
            False,
        ),
        (ParameterLocation.HEADER, ARRAY_PARAMETER, "", _REQUIRED_MUTATION, False),
        (ParameterLocation.COOKIE, OBJECT_PARAMETER, "a=1", _CHANGE_TYPE_MUTATION, False),
        (ParameterLocation.HEADER, {"anyOf": [OBJECT_PARAMETER]}, "a,1", _CHANGE_TYPE_MUTATION, False),
    ],
    ids=[
        "empty-object-header",
        "retyped-object-header",
        "odd-object-header",
        "empty-array-header",
        "retyped-array-header",
        "empty-object-cookie",
        "retyped-object-cookie",
        "unpaired-object-cookie",
        "extra-property-header",
        "empty-array-header-without-min-items",
        "object-cookie",
        "untyped-object-header",
    ],
)
def test_negative_data_rejection_container_parameter_value(ctx, app_runner, location, schema, sent, mutation, reported):
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200))
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter(location.value, "X-Filter", schema)]}
    )
    case = operation.Case(
        _meta=build_metadata(
            headers=GenerationMode.NEGATIVE if location == ParameterLocation.HEADER else None,
            cookies=GenerationMode.NEGATIVE if location == ParameterLocation.COOKIE else None,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter_location=location,
            mutations=(_mutation(*mutation, "X-Filter", location),),
        ),
        headers={"x-filter": sent} if location == ParameterLocation.HEADER else None,
        cookies={"X-Filter": sent} if location == ParameterLocation.COOKIE else None,
    )
    response = case.call(base_url=app_runner.openapi_url(app, path=""))
    _assert_rejection(case, response, reported=reported)


STRING_ARRAY_PARAMETER = {"type": "array", "items": {"type": "string"}}


@pytest.mark.parametrize(
    ("location", "media_type", "schema", "sent", "mutation", "reported"),
    [
        (ParameterLocation.HEADER, "application/json", STRING_ARRAY_PARAMETER, "null", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.HEADER, "application/json", ARRAY_PARAMETER, "0", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.PATH, "application/json", STRING_ARRAY_PARAMETER, "null", _CHANGE_TYPE_MUTATION, True),
        (ParameterLocation.HEADER, "application/json", ARRAY_PARAMETER, "[1, 2]", None, False),
        (ParameterLocation.HEADER, "application/json", OBJECT_PARAMETER, '{"a": 1}', None, False),
        (ParameterLocation.COOKIE, "application/json", ARRAY_PARAMETER, "[1, 2]", None, False),
        (ParameterLocation.HEADER, "text/csv", ARRAY_PARAMETER, "1,2", None, False),
    ],
    ids=[
        "null-header",
        "integer-header",
        "null-path",
        "valid-array-header-beside-extra",
        "valid-object-header-beside-extra",
        "valid-array-cookie-beside-extra",
        "valid-csv-header-beside-extra",
    ],
)
def test_negative_data_rejection_encoded_container_parameter(
    ctx, response_factory, location, media_type, schema, sent, mutation, reported
):
    path = "/items/{value}" if location == ParameterLocation.PATH else "/items"
    parameter = {"name": "value", "in": location.value, "required": True, "content": {media_type: {"schema": schema}}}
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]})
    if mutation is None:
        values = {"value": sent, "extra": "1"}
        mutations = (_mutation(OperatorKind.NEGATE_CONSTRAINTS, ("additionalProperties",), location=location),)
    else:
        values = {"value": sent}
        mutations = (_mutation(*mutation, "value", location),)
    container = location.container_name
    case = operation.Case(
        _meta=build_metadata(
            **{container: GenerationMode.NEGATIVE},
            generation_modes=[GenerationMode.NEGATIVE],
            parameter_location=location,
            mutations=mutations,
        ),
        **{container: values},
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


SHORT_STRINGS_PARAMETER = {"type": "array", "items": {"type": "string", "maxLength": 4}, "maxItems": 3}


@pytest.mark.parametrize(
    ("declaration", "value", "reported"),
    [
        ({"schema": ARRAY_PARAMETER}, ["t", "u"], True),
        ({"schema": OBJECT_PARAMETER}, {"a": "t"}, True),
        ({"schema": ARRAY_PARAMETER}, [1], False),
        ({"schema": ARRAY_PARAMETER}, [1, 2], False),
        ({"schema": ARRAY_PARAMETER, "explode": False}, [1, 2], False),
        ({"schema": ARRAY_PARAMETER, "style": "cookie"}, [1, 2], False),
        ({"schema": ARRAY_PARAMETER, "style": "cookie"}, ["t", "u"], True),
        ({"schema": ARRAY_PARAMETER, "style": "cookie", "explode": False}, [1, 2], False),
        ({"schema": SHORT_STRINGS_PARAMETER}, ["", "", "", ""], False),
        ({"schema": SHORT_STRINGS_PARAMETER}, ["a", "b", "c", "d"], True),
        ({"schema": SHORT_STRINGS_PARAMETER, "explode": False}, ["", "", "", ""], True),
        (
            {
                "schema": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
                "style": "cookie",
                "explode": True,
            },
            ["a", "b", "c"],
            True,
        ),
        ({"schema": OBJECT_PARAMETER, "style": "cookie"}, {"a": 1}, False),
        ({"schema": OBJECT_PARAMETER, "style": "cookie"}, {"a": "t"}, True),
        ({"schema": {"type": "object", "additionalProperties": {}}, "style": "cookie"}, {"a": 1}, False),
        ({"schema": {"maxLength": 3}}, "abcd", True),
        ({"content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}}}, None, True),
    ],
    ids=[
        "array",
        "object",
        "valid-single-item",
        "valid-array",
        "valid-joined-array",
        "valid-repeated-cookie",
        "repeated-cookie",
        "valid-joined-cookie-style",
        "valid-as-single-item",
        "invalid-as-single-item",
        "too-many-joined-items",
        "too-many-repeated-cookies",
        "valid-object-as-cookies",
        "object-as-cookies",
        "map-as-cookies",
        "untyped-too-long",
        "json-null",
    ],
)
def test_negative_data_rejection_serialized_container_cookie(ctx, app_runner, declaration, value, reported):
    # Generated cases hold cookie values in their serialized form.
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200))
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [{"name": "X-Filter", "in": "cookie", "required": True, **declaration}]},
        version="3.2.0",
    )
    case = _negative_case(
        operation,
        ParameterLocation.COOKIE,
        None,
        _mutation(*_CHANGE_TYPE_MUTATION, "X-Filter", ParameterLocation.COOKIE),
        cookies=operation.get_parameter_serializer("cookie")({"X-Filter": value}),
    )
    response = case.call(base_url=app_runner.openapi_url(app, path=""))
    _assert_rejection(case, response, reported=reported)


CLOSED_OBJECT_PARAMETER = {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False}
NON_EMPTY_ARRAY_PARAMETER = {**ARRAY_PARAMETER, "minItems": 1, "maxItems": 2}
OBJECT_WITH_ARRAY_PARAMETER = {
    "type": "object",
    "properties": {"a": {"type": "array", "items": {"type": "integer"}}, "b": {"type": "integer"}},
}
NESTED_OBJECT_PARAMETER = {"type": "object", "properties": {"a": {"type": "object"}}, "additionalProperties": False}
UNTYPED_OBJECT_PARAMETER = {"properties": {"a": {"type": "integer"}}}
ALL_OF_OBJECT_PARAMETER = {"allOf": [OBJECT_PARAMETER]}
DEEP_OBJECT = {"style": "deepObject", "explode": True}
JOINED = {"explode": False}


@pytest.mark.parametrize(
    ("declaration", "query", "reported"),
    [
        ({"schema": ARRAY_PARAMETER}, {"filter": "abc"}, True),
        ({"schema": ARRAY_PARAMETER}, {"filter": ["1", "abc"]}, True),
        ({"schema": ARRAY_PARAMETER}, {"filter": {"a": 1}}, True),
        ({"schema": ARRAY_PARAMETER}, {"filter": 0.0}, False),
        ({"schema": ARRAY_PARAMETER}, {"filter": 0.5}, True),
        ({"schema": ARRAY_PARAMETER, **JOINED}, {"filter": "1,-2.0"}, False),
        ({"schema": OBJECT_PARAMETER}, {"a": 1.0}, False),
        (
            {"schema": {"type": "array", "items": {"type": "integer", "nullable": True}}},
            {"filter": ["1", "null"]},
            False,
        ),
        (
            {"schema": {"type": "array", "items": {"type": "integer", "nullable": True}}},
            {"filter": ["x", "null"]},
            True,
        ),
        ({"schema": ARRAY_PARAMETER}, {"filter": ["1", "2"]}, False),
        ({"schema": {**ARRAY_PARAMETER, "items": [{"type": "integer"}] * 2}}, {"filter": ["1", "2"]}, False),
        ({"schema": INTEGER_AND_STRING}, {"filter": ["1", "a"]}, False),
        ({"schema": INTEGER_AND_STRING}, {"filter": ["a", "1"]}, True),
        ({"schema": ARRAY_PARAMETER}, {"filter": 0}, False),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER}, {"filter": [1, 2, 3]}, True),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER}, {}, True),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, "required": False}, {}, False),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, "required": False}, {"filter": ""}, False),
        ({"schema": ARRAY_PARAMETER}, {}, False),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, **JOINED}, {"filter": "1,2"}, False),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, **JOINED}, {"filter": "1,2,3"}, True),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, **JOINED, "style": "pipeDelimited"}, {"filter": "1|2"}, False),
        ({"schema": NON_EMPTY_ARRAY_PARAMETER, **JOINED, "style": "pipeDelimited"}, {"filter": "1,2"}, True),
        ({"schema": {"type": "array", "items": OBJECT_PARAMETER}}, {"filter": ["a"]}, False),
        ({"schema": {"anyOf": [ARRAY_PARAMETER]}}, {"filter": "abc"}, False),
        ({"schema": {"type": "array", "items": {"pattern": "["}}}, {"filter": "abc"}, False),
        ({"schema": {"type": "array", "items": {"type": "unknown"}}}, {"filter": "abc"}, False),
        ({"schema": {**OBJECT_PARAMETER, "type": ["object", "integer"]}, **JOINED}, {"filter": "5"}, False),
        ({"schema": OBJECT_WITH_ARRAY_PARAMETER}, {"a": "x", "b": "1"}, False),
        ({"schema": OBJECT_WITH_ARRAY_PARAMETER}, {"a": "x", "b": "abc"}, True),
        ({"schema": OBJECT_PARAMETER}, {"a": "abc"}, True),
        ({"schema": OBJECT_PARAMETER}, {"a": ["x", "y"]}, True),
        ({"schema": OBJECT_PARAMETER}, {"a": "1"}, False),
        ({"schema": CLOSED_OBJECT_PARAMETER}, {"a": "1", "b": "2"}, False),
        ({"schema": OBJECT_PARAMETER, **JOINED}, {"filter": "a,abc"}, True),
        ({"schema": OBJECT_PARAMETER, **JOINED}, {"filter": "a,1"}, False),
        ({"schema": OBJECT_PARAMETER, **JOINED}, {"filter": "a,1,b"}, True),
        ({"schema": CLOSED_OBJECT_PARAMETER, **JOINED}, {"filter": "b,1"}, True),
        ({"schema": OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[a]": "abc"}, True),
        ({"schema": OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[a]": "1", "filter[b]": "x"}, False),
        ({"schema": CLOSED_OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[b]": "x"}, True),
        ({"schema": NESTED_OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[a][b]": "x"}, False),
        ({"schema": UNTYPED_OBJECT_PARAMETER}, {"a": "0.5"}, True),
        ({"schema": UNTYPED_OBJECT_PARAMETER}, {"a": "1"}, False),
        ({"schema": UNTYPED_OBJECT_PARAMETER}, {"filter": "abc"}, False),
        ({"schema": UNTYPED_OBJECT_PARAMETER, **JOINED}, {"filter": "a,abc"}, False),
        ({"schema": UNTYPED_OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[a]": "abc"}, True),
        ({"schema": UNTYPED_OBJECT_PARAMETER, **DEEP_OBJECT}, {"filter[a]": "1"}, False),
        ({"schema": ALL_OF_OBJECT_PARAMETER}, {"a": "abc"}, True),
        (
            {"schema": {"type": "object", "properties": {"a": ALL_OF_OBJECT_PARAMETER}}, **DEEP_OBJECT},
            {"filter[a][a]": "abc"},
            True,
        ),
        ({"content": {"application/json": {"schema": ARRAY_PARAMETER}}}, {"filter": "null"}, True),
        ({"content": {"application/json": {"schema": ARRAY_PARAMETER}}}, {"filter": "[1, 2]"}, False),
        ({"content": {"application/json": {"schema": OBJECT_PARAMETER}}}, {"filter": '{"a": "x"}'}, True),
        ({"content": {"application/json": {"schema": ARRAY_PARAMETER}}}, {}, True),
        ({"content": {"application/json": {"schema": ARRAY_PARAMETER}}, "required": False}, {}, False),
        ({"content": {"text/csv": {"schema": ARRAY_PARAMETER}}}, {"filter": "abc"}, False),
        ({"content": {"text/plain": {"schema": {"type": "integer"}}}}, {"filter": "abc"}, True),
        ({"content": {"text/plain": {"schema": {"type": "integer"}}}, "required": False}, {"filter": ""}, False),
    ],
    ids=[
        "array-scalar",
        "array-invalid-item",
        "array-object",
        "array-whole-decimal",
        "array-fraction",
        "joined-array-whole-decimal",
        "object-whole-decimal",
        "array-valid-nullable-items",
        "array-invalid-beside-null-item",
        "array-valid",
        "array-valid-items-by-position",
        "array-valid-items-by-position-of-different-types",
        "array-invalid-items-by-position",
        "array-valid-scalar",
        "array-too-many-items",
        "array-not-sent",
        "optional-array-not-sent",
        "optional-array-blank",
        "array-not-sent-allows-empty",
        "joined-array-valid",
        "joined-array-too-many-items",
        "pipe-array-valid",
        "pipe-array-other-separator",
        "array-of-objects",
        "array-under-any-of",
        "array-schema-without-validator",
        "array-unknown-item-type",
        "joined-object-or-integer",
        "object-array-member",
        "object-invalid-beside-array-member",
        "object-invalid-member",
        "object-repeated-invalid-member",
        "object-valid",
        "object-undeclared-parameter",
        "joined-object-invalid-member",
        "joined-object-valid",
        "joined-object-unpaired",
        "joined-object-undeclared-member",
        "deep-object-invalid-member",
        "deep-object-valid",
        "deep-object-undeclared-member",
        "deep-object-nested-member",
        "untyped-object-invalid-member",
        "untyped-object-valid",
        "untyped-object-text",
        "untyped-joined-object-text",
        "untyped-deep-object-invalid-member",
        "untyped-deep-object-valid",
        "all-of-object-invalid-member",
        "all-of-deep-object-invalid-nested-member",
        "json-array-null",
        "json-array-valid",
        "json-object-invalid-member",
        "json-array-not-sent",
        "optional-json-array-not-sent",
        "csv-content",
        "text-content",
        "optional-text-content-blank",
    ],
)
def test_negative_data_rejection_container_query_parameter(ctx, app_runner, declaration, query, reported):
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200))
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [{"name": "filter", "in": "query", "required": True, **declaration}]}
    )
    case = _negative_case(
        operation, ParameterLocation.QUERY, None, _mutation(*_CHANGE_TYPE_MUTATION, "filter"), query=query
    )
    response = case.call(base_url=app_runner.openapi_url(app, path=""))
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(("value", "reported"), [("1|2,3", False), ("1|x,3", True)], ids=["valid", "invalid-item"])
def test_negative_data_rejection_array_of_arrays_query_parameter(ctx, response_factory, value, reported):
    items = {"type": "array", "collectionFormat": "pipes", "items": {"type": "integer"}}
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [{"name": "filter", "in": "query", "required": True, "type": "array", "items": items}]},
        version="2.0",
    )
    case = _negative_case(
        operation,
        ParameterLocation.QUERY,
        None,
        _mutation(*_CHANGE_TYPE_MUTATION, "filter"),
        query={"filter": value},
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("schema", "query", "reported"),
    [
        (NON_EMPTY_ARRAY_PARAMETER, {"extra": "1"}, True),
        (NON_EMPTY_ARRAY_PARAMETER, {"filter": "1", "extra": "1"}, False),
        (ARRAY_PARAMETER, {"extra": "1"}, False),
        ({"anyOf": [{"type": "string"}, False]}, {}, True),
        ({"anyOf": [{"type": "string"}, NON_EMPTY_ARRAY_PARAMETER]}, {}, True),
        ({"anyOf": [{"type": "string"}, OBJECT_PARAMETER]}, {}, True),
        ({"anyOf": [{"type": "string"}, OBJECT_PARAMETER]}, {"a": "1"}, False),
        ({"anyOf": [{"type": "string"}, ARRAY_PARAMETER]}, {}, False),
        ({"anyOf": [{"type": "string"}, {"type": "object"}]}, {}, False),
        ({"anyOf": [{"type": "string"}, OBJECT_PARAMETER]}, {"filter": "x"}, False),
        ({"anyOf": [{"type": "integer", "multipleOf": 0}, False]}, {}, False),
    ],
    ids=[
        "required-array-not-sent",
        "valid-array",
        "array-allows-empty",
        "string-or-false-not-sent",
        "string-or-non-empty-array-not-sent",
        "string-or-object-not-sent",
        "string-or-object-sent-as-members",
        "string-or-array-allows-empty",
        "string-or-object-allows-empty",
        "string-or-object-sent-as-string",
        "unreadable-schema-not-sent",
    ],
)
def test_negative_data_rejection_container_query_parameter_beside_extra(ctx, response_factory, schema, query, reported):
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter("query", "filter", schema)]}, version="3.1.0"
    )
    case = _negative_case(operation, ParameterLocation.QUERY, None, _ADDITIONAL_PROPERTIES_MUTATION, query=query)
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("declared_type", "value", "hinted"),
    [
        ("integer", "42", True),
        ("integer", "-7", True),
        ("number", "1.5", True),
        ("integer", "1.5", False),
        ("integer", "abc", False),
        ("integer", "٣", False),
        ("string", True, False),
    ],
    ids=[
        "integer-string",
        "negative-string",
        "decimal-string",
        "decimal-for-integer",
        "word",
        "non-ascii-digit",
        "bool-for-string",
    ],
)
def test_negative_data_rejection_type_conversion_hint(ctx, response_factory, declared_type, value, hinted):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"price": {"type": declared_type}}, "required": ["price"]}
            )
        },
    )
    mutation = Mutation(
        path=("price",),
        parameter_location=ParameterLocation.BODY,
        schema_pointer="/properties/price",
        channel=MutationChannel.SCHEMA,
        operator=OperatorKind.CHANGE_TYPE,
        keywords=("type",),
        parameter="price",
        original_value=declared_type,
        new_value="boolean" if isinstance(value, bool) else "string",
    )
    case = operation.Case(
        _meta=build_metadata(
            body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE], mutations=(mutation,)
        ),
        body={"price": value},
        media_type="application/json",
    )
    with pytest.raises(AcceptedNegativeData) as exc:
        negative_data_rejection(check_context(), response_factory.requests(), case)
    assert ("Hint: The server accepted" in exc.value.message) is hinted


@pytest.mark.parametrize(
    ("price", "value", "hint"),
    [
        ({"type": "integer"}, False, "accepted `false` where the schema declares `integer`"),
        ({"type": ["integer", "null"]}, False, "accepted `false` where the schema declares `integer | null`"),
        (
            {"$ref": "#/components/schemas/Positive", "type": "integer"},
            False,
            "accepted `false` where the schema declares `integer`",
        ),
        ({"type": "integer"}, "AAA", None),
    ],
    ids=["bool-for-integer", "bool-for-nullable-integer", "bool-for-integer-next-to-reference", "word"],
)
def test_negative_data_rejection_type_conversion_hint_in_coverage_phase(ctx, response_factory, price, value, hint):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"price": price}, "required": ["price"]}
            )
        },
        version="3.1.0",
        components={"schemas": {"Positive": {"minimum": 1}}},
    )
    case = next(
        case
        for case in operation.schema.iter_coverage_cases(
            operation, generation_modes=[GenerationMode.NEGATIVE], generation_config=operation.schema.config.generation
        )
        if case.body == {"price": value} and type(case.body["price"]) is type(value)
    )
    with pytest.raises(AcceptedNegativeData) as exc:
        negative_data_rejection(check_context(), response_factory.requests(), case)
    if hint is None:
        assert "Hint:" not in exc.value.message
    else:
        assert hint in exc.value.message


def _opaque_rejection(response_factory):
    # A rejection with nothing to attribute, so the hint falls back to its schema-side reasoning.
    return Response.from_requests(response_factory.requests(status_code=400), verify=True)


@pytest.mark.parametrize(
    ("body", "summary"),
    [
        ({"a": "x", "e1": 1}, "1 additional property not defined in the schema (`e1`)"),
        ({"e1": 1, "e2": 1, "e3": 1}, "3 additional properties not defined in the schema (`e1`, `e2`, `e3`)"),
        (
            {"e1": 1, "e2": 1, "e3": 1, "e4": 1},
            "4 additional properties not defined in the schema (`e1`, `e2`, `e3` and 1 more)",
        ),
        (
            {"e1": 1, "e2": 1, "e3": 1, "e4": 1, "e5": 1},
            "5 additional properties not defined in the schema (`e1`, `e2`, `e3` and 2 more)",
        ),
        ({"data": b"\x89PNG", "e1": 1}, None),
        ({"a": "x\x00", "e1": 1}, None),
        ({"tags": ["ok", "bad\x00"], "e1": 1}, None),
    ],
    ids=["one", "three", "four", "five", "binary-field", "nul-in-value", "nul-in-nested-list"],
)
def test_additional_properties_hint_names_extras(ctx, response_factory, body, summary):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "a": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "data": {"type": "string", "format": "binary"},
                    },
                }
            ),
        },
    )
    case = operation.Case(body=body, media_type="application/json")
    expected = None
    if summary is not None:
        expected = (
            f"\nHint: The request body contains {summary}. The server appears to reject properties the schema allows. "
            "Declare `additionalProperties: false` if extras are not accepted, or make the server ignore unknown fields."
        )
    assert _additional_properties_hint(case, _opaque_rejection(response_factory)) == expected


@pytest.mark.parametrize(
    ("body", "expected_hint"),
    [
        pytest.param({"a": 1, "b": {"x": "q"}}, None, id="declared-keys-only"),
        pytest.param({"a": 1, "b": {"x": "q"}, "extra": "yes"}, "`extra`", id="real-extra-fires"),
    ],
)
def test_additional_properties_hint_resolves_bundled_ref(ctx, response_factory, body, expected_hint):
    # Bundled `$ref` bodies must be resolved before classifying extras.
    schema = ctx.openapi.from_full_schema(
        {
            "openapi": "3.0.2",
            "info": {"title": "X", "version": "1"},
            "paths": {
                "/foo": {
                    "post": {
                        "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Foo"}),
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "components": {
                "schemas": {
                    "Foo": {
                        "type": "object",
                        "properties": {
                            "a": {"type": "integer"},
                            "b": {"$ref": "#/components/schemas/Bar"},
                        },
                    },
                    "Bar": {"type": "object", "properties": {"x": {"type": "string"}}},
                },
            },
        }
    )
    operation = schema["/foo"]["POST"]
    case = operation.Case(body=body, media_type="application/json", method="POST")
    hint = _additional_properties_hint(case, _opaque_rejection(response_factory))
    if expected_hint is None:
        assert hint is None, f"False positive: {hint!r}"
    else:
        assert hint is not None and expected_hint in hint, f"Expected mention of {expected_hint} in {hint!r}"


COUNTED_NAME = {"$ref": "#/components/schemas/Name", "properties": {"count": {"type": "integer"}}}
NAME = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


# Open API 3.0 ignores keywords next to `$ref`.
@pytest.mark.parametrize(("version", "names_count"), [("3.1.0", False), ("3.0.2", True)], ids=["applied", "ignored"])
@pytest.mark.parametrize("as_branch", [False, True], ids=["root", "all-of"])
def test_additional_properties_hint_with_properties_next_to_reference(
    ctx, response_factory, version, names_count, as_branch
):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {"requestBody": ctx.openapi.request_body({"allOf": [COUNTED_NAME]} if as_branch else COUNTED_NAME)},
        version=version,
        components={"schemas": {"Name": NAME}},
    )
    case = operation.Case(body={"name": "a", "count": 5}, media_type="application/json")
    hint = _additional_properties_hint(case, _opaque_rejection(response_factory)) or ""
    assert ("`count`" in hint) is names_count


@pytest.mark.parametrize("combinator", ["allOf", "anyOf"])
@pytest.mark.parametrize(
    ("body", "expected_hint"),
    [
        pytest.param({"a": "x", "b": "y"}, None, id="declared-keys-only"),
        pytest.param({"a": "x", "b": "y", "extra": "yes"}, "`extra`", id="real-extra-fires"),
    ],
)
def test_additional_properties_hint_with_composed_properties(ctx, response_factory, combinator, body, expected_hint):
    # Branch-declared properties are not extras, and `additionalProperties: false` there would reject valid requests.
    schema = ctx.openapi.from_full_schema(
        {
            "openapi": "3.0.2",
            "info": {"title": "X", "version": "1"},
            "paths": {
                "/foo": {
                    "post": {
                        "requestBody": ctx.openapi.request_body(
                            {
                                combinator: [
                                    {"$ref": "#/components/schemas/Base"},
                                    {"type": "object", "properties": {"a": {"type": "string"}}},
                                ]
                            }
                        ),
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "components": {"schemas": {"Base": {"type": "object", "properties": {"b": {"type": "string"}}}}},
        }
    )
    operation = schema["/foo"]["POST"]
    case = operation.Case(body=body, media_type="application/json", method="POST")
    hint = _additional_properties_hint(case, _opaque_rejection(response_factory))
    if expected_hint is None:
        assert hint is None, f"False positive: {hint!r}"
    else:
        assert hint is not None and expected_hint in hint, f"Expected mention of {expected_hint} in {hint!r}"
        assert "`a`" not in hint and "`b`" not in hint, f"Declared keys reported as extras: {hint!r}"


def test_additional_properties_hint_with_one_of_behind_chained_refs(ctx, response_factory):
    schema = ctx.openapi.from_full_schema(
        {
            "openapi": "3.0.2",
            "info": {"title": "X", "version": "1"},
            "paths": {
                "/foo": {
                    "post": {
                        "requestBody": ctx.openapi.request_body(
                            {
                                "oneOf": [
                                    {"$ref": "#/components/schemas/Alias"},
                                    {
                                        "type": "object",
                                        "properties": {"a": {"type": "string"}},
                                        "required": ["a"],
                                    },
                                ]
                            }
                        ),
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
            "components": {
                "schemas": {
                    "Alias": {"$ref": "#/components/schemas/Base"},
                    "Base": {"type": "object", "properties": {"b": {"type": "string"}}, "required": ["b"]},
                }
            },
        }
    )
    case = schema["/foo"]["POST"].Case(body={"a": "x", "extra": "yes"}, media_type="application/json")
    assert _additional_properties_hint(case, _opaque_rejection(response_factory)) == _EXTRA_PROPERTY_HINT


def test_additional_properties_hint_skipped_when_branch_forbids_extras(ctx, response_factory):
    # `additionalProperties: false` inside a branch already forbids extras, so advising to add it is noise.
    schema = ctx.openapi.from_full_schema(
        {
            "openapi": "3.0.2",
            "info": {"title": "X", "version": "1"},
            "paths": {
                "/foo": {
                    "post": {
                        "requestBody": ctx.openapi.request_body(
                            {
                                "allOf": [
                                    {
                                        "type": "object",
                                        "properties": {"a": {"type": "string"}},
                                        "additionalProperties": False,
                                    }
                                ]
                            }
                        ),
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    )
    operation = schema["/foo"]["POST"]
    case = operation.Case(body={"a": "x", "extra": "yes"}, media_type="application/json", method="POST")
    assert _additional_properties_hint(case, _opaque_rejection(response_factory)) is None


_EXTRA_PROPERTY_HINT = (
    "\nHint: The request body contains 1 additional property not defined in the schema (`extra`). "
    "The server appears to reject properties the schema allows. Declare `additionalProperties: false` if extras are "
    "not accepted, or make the server ignore unknown fields."
)


@pytest.mark.parametrize(
    ("error_body", "hint"),
    [
        pytest.param(b'{"name": ["This field may not be blank."]}', "", id="declared-field-blamed"),
        pytest.param(
            b'{"detail":[{"msg":"Input should be a valid string","loc":["parsed_body","name"],"type":"value_error"}]}',
            "",
            id="declared-field-blamed-by-flattened-pydantic-error",
        ),
        pytest.param(b'{"extra": ["This field may not be blank."]}', _EXTRA_PROPERTY_HINT, id="extra-property-blamed"),
        pytest.param(
            b'{"error": "validation_failed", "details": {"name": ["This field may not be blank."]}}',
            "",
            id="declared-field-blamed-inside-envelope",
        ),
        pytest.param(b'{"detail": "Bad request"}', _EXTRA_PROPERTY_HINT, id="no-field-blamed"),
    ],
)
def test_additional_properties_hint_follows_response_attribution(ctx, response_factory, error_body, hint):
    # Blaming extras for a rejection the server pinned on a declared field points the reader at the wrong fix.
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "requestBody": ctx.openapi.request_body({"type": "object", "properties": {"name": {"type": "string"}}}),
        },
    )
    case = operation.Case(body={"name": "value", "extra": "yes"}, media_type="application/json", _meta=build_metadata())
    response = Response.from_requests(response_factory.requests(status_code=400, content=error_body), verify=True)
    with pytest.raises(RejectedPositiveData) as exc:
        positive_data_acceptance(check_context(), response, case)
    assert (
        exc.value.message
        == f"Valid data should have been accepted\nExpected: 2xx, 3xx, 401, 403, 404, 409, 410, 429, 5xx{hint}"
    )


@pytest.mark.parametrize(
    ("status_code", "reported"),
    [
        pytest.param(405, False, id="405-method-not-allowed-passes"),
        # Uniqueness checks (duplicate email etc.) can return 409 before the server reads the mutated field.
        pytest.param(409, False, id="409-conflict-passes"),
        # APIs can look up the resource and find it deleted before they validate the rest of the request.
        pytest.param(410, False, id="410-gone-passes"),
        # Servers with a request line limit refuse long generated values before the application validates them.
        pytest.param(414, False, id="414-uri-too-long-passes"),
        # A throttle refuses the request without checking its data.
        pytest.param(429, False, id="429-too-many-requests-passes"),
        pytest.param(200, True, id="200-still-flagged"),
    ],
)
def test_negative_data_rejection_passes_for_rejection_status_codes(
    response_factory, sample_schema, status_code, reported
):
    response = response_factory.requests(status_code=status_code)
    operation = sample_schema["/test"]["POST"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query={"key": 1},
    )
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("style", "explode", "member", "reported"),
    [
        ("form", True, "false", True),
        ("form", True, "5", False),
        ("form", False, "false", True),
        ("form", False, "5", False),
        ("deepObject", True, "false", True),
        ("deepObject", True, "5", False),
        ("deepObject", True, ["5"], False),
        ("deepObject", True, ["5", "6"], False),
        ("deepObject", True, ["false", "5"], False),
        ("deepObject", True, ["false", "x"], True),
        ("form", True, ["false", "-5.0"], False),
        ("form", True, ["false", "x"], True),
        ("form", True, {"x": "1"}, False),
    ],
    ids=[
        "form-exploded-invalid",
        "form-exploded-reads-as-valid",
        "form-invalid",
        "form-reads-as-valid",
        "deep-object-invalid",
        "deep-object-reads-as-valid",
        "deep-object-one-item-reads-as-valid",
        "deep-object-repeated-valid",
        "deep-object-repeated-one-valid",
        "deep-object-repeated-invalid",
        "form-exploded-repeated-one-valid",
        "form-exploded-repeated-invalid",
        "form-exploded-object-not-sent",
    ],
)
def test_negative_data_rejection_on_invalid_member_of_query_object(ctx, style, explode, member, reported):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "filter",
                            "in": "query",
                            "style": style,
                            "explode": explode,
                            "schema": {
                                "type": "object",
                                "properties": {"a": {"type": "integer"}},
                                "required": ["a"],
                            },
                        }
                    ]
                }
            }
        },
    )

    # Accepts any query, like a server that does not validate it
    @app.route("/items")
    def items():
        return jsonify({})

    operation = ctx.openapi.load_app_schema(app)["/items"]["GET"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(
                Mutation(
                    path=("filter", "a"),
                    parameter_location=ParameterLocation.QUERY,
                    schema_pointer="/properties/filter/properties/a",
                    channel=MutationChannel.SCHEMA,
                    operator=OperatorKind.CHANGE_TYPE,
                    keywords=("type",),
                    parameter="a",
                    original_value="integer",
                    new_value="string",
                ),
            ),
        ),
        query=operation.get_parameter_serializer("query")({"filter": {"a": member}}),
    )
    _assert_rejection(case, case.call(), reported=reported)


def test_negative_data_rejection_on_additional_properties(response_factory, sample_schema):
    # See GH-2312
    response = response_factory.requests()
    operation = sample_schema["/test"]["POST"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query={"key": 5, "unknown": 3},
    )
    assert (
        negative_data_rejection(
            check_context(),
            response,
            case,
        )
        is None
    )


_QUERY_OBJECT = {
    "type": "object",
    "properties": {"a": {"type": "integer"}},
    "required": ["a"],
    "additionalProperties": False,
}


_FILTER_WITH_EXTRA = {"filter": {"a": 0, "unknown": "x"}}


@pytest.mark.parametrize(
    ("parameter", "path", "value", "reported", "version"),
    [
        (
            {"in": "query", "style": "form", "explode": True, "schema": _QUERY_OBJECT},
            ("filter",),
            _FILTER_WITH_EXTRA,
            False,
            "3.0.2",
        ),
        ({"in": "query", "schema": _QUERY_OBJECT}, ("filter",), _FILTER_WITH_EXTRA, False, "3.0.2"),
        (
            {"in": "query", "style": "form", "explode": False, "schema": _QUERY_OBJECT},
            ("filter",),
            _FILTER_WITH_EXTRA,
            True,
            "3.0.2",
        ),
        (
            {"in": "query", "style": "deepObject", "explode": True, "schema": _QUERY_OBJECT},
            ("filter",),
            _FILTER_WITH_EXTRA,
            True,
            "3.0.2",
        ),
        (
            {"in": "query", "schema": {"$ref": "#/components/schemas/Nested"}},
            ("filter",),
            _FILTER_WITH_EXTRA,
            True,
            "3.0.2",
        ),
        (
            {"in": "query", "schema": {"$ref": "#/components/schemas/Typed"}},
            ("filter",),
            {"filter": {"page": {"n": "x"}}},
            True,
            "3.1.0",
        ),
        (
            {"in": "query", "content": {"application/json": {"schema": _QUERY_OBJECT}}},
            ("filter",),
            _FILTER_WITH_EXTRA,
            True,
            "3.0.2",
        ),
        ({"in": "header", "schema": _QUERY_OBJECT}, ("filter",), _FILTER_WITH_EXTRA, True, "3.0.2"),
        (
            {
                "in": "query",
                "schema": {
                    **_QUERY_OBJECT,
                    "properties": {"a": {"type": "integer"}, "page": {"type": "object", "additionalProperties": False}},
                },
            },
            ("filter", "page"),
            {"filter": {"a": 0, "page": {"unknown": "x"}}},
            True,
            "3.0.2",
        ),
        (
            {"in": "query", "schema": {"type": "object", "additionalProperties": {"type": "string"}}},
            ("filter",),
            {"filter": {"env": False, "tier": 5}},
            False,
            "3.0.2",
        ),
        (
            {"in": "query", "style": "deepObject", "explode": True, "schema": ALL_OF_OBJECT_PARAMETER},
            ("filter",),
            {"filter": {"a": 5}},
            False,
            "3.0.2",
        ),
    ],
    ids=[
        "form-exploded",
        "form-exploded-by-default",
        "form-not-exploded",
        "deep-object",
        "nested-reference",
        "nested-type-next-to-reference",
        "json-content",
        "header",
        "nested-member",
        "map-of-strings",
        "all-of-valid",
    ],
)
def test_negative_data_rejection_on_additional_properties_of_object_parameter(
    ctx, parameter, path, value, reported, version
):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [{"name": "filter", "required": True, **parameter}]}}},
        components={
            "schemas": {
                "Nested": {
                    **_QUERY_OBJECT,
                    "properties": {"a": {"type": "integer"}, "page": {"$ref": "#/components/schemas/Page"}},
                },
                "Page": {"type": "object", "properties": {"n": {"type": "integer"}}},
                "Typed": {
                    "type": "object",
                    "properties": {
                        "page": {
                            "$ref": "#/components/schemas/Limited",
                            "type": "object",
                            "properties": {"n": {"type": "integer"}},
                        }
                    },
                },
                "Limited": {"maxProperties": 1},
            }
        },
        version=version,
    )

    # Accepts any request, like a server that ignores unknown parameters
    @app.route("/items")
    def items():
        return jsonify({})

    operation = ctx.openapi.load_app_schema(app)["/items"]["GET"]
    location = ParameterLocation(parameter["in"])
    container = LOCATION_TO_CONTAINER[location]
    case = operation.Case(
        _meta=build_metadata(
            **{container: GenerationMode.NEGATIVE},
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(
                _additional_properties_mutation(
                    location, path, "".join(f"/properties/{name}" for name in path), path[-1]
                ),
            ),
        ),
        **{container: operation.get_parameter_serializer(location.value)(deepclone(value))},
    )
    _assert_rejection(case, case.call(), reported=reported)


_FILTER_DROPPED = _mutation(OperatorKind.VALUE_VIOLATOR, ("required",), parameter="filter")
_FILTER_RETYPED = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="filter")
_FILTER_MEMBER_DROPPED = Mutation(
    path=("filter",),
    parameter_location=ParameterLocation.QUERY,
    schema_pointer="/properties/filter",
    channel=MutationChannel.SCHEMA,
    operator=OperatorKind.NEGATE_CONSTRAINTS,
    keywords=("required",),
    parameter="a",
    original_value=None,
    new_value=None,
)


@pytest.mark.parametrize(
    ("style", "explode", "required", "mutation", "query", "reported"),
    [
        ("form", True, True, _FILTER_DROPPED, {}, True),
        ("form", True, True, _FILTER_RETYPED, {"filter": ""}, True),
        ("form", True, True, _FILTER_MEMBER_DROPPED, {"filter": {"b": "x"}}, True),
        ("form", True, False, _FILTER_MEMBER_DROPPED, {"filter": {"b": "x"}}, False),
        ("form", False, True, _FILTER_RETYPED, {"filter": ""}, True),
        ("form", False, True, _FILTER_MEMBER_DROPPED, {"filter": {"b": "x"}}, True),
        ("form", False, False, _FILTER_MEMBER_DROPPED, {"filter": {"b": "x"}}, True),
        ("deepObject", True, True, _FILTER_DROPPED, {}, True),
        ("deepObject", True, True, _FILTER_MEMBER_DROPPED, {"filter": {"b": "x"}}, True),
    ],
    ids=[
        "form-exploded-dropped",
        "form-exploded-retyped",
        "form-exploded-member-dropped",
        "form-exploded-optional-reads-as-absent",
        "form-retyped",
        "form-member-dropped",
        "form-optional-member-dropped",
        "deep-object-dropped",
        "deep-object-member-dropped",
    ],
)
def test_negative_data_rejection_on_query_object_without_required_member(
    ctx, style, explode, required, mutation, query, reported
):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "filter",
                            "in": "query",
                            "required": required,
                            "style": style,
                            "explode": explode,
                            "schema": {
                                "type": "object",
                                "properties": {"a": {"type": "integer"}},
                                "required": ["a"],
                            },
                        }
                    ]
                }
            }
        },
    )

    # Accepts any query, like a server that does not validate it
    @app.route("/items")
    def items():
        return jsonify({})

    operation = ctx.openapi.load_app_schema(app)["/items"]["GET"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(mutation,),
        ),
        query=operation.get_parameter_serializer("query")(query),
    )
    _assert_rejection(case, case.call(), reported=reported)


_NESTED_MEMBER = {
    "type": "object",
    "properties": {
        "x": {"type": "integer"},
        "items": {"type": "array", "items": {"type": "integer"}},
        "deep": {"$ref": "#/components/schemas/Deep"},
    },
    "required": ["x"],
    "additionalProperties": False,
}


@pytest.mark.parametrize("style", ["deepObject", "form"])
@pytest.mark.parametrize(
    ("member", "value", "reported"),
    [
        (_NESTED_MEMBER, {"a": {"x": 0}}, False),
        (_NESTED_MEMBER, {"a": {"x": 0, "items": [1, 2]}}, False),
        (_NESTED_MEMBER, {"a": {"x": 0, "items": []}}, False),
        (_NESTED_MEMBER, {"a": {"x": 0, "deep": {"y": 1}}}, False),
        ({"type": "object"}, {"a": {}}, False),
        (_NESTED_MEMBER, {"a": {"items": [1, 2]}}, True),
        (_NESTED_MEMBER, {"a": {"x": "abc"}}, True),
        (_NESTED_MEMBER, {"a": {"x": {"y": 1}}}, True),
        (_NESTED_MEMBER, {"a": {"x": 0, "deep": {"z": 1}}}, True),
        (_NESTED_MEMBER, {"a": {"x": 0, "unknown": 1}}, True),
        (_NESTED_MEMBER, {"ab": {"x": 0}}, True),
        (_NESTED_MEMBER, {}, True),
    ],
    ids=[
        "valid",
        "valid-array",
        "valid-empty-array",
        "valid-reference",
        "valid-empty-object",
        "without-nested-required",
        "text-as-integer",
        "object-as-integer",
        "reference-without-required",
        "undeclared-nested",
        "other-member",
        "nothing-sent",
    ],
)
def test_negative_data_rejection_on_query_object_with_nested_required_member(
    ctx, response_factory, style, member, value, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                {
                    "name": "filter",
                    "in": "query",
                    "required": True,
                    "style": style,
                    "explode": True,
                    "schema": {"type": "object", "properties": {"a": member, "ab": {}}, "required": ["a"]},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        components={
            "schemas": {"Deep": {"type": "object", "properties": {"y": {"type": "integer"}}, "required": ["y"]}}
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_ADDITIONAL_PROPERTIES_MUTATION,),
        ),
        query=operation.get_parameter_serializer("query")({"filter": deepclone(value), "extra": "1"}),
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


_QUERY_TYPE_MUTATION = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="key")
_HEADER_KEY_MUTATION = _mutation(
    OperatorKind.NEGATE_CONSTRAINTS, ("minimum",), parameter="X-Key", location=ParameterLocation.HEADER
)


def test_negative_data_rejection_ignores_extra_headers_when_query_value_is_wire_identical(
    response_factory, sample_schema
):
    # `?key=7` is the same bytes a valid request sends, and unknown headers are ignored by servers.
    operation = sample_schema["/test"]["POST"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="violates `type` at /properties/key (was integer, became string)",
            parameter="key",
            parameter_location=ParameterLocation.QUERY,
            mutations=(_QUERY_TYPE_MUTATION,),
        ),
        query={"key": "7"},
        headers={"X-Key": 7, "X-Extra": "junk"},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def _wire_identical_case(schema, other_header, *mutations):
    operation = schema["/test"]["POST"]
    return operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter="key",
            parameter_location=ParameterLocation.QUERY,
            mutations=(_QUERY_TYPE_MUTATION, *mutations),
        ),
        query={"key": "7"},
        headers=other_header,
    )


_OTHER_HEADER_MUTATION = _mutation(
    OperatorKind.NEGATE_CONSTRAINTS, ("not",), parameter="X-Other", location=ParameterLocation.HEADER
)


def _wire_identical_schema(ctx, header_schema, **kwargs):
    return ctx.openapi.load_schema(
        {
            "/test": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("query", "key", {"type": "integer", "minimum": 5}, required=None),
                        ctx.openapi.parameter("header", "X-Other", header_schema, required=None),
                    ]
                }
            }
        },
        **kwargs,
    )


def test_negative_data_rejection_ignores_valid_header_array_beside_wire_identical_query(ctx, response_factory):
    schema = _wire_identical_schema(ctx, {"type": "array", "items": {"type": "string"}})
    case = _wire_identical_case(schema, {"X-Other": ["a"]})
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_ignores_header_with_self_referencing_schema_beside_wire_identical_query(
    ctx, response_factory
):
    schema = _wire_identical_schema(
        ctx,
        {"$ref": "#/components/schemas/Name"},
        components={"schemas": {"Name": {"anyOf": [{"type": "string"}, {"$ref": "#/components/schemas/Name"}]}}},
    )
    case = _wire_identical_case(schema, {"X-Other": "abc"})
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_ignores_header_behind_reference_beside_wire_identical_query(ctx, response_factory):
    schema = _wire_identical_schema(
        ctx,
        {"$ref": "#/components/schemas/Name"},
        components={"schemas": {"Name": {"$ref": "#/components/schemas/String"}, "String": {"type": "string"}}},
    )
    case = _wire_identical_case(schema, {"X-Other": "abc", "X-Extra": "junk"})
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_keeps_checking_when_another_location_has_an_unreadable_schema(ctx, response_factory):
    # `multipleOf: 0` builds no validator, so that location's values cannot be cleared.
    schema = _wire_identical_schema(ctx, {"type": "integer", "multipleOf": 0})
    case = _wire_identical_case(schema, {"X-Other": 7}, _OTHER_HEADER_MUTATION)
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


def test_negative_data_rejection_ignores_repeated_query_value_with_unreadable_schema(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items/{id}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "id", {"type": "string"}),
                ctx.openapi.parameter("query", "key", {"type": "integer", "multipleOf": 0}, required=None),
            ]
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        path_parameters={"id": "abc"},
        query={"key": [7, 8]},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


TRANSPORTS = pytest.mark.parametrize("transport", ["network", "wsgi"])


def _token_operation(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("header", "X-Token", {"type": "string"}),
                        ctx.openapi.parameter("query", "page", {"type": "integer"}),
                    ],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        }
    )

    @app.route("/items")
    def items():
        is_valid = "X-Token" in request.headers and request.args.get("page", type=int) is not None
        return jsonify(request.headers.get("X-Token")), 200 if is_valid else 400

    if transport == "network":
        schema = schemathesis.openapi.from_url(app_runner.openapi_url(app))
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    return schema["/items"]["GET"]


def _is_negated_in_several_locations(case):
    return case.meta.phase.data.parameter_location is None


@TRANSPORTS
@pytest.mark.hypothesis_nested
def test_negative_data_rejection_with_left_out_header_kept_in_session(ctx, app_runner, transport):
    operation = _token_operation(ctx, app_runner, transport)
    session = requests.Session()
    session.headers["X-Token"] = "valid"
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    @run_given(case=strategy.filter(_is_negated_in_several_locations), max_examples=50, derandomize=True)
    def test(case):
        response = case.call_and_validate(session=session, checks=[negative_data_rejection])
        assert (response.json() is None) == ("X-Token" not in case.headers)


@TRANSPORTS
@pytest.mark.hypothesis_nested
def test_left_out_header_set_on_case_is_sent(ctx, app_runner, transport):
    operation = _token_operation(ctx, app_runner, transport)
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE)

    @run_given(case=strategy.filter(_is_negated_in_several_locations), max_examples=10, derandomize=True)
    def test(case):
        case.headers["X-Token"] = "chosen"
        assert case.call().json() == "chosen"


_NAME_FIELD = {"in": "formData", "name": "a", "required": True, "type": "string", "enum": ["x"]}


@TRANSPORTS
@pytest.mark.parametrize(
    ("media_type", "parameter"),
    [
        (
            "application/json",
            {"in": "body", "name": "body", "required": True, "schema": {"type": "object", "enum": [{"a": "x"}]}},
        ),
        ("application/x-www-form-urlencoded", _NAME_FIELD),
        ("multipart/form-data", _NAME_FIELD),
    ],
    ids=["json", "form", "multipart"],
)
@pytest.mark.hypothesis_nested
def test_left_out_content_type_is_not_sent_with_body(ctx, app_runner, transport, media_type, parameter):
    content_type = {"in": "header", "name": "Content-Type", "required": True, "type": "string", "enum": [media_type]}
    app = ctx.openapi.make_flask_app(
        {"/items": {"post": {"consumes": [media_type], "parameters": [content_type, parameter]}}}, version="2.0"
    )
    received = []

    @app.route("/api/items", methods=["POST"])
    def items():
        received.append((request.headers.get("Content-Type"), request.get_data()))
        return jsonify({}), 200 if "Content-Type" in request.headers else 415

    if transport == "network":
        schema = schemathesis.openapi.from_url(app_runner.openapi_url(app))
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    strategy = schema["/items"]["POST"].as_strategy(generation_mode=GenerationMode.NEGATIVE)

    def leaves_out_only_content_type(case):
        return "Content-Type" not in case.headers and not case.meta.is_negative_at(ParameterLocation.BODY)

    @run_given(case=strategy.filter(leaves_out_only_content_type), max_examples=5, derandomize=True)
    def test(case):
        response = case.call_and_validate(checks=[negative_data_rejection])
        sent_type, sent_body = received[-1]
        reported = response.request
        reported_body = reported.body.encode() if isinstance(reported.body, str) else reported.body
        assert (sent_type, reported.headers.get("Content-Type")) == (None, None)
        assert sent_body == reported_body
        assert b"x" in sent_body


def test_negative_data_rejection_names_no_parameters_when_several_locations_are_negated(
    response_factory, sample_schema
):
    operation = sample_schema["/test"]["POST"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_QUERY_TYPE_MUTATION, _HEADER_KEY_MUTATION),
        ),
        query={"key": 1},
        headers={"X-Key": 1},
    )
    with pytest.raises(AcceptedNegativeData) as exc:
        negative_data_rejection(check_context(), response_factory.requests(), case)
    assert "- query: violates `type` at /properties/key" in exc.value.message
    assert "- header: violates `minimum` at /properties/X-Key" in exc.value.message
    assert "parameters" not in exc.value.message


def test_negative_data_rejection_ignores_headers_on_operation_without_header_parameters(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items/{id}",
        {"parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})]},
    )
    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        path_parameters={"id": "abc"},
        headers={"X-Extra": "1"},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


@pytest.fixture
def path_and_query_schema(ctx):
    return ctx.openapi.load_schema(
        {
            "/items/{id}": {
                "get": {
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "integer", "minimum": 1}},
                        {"name": "key", "in": "query", "required": True, "schema": {"type": "integer", "minimum": 1}},
                        {"name": "X-Key", "in": "header", "required": True, "schema": {"type": "integer"}},
                    ]
                }
            }
        }
    )


def _path_and_query_case(schema, path_parameters, query, headers, mutations):
    meta = build_metadata(generation_modes=[GenerationMode.NEGATIVE], mutations=mutations)
    meta.components = {
        mutation.parameter_location: ComponentInfo(mode=GenerationMode.NEGATIVE) for mutation in mutations
    }
    return schema["/items/{id}"]["GET"].Case(
        _meta=meta,
        path_parameters=path_parameters,
        query=query,
        headers=headers,
    )


NULLABLE_BOOLEAN = {"type": "boolean", "nullable": True}


@pytest.mark.parametrize(
    ("version", "parameters", "query", "reported"),
    [
        ("3.0.2", {"flag": {"schema": NULLABLE_BOOLEAN, "allowEmptyValue": True}}, {"flag": "abc"}, True),
        ("3.0.2", {"flag": {"schema": NULLABLE_BOOLEAN}}, {"flag": "abc"}, True),
        ("3.0.2", {"flag": {"schema": {"type": "boolean"}, "allowEmptyValue": True}}, {"flag": "abc"}, True),
        ("3.1.0", {"flag": {"schema": {"type": ["boolean", "null"]}, "allowEmptyValue": True}}, {"flag": "abc"}, True),
        ("3.0.2", {"flag": {"schema": {"type": "boolean"}}}, {"flag": "abc"}, True),
        (
            "3.0.2",
            {
                "compressed": {"schema": NULLABLE_BOOLEAN, "allowEmptyValue": True},
                "full_size": {"schema": {**NULLABLE_BOOLEAN, "default": False}, "allowEmptyValue": True},
            },
            {"compressed": "abc", "full_size": "xyz"},
            True,
        ),
        ("3.0.2", {"flag": {"schema": NULLABLE_BOOLEAN, "allowEmptyValue": True}}, {"flag": "true"}, False),
        ("3.0.2", {"ids": {"schema": {"type": "array", "items": {"type": "integer"}}}}, {"ids": "5"}, False),
        (
            "3.0.2",
            {
                "ids": {"schema": {"type": "array", "items": {"type": "integer"}}},
                "flag": {"schema": NULLABLE_BOOLEAN, "allowEmptyValue": True},
            },
            {"ids": "5", "flag": "abc"},
            True,
        ),
        ("3.1.0", {"mode": {"schema": {"const": "on"}}}, {"mode": "abc"}, True),
        ("3.0.2", {"anything": {"schema": {}}}, {"anything": "abc"}, False),
        ("3.1.0", {"ids": {"schema": INTEGER_THEN_STRINGS}}, {"ids": ["1.0", "a"]}, False),
    ],
    ids=[
        "nullable-with-empty-value",
        "nullable",
        "empty-value",
        "openapi-31-type-list",
        "plain",
        "two-parameters",
        "valid-on-the-wire",
        "array",
        "beside-array",
        "const",
        "untyped",
        "array-prefix-items",
    ],
)
def test_negative_data_rejection_reports_type_mutations_of_wrapped_scalar_query(
    ctx, version, parameters, query, reported
):
    app = ctx.openapi.make_flask_app(
        {
            "/thumb": {
                "get": {
                    "parameters": [{"name": name, "in": "query", **extra} for name, extra in parameters.items()],
                }
            }
        },
        version=version,
    )

    @app.route("/thumb")
    def thumb():
        return jsonify({})

    operation = ctx.openapi.load_app_schema(app)["/thumb"]["GET"]
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=tuple(_mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter=name) for name in query),
        ),
        query=query,
    )
    response = case.call()
    _assert_rejection(case, response, reported=reported)


_PATH_TYPE_MUTATION = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="id", location=ParameterLocation.PATH)
_HEADER_TYPE_MUTATION = _mutation(
    OperatorKind.CHANGE_TYPE, ("type",), parameter="X-Key", location=ParameterLocation.HEADER
)


def test_negative_data_rejection_ignores_type_mutations_wire_identical_in_every_location(
    response_factory, path_and_query_schema
):
    case = _path_and_query_case(
        path_and_query_schema,
        {"id": "7"},
        {"key": "7"},
        {"X-Key": "7"},
        (_PATH_TYPE_MUTATION, _QUERY_TYPE_MUTATION),
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


@pytest.mark.parametrize(
    ("path_schema", "style", "value", "reported"),
    [
        # Integer `5` reaches the server as the text `5`, which these schemas accept as a string.
        ({"enum": ["5"]}, "simple", 5, False),
        ({"type": ["integer", "string"], "minimum": 10}, "simple", 5, False),
        ({"anyOf": [{"type": "string"}]}, "simple", 5, False),
        ({"anyOf": [{"type": "string", "minLength": 2}, {"type": "integer"}]}, "label", EncodedPath(".a"), True),
    ],
    ids=["enum-string", "type-list-minimum", "any-of-string", "label-any-of-short-string"],
)
def test_negative_data_rejection_reads_path_type_mutation_as_sent(
    ctx, response_factory, path_schema, style, value, reported
):
    schema = ctx.openapi.load_schema(
        {
            "/items/{id}": {
                "get": {
                    "parameters": [{**ctx.openapi.parameter("path", "id", path_schema), "style": style}],
                }
            }
        },
        version="3.1.0",
    )
    case = _path_and_query_case(schema, {"id": value}, None, None, (_PATH_TYPE_MUTATION,))
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("parameter", "query"),
    [("id", {"other": "5"}), ("ghost", {"ghost": "5"})],
    ids=["missing-from-query", "undeclared"],
)
def test_negative_data_rejection_reports_type_mutation_of_query_parameter(ctx, response_factory, parameter, query):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Invalid type string (expected integer)",
            parameter=parameter,
            parameter_location=ParameterLocation.QUERY,
        ),
        query=query,
    )
    with pytest.raises(AcceptedNegativeData, match=f"parameter `{parameter}` in query - invalid type string"):
        negative_data_rejection(check_context(), response_factory.requests(status_code=200), case)


@pytest.mark.parametrize(
    ("query", "headers", "mutations"),
    [
        ({"key": "abc"}, {"X-Key": "7"}, (_PATH_TYPE_MUTATION, _QUERY_TYPE_MUTATION)),
        ({"key": 7}, {"X-Key": "bad"}, (_PATH_TYPE_MUTATION, _HEADER_TYPE_MUTATION)),
    ],
    ids=["query-not-numeric", "header-not-numeric"],
)
def test_negative_data_rejection_reports_when_one_location_stays_invalid_on_the_wire(
    response_factory, path_and_query_schema, query, headers, mutations
):
    case = _path_and_query_case(path_and_query_schema, {"id": "7"}, query, headers, mutations)
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


@pytest.mark.parametrize(("value", "reported"), [("-1", True), ("5", False)], ids=["below-minimum", "valid"])
def test_negative_data_rejection_validates_numeric_wire_value_against_query_schema(
    response_factory, path_and_query_schema, value, reported
):
    case = _path_and_query_case(path_and_query_schema, {"id": 7}, {"key": value}, {"X-Key": 7}, (_QUERY_TYPE_MUTATION,))
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ({"schema": {"type": "string"}}, -6.922717852139307e16),
        ({"schema": {"type": "string"}}, []),
        ({"schema": {"type": "integer"}, "allowEmptyValue": True}, {}),
        ({"schema": {"type": "boolean"}}, "True"),
        ({"schema": {"type": "boolean"}}, "yes"),
        ({"schema": {"type": "boolean"}}, "OFF"),
        ({"schema": {"type": "boolean"}}, 0),
        ({"schema": {"allOf": [{"type": "integer"}, {"description": "Page size"}]}}, "5"),
        ({"schema": {"allOf": [{"minimum": 1}, {"type": "integer"}]}}, "5"),
        ({"schema": {"allOf": [{"type": "integer"}, {"type": "number", "minimum": 1}]}}, "5"),
    ],
    ids=[
        "number-becomes-string",
        "empty-list-is-omitted",
        "empty-object-becomes-blank",
        "capitalized-boolean",
        "yes-boolean",
        "uppercase-off-boolean",
        "integer-boolean",
        "all-of-typed-and-untyped",
        "all-of-untyped-and-typed",
        "all-of-integer-and-number",
    ],
)
def test_negative_data_rejection_validates_serialized_query(ctx, response_factory, parameter, value):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [{"name": "value", "in": "query", "required": False, **parameter}],
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"value": value},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    assert negative_data_rejection(check_context(), response, case) is None


@pytest.mark.parametrize("declared_type", ["integer", "number"])
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
def test_negative_data_rejection_blank_numeric_query(ctx, response_factory, declared_type, required):
    # Frameworks read a blank optional value as an absent one.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "year", {"type": declared_type}, required=required)],
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"year": ""},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=required)


@pytest.mark.parametrize(
    ("query", "headers", "reported"),
    [
        ({"title": 5}, {"X-Mode": " 3 "}, False),
        ({"limit": "", "title": 5}, {"X-Mode": " 3 "}, False),
        ({"title": "a", "flag": "true"}, {"X-Mode": " 3 "}, False),
        ({"title": "a", "limit": 5}, {"X-Mode": " 3 "}, False),
        ({"flag": None, "title": 5}, {"X-Mode": " 3 "}, False),
        ({"title": ["a", "b"]}, {"X-Mode": " 3 "}, False),
        ({"title": 5}, {"X-Mode": "bad"}, True),
    ],
    ids=[
        "integer-sent-as-string",
        "blank-optional-before-sent",
        "boolean-text",
        "valid-integer",
        "unsent-before-sent",
        "repeated",
        "bad-header",
    ],
)
def test_negative_data_rejection_validates_query_and_headers_as_sent(ctx, response_factory, query, headers, reported):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "flag", {"type": "boolean"}, required=None),
                ctx.openapi.parameter("query", "title", {"type": "string"}),
                ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None),
                ctx.openapi.parameter("header", "X-Mode", {"type": "string", "maxLength": 2}, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE, headers=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]
        ),
        query=query,
        headers=headers,
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=reported)


DEEP_OBJECT_FIELDS = {"type": "object", "additionalProperties": {"type": "string", "maxLength": 5}}
DEEP_OBJECT_FORM = {"type": "object", "properties": {"fields": DEEP_OBJECT_FIELDS}, "additionalProperties": False}
# Components that reference other components stay `$ref`s after loading.
DEEP_OBJECT_COMPONENTS = {
    "schemas": {
        "Form": {
            "type": "object",
            "properties": {"fields": {"$ref": "#/components/schemas/Fields"}},
            "additionalProperties": False,
        },
        "Fields": {"type": "object", "additionalProperties": {"$ref": "#/components/schemas/Member"}},
        "Member": {"type": "string", "maxLength": 5},
    }
}
DEEP_OBJECT_MEMBERS = pytest.mark.parametrize(
    ("member", "reported"),
    [
        (None, False),
        (True, False),
        (12, False),
        ([], False),
        (2.7270633252329124e16, True),
        (["far too long", "ok"], False),
        (["far too long", "also too long"], True),
        ('["ok"]', True),
    ],
    ids=["null", "boolean", "number", "empty-list", "too-long", "repeated", "repeated-too-long", "json-array-text"],
)


def _additional_properties_mutation(location, path, pointer, parameter=None):
    return Mutation(
        path=path,
        parameter_location=location,
        schema_pointer=pointer,
        channel=MutationChannel.SCHEMA,
        operator=OperatorKind.NEGATE_CONSTRAINTS,
        keywords=("additionalProperties",),
        parameter=parameter,
        original_value=None,
        new_value=None,
    )


@pytest.mark.parametrize(
    ("parameter", "path", "pointer"),
    [
        (
            {"name": "fields", "in": "query", "style": "deepObject", "explode": True, "schema": DEEP_OBJECT_FIELDS},
            ("fields",),
            "/properties/fields",
        ),
        (
            {
                "name": "fields",
                "in": "query",
                "style": "deepObject",
                "explode": True,
                "schema": {"$ref": "#/components/schemas/Fields"},
            },
            ("fields",),
            "/properties/fields",
        ),
        (
            {
                "name": "fields",
                "in": "query",
                "style": "deepObject",
                "explode": True,
                "schema": {"type": "object", "additionalProperties": {"$ref": "#/components/schemas/Member"}},
            },
            ("fields",),
            "/properties/fields",
        ),
        (
            {
                "name": "fields",
                "in": "query",
                "style": "deepObject",
                "explode": True,
                "schema": {"anyOf": [DEEP_OBJECT_FIELDS, {"type": "string"}]},
            },
            ("fields",),
            "/properties/fields",
        ),
        (
            {
                "name": "query",
                "in": "querystring",
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": DEEP_OBJECT_FORM,
                        "encoding": {"fields": {"style": "deepObject"}},
                    }
                },
            },
            ("query", "fields"),
            "/properties/query/properties/fields",
        ),
        (
            {
                "name": "query",
                "in": "querystring",
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {
                            "type": "object",
                            "properties": {"fields": {"$ref": "#/components/schemas/Fields"}},
                            "additionalProperties": False,
                        },
                        "encoding": {"fields": {"style": "deepObject"}},
                    }
                },
            },
            ("query", "fields"),
            "/properties/query/properties/fields",
        ),
        (
            {
                "name": "query",
                "in": "querystring",
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {"$ref": "#/components/schemas/Form"},
                        "encoding": {"fields": {"style": "deepObject"}},
                    }
                },
            },
            ("query", "fields"),
            "/properties/query/properties/fields",
        ),
        (
            {
                "name": "query",
                "in": "querystring",
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {"allOf": [DEEP_OBJECT_FORM]},
                        "encoding": {"fields": {"style": "deepObject"}},
                    }
                },
            },
            ("query", "fields"),
            "/properties/query/properties/fields",
        ),
    ],
    ids=[
        "query",
        "query-nested-ref",
        "query-member-ref",
        "query-object-or-string",
        "querystring",
        "querystring-property-ref",
        "querystring-nested-ref",
        "querystring-all-of",
    ],
)
@DEEP_OBJECT_MEMBERS
def test_negative_data_rejection_reads_deep_object_query_members_as_sent(
    ctx, response_factory, parameter, path, pointer, member, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"parameters": [parameter]},
        version="3.2.0",
        components=DEEP_OBJECT_COMPONENTS,
    )
    query = {"V": member, "W": "ok"}
    for name in reversed(path):
        query = {name: query}
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_additional_properties_mutation(ParameterLocation.QUERY, path, pointer, "fields"),),
        ),
        query=operation.get_parameter_serializer("query")(query),
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("parameter", "path"),
    [
        (
            {"name": "fields", "in": "query", "style": "deepObject", "explode": True, "schema": DEEP_OBJECT_FIELDS},
            ("fields",),
        ),
        (
            {
                "name": "query",
                "in": "querystring",
                "content": {"application/x-www-form-urlencoded": {"schema": DEEP_OBJECT_FORM}},
            },
            ("query", "fields"),
        ),
    ],
    ids=["query", "querystring"],
)
def test_negative_data_rejection_reports_deep_object_sent_with_plain_value(ctx, response_factory, parameter, path):
    operation = ctx.openapi.load_operation("GET /items", {"parameters": [parameter]}, version="3.2.0")
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_additional_properties_mutation(ParameterLocation.QUERY, path, "/properties/fields", "fields"),),
        ),
        query={"fields": "plain", "fields[V]": "ok"},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=True)


def test_negative_data_rejection_reports_invalid_query_beside_negated_path(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None)],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query={"limit": "abc"},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response, case)


@pytest.mark.parametrize(
    ("query", "transport_kwargs", "reported"),
    [
        ({}, {"json": {"name": "valid"}}, False),
        ({}, None, True),
        ({"limit": "abc"}, {"json": {"name": "valid"}}, True),
        ({"limit": 1}, None, True),
    ],
    ids=["body-replaced", "body-sent", "body-replaced-beside-invalid-query", "body-sent-beside-valid-query"],
)
def test_negative_data_rejection_skips_body_replaced_by_caller(
    ctx, response_factory, query, transport_kwargs, reported
):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None)],
            "requestBody": ctx.openapi.request_body({"type": "object", "properties": {"name": {"type": "string"}}}),
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE if query else None,
            body=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query=query,
        body={"name": 5},
        media_type="application/json",
    )
    context = check_context(transport_kwargs=transport_kwargs)
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=reported, context=context)


@pytest.mark.parametrize(
    ("generated", "passed", "reported"),
    [("abc", "5", False), ("5", "abc", True)],
    ids=["valid-passed", "invalid-passed"],
)
def test_negative_data_rejection_validates_query_passed_to_call(ctx, app_runner, generated, passed, reported):
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200))
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})]}
    )
    case = _negative_case(operation, ParameterLocation.QUERY, "limit", query={"limit": generated})

    response = case.call(base_url=app_runner.openapi_url(app, path=""), params={"limit": passed})

    _assert_rejection(case, response, reported=reported)


def test_negative_data_rejection_validates_repeated_query_with_allowed_empty_value(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                {
                    "name": "page",
                    "in": "query",
                    "schema": {"anyOf": [{"type": "integer"}, {"type": "string", "enum": ["first"]}]},
                    "allowEmptyValue": True,
                },
                ctx.openapi.parameter("query", "filter_dead", {"type": "boolean"}, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_mutation(OperatorKind.NEGATE_CONSTRAINTS, ("anyOf",), parameter="page"),),
        ),
        query={"page": ["not-an-integer", ""], "filter_dead": True},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    assert negative_data_rejection(check_context(), response, case) is None


@pytest.mark.parametrize(
    ("parameter", "value", "query", "reported"),
    [
        ({"schema": {"type": "string"}}, ["first", "second"], "title=first&title=second", False),
        ({"schema": {"type": "string", "maxLength": 3}}, ["long", "ok"], "title=long&title=ok", False),
        ({"schema": {"enum": ["ok"]}}, ["bad", "worse"], "title=bad&title=worse", True),
        ({"schema": {"enum": ["ok"]}}, ["bad", "ok"], "title=bad&title=ok", False),
        (
            {"schema": {"enum": ["asc"]}, "allowEmptyValue": True},
            ["null", "key", ""],
            "title=null&title=key&title=",
            False,
        ),
        ({"schema": {"enum": ["asc"]}}, ["null", "key", ""], "title=null&title=key&title=", True),
        ({"schema": {"type": "string"}}, [[{"key": "value"}]], "title=%5B%7B%22key%22%3A+%22value%22%7D%5D", False),
        ({"schema": {"enum": ["asc"]}}, [[{"key": "value"}]], "title=%5B%7B%22key%22%3A+%22value%22%7D%5D", True),
        (
            {"schema": {"type": "string", "maxLength": 200}, "allowEmptyValue": True},
            [[{"key": "value"}]],
            "title=%5B%7B%22key%22%3A+%22value%22%7D%5D",
            False,
        ),
        (
            {"schema": {"type": "array", "items": {"enum": ["ok"]}}},
            ["bad", "ok"],
            "title=bad&title=ok",
            True,
        ),
        *(
            ({"schema": {"type": "number", "maximum": 10}}, ["bad", text], f"title=bad&title={text}", False)
            for text in ("nan", "inf", "-Infinity", "1e400")
        ),
        ({"schema": {"type": "boolean"}}, ["abc", "yes"], "title=abc&title=yes", False),
        ({"schema": {"type": "boolean"}}, ["abc", "On"], "title=abc&title=On", False),
        ({"schema": {"type": "boolean"}}, ["abc", "enabled"], "title=abc&title=enabled", True),
    ],
    ids=[
        "repeated-values",
        "one-value-valid",
        "all-values-invalid",
        "enum-value-valid",
        "repeated-allowed-empty-value",
        "repeated-all-invalid",
        "nested-list-sends-object-text",
        "nested-list-object-text-invalid",
        "nested-list-object-text-with-allowed-empty-value",
        "declared-array",
        "repeated-nan",
        "repeated-inf",
        "repeated-negative-infinity",
        "repeated-overflow",
        "boolean-text-element",
        "repeated-boolean-text",
        "repeated-unknown-boolean-text",
    ],
)
def test_negative_data_rejection_validates_scalar_query_by_sent_values(
    ctx, response_factory, parameter, value, query, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [{"name": "title", "in": "query", **parameter}],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_mutation(OperatorKind.NEGATE_CONSTRAINTS, ("enum",), parameter="title"),),
        ),
        query={"title": value},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    assert response.request.url == f"http://127.0.0.1/items?{query}"
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("license_required", "license", "collection", "path", "url", "reported"),
    [
        (False, [], "", "/audio", "http://127.0.0.1/audio?collection=", False),
        (False, None, "", "/audio", "http://127.0.0.1/audio?collection=", False),
        (True, [], "", "/audio", "http://127.0.0.1/audio?collection=", True),
        (False, [], "bogus", "/audio", "http://127.0.0.1/audio?collection=bogus", True),
        (False, [], "", "/other", "http://127.0.0.1/other?collection=", False),
        (False, [], ["bogus", ""], "/audio", "http://127.0.0.1/audio?collection=bogus&collection=", False),
        (False, [], ["tag"], "/audio", "http://127.0.0.1/audio?collection=tag", False),
        (False, None, ["bogus", "worse"], "/audio", "http://127.0.0.1/audio?collection=bogus&collection=worse", True),
    ],
    ids=[
        "empty-list",
        "none",
        "required",
        "invalid-sibling",
        "other-path",
        "repeated-sibling",
        "list-sibling",
        "repeated-invalid-sibling",
    ],
)
def test_negative_data_rejection_validates_optional_query_omitted_on_the_wire(
    ctx, response_factory, license_required, license, collection, path, url, reported
):
    operation = ctx.openapi.load_operation(
        "GET /audio",
        {
            "parameters": [
                {
                    "name": "license",
                    "in": "query",
                    "required": license_required,
                    "allowEmptyValue": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "collection",
                    "in": "query",
                    "allowEmptyValue": True,
                    "schema": {"type": "string", "enum": ["tag", "source", "creator"]},
                },
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("enum",), parameter="license"),
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("enum",), parameter="collection"),
            ),
        ),
        query={"license": license, "collection": collection},
    )
    response = response_factory.requests()
    response.request.prepare_url(f"http://127.0.0.1{path}", case.as_transport_kwargs()["params"])

    assert response.request.url == url
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("authority", "reported"),
    [("0", False), (0, False), ("yes", False), ("enabled", True)],
    ids=["zero-text", "zero-integer", "yes", "unknown-text"],
)
def test_negative_data_rejection_validates_boolean_text_beside_another_mutation(
    ctx, response_factory, authority, reported
):
    operation = ctx.openapi.load_operation(
        "GET /audio",
        {
            "parameters": [
                ctx.openapi.parameter("query", "title", {"type": "string", "minLength": 1}, required=None),
                ctx.openapi.parameter("query", "authority", {"type": "boolean", "default": False}, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="title"),
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="authority"),
            ),
        ),
        query={"title": 0.0, "authority": authority},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/audio", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=reported)


_NULLABLE_FLAG = {"schema": {"type": "boolean", "nullable": True}, "allowEmptyValue": True}
_NEGATED_NULLABLE_FLAG = _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("anyOf",), parameter="compressed")


@pytest.mark.parametrize(
    ("version", "parameters", "query", "mutations", "path", "url", "reported"),
    [
        (
            "3.0.2",
            [
                {
                    "name": "full_size",
                    "in": "query",
                    "schema": {"type": "boolean", "nullable": True, "default": False},
                    "allowEmptyValue": True,
                },
                {"name": "compressed", "in": "query", **_NULLABLE_FLAG},
            ],
            {"compressed": "null", "full_size": "null"},
            (
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("anyOf",), parameter="full_size"),
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="compressed"),
            ),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=null&full_size=null",
            False,
        ),
        (
            "3.1.0",
            [{"name": "compressed", "in": "query", "schema": {"type": ["boolean", "null"]}}],
            {"compressed": "null"},
            (_mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="compressed"),),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=null",
            False,
        ),
        (
            "2.0",
            [{"name": "compressed", "in": "query", "type": "boolean", "x-nullable": True}],
            {"compressed": "null"},
            (_NEGATED_NULLABLE_FLAG,),
            "/api/thumb",
            "http://127.0.0.1/api/thumb?compressed=null",
            False,
        ),
        (
            "3.0.2",
            [{"name": "compressed", "in": "query", **_NULLABLE_FLAG}],
            {"compressed": "NULL"},
            (_NEGATED_NULLABLE_FLAG,),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=NULL",
            False,
        ),
        (
            "3.0.2",
            [{"name": "compressed", "in": "query", **_NULLABLE_FLAG}],
            {"compressed": "Null"},
            (_NEGATED_NULLABLE_FLAG,),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=Null",
            False,
        ),
        (
            "3.0.2",
            [{"name": "compressed", "in": "query", **_NULLABLE_FLAG}],
            {"compressed": ["bogus", "null"]},
            (_NEGATED_NULLABLE_FLAG,),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=bogus&compressed=null",
            False,
        ),
        (
            "3.0.2",
            [{"name": "compressed", "in": "query", "schema": {"type": "boolean"}}],
            {"compressed": "null"},
            (_mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="compressed"),),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=null",
            True,
        ),
        (
            "3.0.2",
            [
                {"name": "compressed", "in": "query", **_NULLABLE_FLAG},
                {"name": "collection", "in": "query", "schema": {"type": "string", "enum": ["tag"]}},
            ],
            {"compressed": "null", "collection": "bogus"},
            (_NEGATED_NULLABLE_FLAG, _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("enum",), parameter="collection")),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=null&collection=bogus",
            True,
        ),
        (
            "3.0.2",
            [{"name": "compressed", "in": "query", **_NULLABLE_FLAG}],
            {"compressed": "null"},
            (_NEGATED_NULLABLE_FLAG,),
            "/other",
            "http://127.0.0.1/other?compressed=null",
            False,
        ),
        (
            "3.0.2",
            [
                {"name": "full_size", "in": "query", **_NULLABLE_FLAG},
                {"name": "compressed", "in": "query", **_NULLABLE_FLAG},
            ],
            {"full_size": "true", "compressed": "null", "x": []},
            (_ADDITIONAL_PROPERTIES_MUTATION,),
            "/thumb",
            "http://127.0.0.1/thumb?full_size=true&compressed=null",
            False,
        ),
        (
            "3.0.2",
            [
                {"name": "full_size", "in": "query", **_NULLABLE_FLAG},
                {"name": "compressed", "in": "query", **_NULLABLE_FLAG},
            ],
            {"compressed": "null", "": "false"},
            (_ADDITIONAL_PROPERTIES_MUTATION,),
            "/thumb",
            "http://127.0.0.1/thumb?compressed=null&=false",
            False,
        ),
    ],
    ids=[
        "openapi-30-nullable",
        "openapi-31-type-list",
        "swagger-20-x-nullable",
        "uppercase",
        "capitalized",
        "repeated",
        "not-nullable",
        "another-invalid-parameter",
        "other-path",
        "unsent-extra-parameter",
        "sent-extra-parameter",
    ],
)
@pytest.mark.parametrize("phase", [TestPhase.FUZZING, TestPhase.STATEFUL], ids=["fuzzing", "stateful"])
def test_negative_data_rejection_validates_null_text_for_nullable_query(
    ctx, response_factory, version, parameters, query, mutations, path, url, reported, phase
):
    operation = ctx.openapi.load_operation("GET /thumb", {"parameters": parameters}, version=version)
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=mutations,
            phase=phase,
        ),
        query=query,
    )
    response = response_factory.requests()
    response.request.prepare_url(f"http://127.0.0.1{path}", case.as_transport_kwargs()["params"])

    assert response.request.url == url
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize("location", [ParameterLocation.HEADER, ParameterLocation.COOKIE], ids=["header", "cookie"])
@pytest.mark.parametrize(
    ("value", "reported"),
    [("yes", False), ("0", False), ("True", False), ("enabled", True)],
    ids=["yes", "zero", "capitalized", "unknown-text"],
)
def test_negative_data_rejection_validates_boolean_text_in_headers_and_cookies(
    ctx, response_factory, location, value, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter(location.value, "flag", {"type": "boolean"})],
        },
    )
    case = _negative_case(operation, location, "flag", None, **{location.container_name: {"flag": value}})
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("value", "reported"),
    [
        ("a" * 255 + " ", False),
        ("a" * 252 + "\t\t\t\t", False),
        (" \t", True),
        ("a" * 256 + " ", True),
    ],
    ids=["trailing-space", "trailing-tabs", "only-whitespace", "too-long"],
)
@pytest.mark.parametrize("sent_name", ["Idempotency-Key", "idempotency-key"], ids=["same-case", "other-case"])
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
@pytest.mark.parametrize("extra", [{}, {"X-Extra": "1"}], ids=["declared-only", "with-undeclared-header"])
def test_negative_data_rejection_validates_headers_without_surrounding_whitespace(
    ctx, response_factory, value, reported, sent_name, required, extra
):
    # HTTP servers drop leading and trailing spaces and tabs from header values before the application reads them.
    operation = ctx.openapi.load_operation(
        "POST /tasks",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "header",
                    "Idempotency-Key",
                    {"type": "string", "minLength": 1, "maxLength": 255},
                    required=required,
                )
            ],
            "responses": {"201": {"description": "Created"}},
        },
    )
    case = _negative_case(
        operation, ParameterLocation.HEADER, "Idempotency-Key", None, headers={sent_name: value, **extra}
    )
    response = response_factory.requests(status_code=201)
    _assert_rejection(case, response, reported=reported)


def test_negative_data_rejection_reports_object_query_with_another_invalid_parameter(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "title", {"type": "string"}, required=None),
                ctx.openapi.parameter("header", "X-Mode", {"enum": ["fast"]}, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("type",), parameter="title"),
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("enum",), "X-Mode", ParameterLocation.HEADER),
            ),
        ),
        query={"title": {"first": [], "second": None}},
        headers={"X-Mode": "slow"},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response, case)


@pytest.mark.parametrize(
    ("extra_schema", "extra_value", "url"),
    [
        ({"type": "integer"}, 5, "http://127.0.0.1/items"),
        ({"type": "number"}, 1.5, "http://127.0.0.1/items"),
        ({"type": "boolean"}, True, "http://127.0.0.1/items"),
        ({"type": "array", "items": {"type": "integer"}}, [1], "http://127.0.0.1/items"),
        ({"type": "array", "items": {"type": "integer"}}, [1, 2], "http://127.0.0.1/items"),
        ({"enum": ["123"]}, "123", "http://127.0.0.1/items"),
        ({"type": "integer"}, 5, "http://127.0.0.1/items?api_key=secret"),
    ],
    ids=[
        "integer",
        "number",
        "boolean",
        "single-item-array",
        "array",
        "untyped-enum",
        "query-key-added-outside-case",
    ],
)
def test_negative_data_rejection_validates_serialized_query_with_typed_values(
    ctx, response_factory, extra_schema, extra_value, url
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "value", {"type": "string"}, required=None),
                ctx.openapi.parameter("query", "extra", extra_schema, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"value": 42, "extra": extra_value},
    )
    response = response_factory.requests()
    response.request.prepare_url(url, case.as_transport_kwargs()["params"])

    assert negative_data_rejection(check_context(), response, case) is None


@pytest.mark.parametrize(
    ("parameter_schema", "required", "value"),
    [
        ({"type": "integer"}, False, "not-an-integer"),
        ({"type": "integer"}, True, []),
        ({"type": "integer"}, False, "1_0"),
        ({"type": "integer"}, False, " 5"),
        ({"type": "integer"}, False, "\u0665"),
        ({"type": "boolean"}, False, "enabled"),
    ],
    ids=["text", "omitted-required", "underscore", "whitespace", "non-ascii-digit", "unknown-boolean-text"],
)
def test_negative_data_rejection_reports_invalid_serialized_query(
    ctx, response_factory, parameter_schema, required, value
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "value", parameter_schema, required=required)],
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"value": value},
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response, case)


_UNPARSABLE_INTEGER_TEXTS = pytest.mark.parametrize(
    "value", ["1_0", " 5", "\u0665"], ids=["underscore", "whitespace", "non-ascii"]
)


@_UNPARSABLE_INTEGER_TEXTS
def test_negative_data_rejection_reports_unparsable_integer_in_query_array(ctx, response_factory, value):
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter("query", "value", {"type": "integer"}, required=None)]}
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"value": [value]},
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


@_UNPARSABLE_INTEGER_TEXTS
@pytest.mark.parametrize("location", [ParameterLocation.PATH, ParameterLocation.QUERY], ids=["path", "query"])
def test_negative_data_rejection_reports_unparsable_integer_type_mutation(ctx, response_factory, value, location):
    operation = ctx.openapi.load_operation(
        "GET /items/{value}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "value", {"type": "integer"}),
                ctx.openapi.parameter("query", "value", {"type": "integer"}),
            ]
        },
    )
    mutation = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="value", location=location)
    meta = build_metadata(generation_modes=[GenerationMode.NEGATIVE], mutations=(mutation,))
    meta.components = {location: ComponentInfo(mode=GenerationMode.NEGATIVE)}
    case = operation.Case(
        _meta=meta,
        path_parameters={"value": value if location == ParameterLocation.PATH else 1},
        query={"value": value if location == ParameterLocation.QUERY else 1},
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


@_UNPARSABLE_INTEGER_TEXTS
def test_negative_data_rejection_reports_unparsable_integer_in_path_array(ctx, response_factory, value):
    operation = ctx.openapi.load_operation(
        "GET /items/{values}",
        {"parameters": [ctx.openapi.parameter("path", "values", {"type": "array", "items": {"type": "integer"}})]},
    )
    case = operation.Case(
        _meta=build_metadata(path_parameters=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        path_parameters={"values": f"{value},2"},
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


# Servers commonly parse these as floats, so they may legitimately read them as numbers.
@pytest.mark.parametrize("value", ["nan", "inf", "-Infinity", "1e400"])
@pytest.mark.parametrize("location", [ParameterLocation.PATH, ParameterLocation.QUERY], ids=["path", "query"])
def test_negative_data_rejection_ignores_non_finite_numeric_wire_value(ctx, response_factory, value, location):
    operation = ctx.openapi.load_operation(
        "GET /rate/{value}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "value", {"type": "number"}),
                ctx.openapi.parameter("query", "value", {"type": "number"}),
            ]
        },
    )
    mutation = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="value", location=location)
    meta = build_metadata(generation_modes=[GenerationMode.NEGATIVE], mutations=(mutation,))
    meta.components = {location: ComponentInfo(mode=GenerationMode.NEGATIVE)}
    case = operation.Case(
        _meta=meta,
        path_parameters={"value": value if location == ParameterLocation.PATH else 1.5},
        query={"value": value if location == ParameterLocation.QUERY else 1.5},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_ignores_huge_integer_wire_value(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items/{id}",
        {"parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})]},
    )
    mutation = _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="id", location=ParameterLocation.PATH)
    meta = build_metadata(generation_modes=[GenerationMode.NEGATIVE], mutations=(mutation,))
    meta.components = {ParameterLocation.PATH: ComponentInfo(mode=GenerationMode.NEGATIVE)}
    case = operation.Case(_meta=meta, path_parameters={"id": "9" * 400})
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


INTEGER_OR_BOOLEAN = {"type": ["integer", "boolean"], "maximum": 0}


@pytest.mark.parametrize(
    ("schema", "value", "reported"),
    [
        ({"type": "string", "minLength": 3}, 5, True),
        ({"type": "string"}, 5, False),
        ({"type": "string"}, 1, False),
        (INTEGER_OR_BOOLEAN, 1, False),
        (INTEGER_OR_BOOLEAN, EncodedPath("1"), False),
        (INTEGER_OR_BOOLEAN, 5, True),
        (INTEGER_OR_BOOLEAN, "abc", True),
        ({**INTEGER_OR_BOOLEAN, "enum": [0, False]}, 1, True),
        ({"anyOf": [{"type": "integer", "maximum": 0}, {"type": "boolean"}]}, 1, False),
        ({"type": "integer", "maximum": 0}, 1, True),
        ({"type": ["integer", "null"]}, "null", False),
        (INTEGER_STRING_TUPLE, "1,2", False),
        (INTEGER_STRING_TUPLE, "a,1", True),
    ],
    ids=[
        "number-becomes-short-string",
        "number-becomes-string",
        "boolean-text-for-string",
        "boolean-text",
        "encoded-boolean-text",
        "integer-above-maximum",
        "not-integer-or-boolean",
        "boolean-outside-enum",
        "boolean-text-any-of",
        "boolean-text-for-integer",
        "null-text",
        "array-prefix-items",
        "array-prefix-items-wrong-order",
    ],
)
def test_negative_data_rejection_validates_path_value_as_sent(ctx, response_factory, schema, value, reported):
    parameters = [ctx.openapi.parameter("path", "id", schema)]
    _assert_path_rejection(
        ctx, response_factory, "/items/{id}", parameters, {"id": value}, reported=reported, version="3.1.0"
    )


@pytest.mark.parametrize(("other", "reported"), [(1, False), (3, True)], ids=["valid", "invalid"])
def test_negative_data_rejection_checks_path_parameter_beside_boolean_text(ctx, response_factory, other, reported):
    parameters = [
        ctx.openapi.parameter("path", "id", INTEGER_OR_BOOLEAN),
        ctx.openapi.parameter("path", "other", {"enum": [1, 2]}),
    ]
    _assert_path_rejection(
        ctx,
        response_factory,
        "/items/{id}/{other}",
        parameters,
        {"id": 1, "other": other},
        reported=reported,
        version="3.1.0",
    )


def test_negative_data_rejection_ignores_non_finite_element_in_query_array(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /rates", {"parameters": [ctx.openapi.parameter("query", "rate", {"type": "number"}, required=None)]}
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter="rate",
            parameter_location=ParameterLocation.QUERY,
        ),
        query={"rate": [{"a": None}, "nan"]},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def test_negative_data_rejection_ignores_non_finite_item_in_path_array(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /rates/{values}",
        {"parameters": [ctx.openapi.parameter("path", "values", {"type": "array", "items": {"type": "number"}})]},
    )
    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter="values",
            parameter_location=ParameterLocation.PATH,
            mutations=(
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="values", location=ParameterLocation.PATH),
            ),
        ),
        path_parameters={"values": EncodedPath("1.5,inf")},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


_READ_ONLY_COMPONENTS = {
    "schemas": {
        "Item": {
            "type": "object",
            "properties": {"id": {"type": "integer", "readOnly": True}, "name": {"type": "string"}},
            "required": ["id", "name"],
        },
        "Fields": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        "Items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
        "Widget": {
            "allOf": [
                {"$ref": "#/components/schemas/Fields"},
                {"type": "object", "properties": {"id": {"type": "integer", "readOnly": True}}},
            ],
            "required": ["id", "name"],
        },
        "Legacy": {
            "type": "object",
            "properties": {"legacy": {"not": {}}, "name": {"type": "string"}},
            "required": ["name"],
        },
        "Unreadable": {
            "type": "object",
            "properties": {"id": {"type": "integer", "readOnly": True}, "legacy": False},
        },
        "Nullable": {
            "type": "object",
            "nullable": True,
            "properties": {"id": {"type": "integer", "readOnly": True}, "name": {"type": "string"}},
        },
        "Choice": {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {"id": {"type": "integer", "readOnly": True}, "a": {"type": "string"}},
                    "required": ["a"],
                },
                {
                    "type": "object",
                    "properties": {"id": {"type": "integer", "readOnly": True}, "b": {"type": "string"}},
                    "required": ["b"],
                },
            ]
        },
    }
}


# A server may ignore a read-only property instead of rejecting it, so that alone is not a failure.
@pytest.mark.parametrize(
    ("ref", "body", "reported"),
    [
        ("Item", {"name": "", "id": {}}, False),
        ("Widget", {"name": "", "id": {}}, False),
        ("Item", {"name": 1, "id": {}}, True),
        ("Item", {"id": {}}, True),
        ("Items", [{"name": "", "id": {}}], False),
        ("Items", [{"name": 1, "id": {}}], True),
        ("Choice", {"a": "x", "id": 1}, False),
        ("Choice", {"a": 1, "id": 1}, True),
        ("Legacy", {"name": "x", "legacy": 1}, False),
        ("Nullable", {"name": "", "id": {}}, False),
        ("Nullable", {"name": 1, "id": {}}, True),
        ("Item", {"name": "x"}, True),
        ("Unreadable", {"id": 1}, True),
    ],
    ids=[
        "flat",
        "allOf",
        "other-violation",
        "missing-required",
        "array",
        "array-other-violation",
        "one-of",
        "one-of-other-violation",
        "forbidden-without-read-only",
        "nullable",
        "nullable-other-violation",
        "body-without-read-only-property",
        "schema-the-validator-rejects",
    ],
)
def test_negative_data_rejection_read_only_property(ctx, response_factory, ref, body, reported):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body({"$ref": f"#/components/schemas/{ref}"}),
            "responses": {"201": {"description": "Created"}, "400": {"description": "Bad Request"}},
        },
        components=_READ_ONLY_COMPONENTS,
    )
    case = operation.Case(
        body=body,
        media_type="application/json",
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
    )
    response = response_factory.requests(status_code=201)
    _assert_rejection(case, response, reported=reported)


# Only the alternative matching the case media type decides; an undeclared one leaves the failure standing.
@pytest.mark.parametrize(
    ("declared", "media_type", "reported"),
    [
        ("application/xml", "application/xml", False),
        ("application/xml; charset=utf-8", "application/xml", False),
        ("application/xml", "application/yaml", True),
    ],
    ids=["declared-media-type", "declared-with-parameters", "undeclared-media-type"],
)
def test_negative_data_rejection_read_only_property_media_types(ctx, response_factory, declared, media_type, reported):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": {"type": "object", "properties": {"name": {"type": "string"}}}},
                    declared: {"schema": {"$ref": "#/components/schemas/Item"}},
                },
            },
            "responses": {"201": {"description": "Created"}, "400": {"description": "Bad Request"}},
        },
        components=_READ_ONLY_COMPONENTS,
    )
    case = operation.Case(
        body={"name": "", "id": {}},
        media_type=media_type,
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
    )
    response = response_factory.requests(status_code=201)
    _assert_rejection(case, response, reported=reported)


def test_negative_data_rejection_reports_invalid_query_beside_valid_body(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "PUT /endpoint",
        {
            "parameters": [ctx.openapi.parameter("query", "key", {"type": "integer"}, required=None)],
            "requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/plain"),
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"key": "bad"},
        body="valid",
        media_type="text/plain",
    )
    _assert_rejection(case, response_factory.requests(), reported=True)


# A non-string body sent as text becomes a valid string on the wire.
@pytest.mark.parametrize(
    ("media_type", "reported"),
    [
        ("text/plain", False),
        ("text/csv", False),
        ("application/jwt", False),
        ("text/json", True),
    ],
)
def test_negative_data_rejection_string_body_sent_as_text(ctx, response_factory, media_type, reported):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body({"type": "string"}, media_type=media_type),
        },
    )
    case = operation.Case(
        body=118,
        media_type=media_type,
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


@pytest.mark.parametrize(
    ("declared", "schema", "body", "reported"),
    [
        ("text/plain", {"type": "string", "maxLength": 3}, "abcdef", True),
        ("text/plain", {"type": "string", "maxLength": 3}, 118, False),
        ("text/plain", {"type": "string", "maxLength": 2}, 118, True),
        ("text/plain", {"type": "integer", "maximum": 10}, "118", True),
        ("text/plain", {"type": "integer"}, "118", False),
        ("text/plain", {"type": "object", "required": ["id"]}, {}, False),
        ("text/plain", {"type": "string", "enum": [b"\x00"]}, "abcdef", False),
        ("application/json", {"type": "string", "maxLength": 3}, "abcdef", False),
        ("application/octet-stream", {"type": "string", "maxLength": 3}, "abcdef", False),
        (
            "text/plain",
            {"$ref": "#/components/schemas/Short", "anyOf": [{"type": "string"}, {"type": "null"}]},
            "abcdef",
            True,
        ),
    ],
    ids=[
        "too-long",
        "number-fits",
        "number-too-long",
        "integer-too-large",
        "integer-text",
        "object",
        "yaml-binary-schema",
        "undeclared-media-type",
        "octet-stream",
        "types-next-to-reference",
    ],
)
def test_negative_data_rejection_validates_body_sent_as_text(ctx, response_factory, declared, schema, body, reported):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {"requestBody": ctx.openapi.request_body(schema, media_type=declared)},
        version="3.1.0" if "$ref" in schema else "3.0.2",
        # A target with references inside stays behind its own reference.
        components={
            "schemas": {
                "Short": {"maxLength": 3, "not": {"$ref": "#/components/schemas/Empty"}},
                "Empty": {"maxLength": 0},
            }
        },
    )
    case = operation.Case(
        body=body,
        media_type="application/octet-stream" if declared == "application/octet-stream" else "text/plain",
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
    )
    _assert_rejection(case, response_factory.requests(), reported=reported)


def test_negative_data_rejection_reports_invalid_header_beside_values_valid_as_sent(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "PUT /endpoint",
        {
            "parameters": [
                ctx.openapi.parameter("query", "flag", {"type": "boolean"}, required=None),
                ctx.openapi.parameter("header", "X-Mode", {"type": "string", "maxLength": 2}, required=None),
            ],
            "requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/plain"),
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            body=GenerationMode.NEGATIVE,
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query={"flag": "true"},
        headers={"X-Mode": "bad"},
        body=5,
        media_type="text/plain",
    )
    _assert_rejection(case, response_factory.requests(), reported=True)


MULTIPART = "multipart/form-data"
URLENCODED = "application/x-www-form-urlencoded"
BOOLEANS = {"type": "array", "items": {"type": "boolean"}}
OPTIONAL_BOOLEANS = {"anyOf": [BOOLEANS, {"type": "null"}]}


def _load_form_operation(
    ctx,
    media_type,
    properties=None,
    encoding=None,
    version="3.0.2",
    components=None,
    schema=None,
    required=("reason",),
):
    definition = {
        "schema": schema
        or {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "enum": ["dmca", "mature", "other"]},
                "description": {"type": "string", "nullable": True},
                **(properties or {}),
            },
            "required": list(required),
        }
    }
    if encoding is not None:
        definition["encoding"] = encoding
    app = ctx.openapi.make_flask_app(
        {
            "/post": {
                "post": {
                    "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None)],
                    "requestBody": {"required": True, "content": {media_type: definition}},
                    "responses": {"201": {"description": "Created"}},
                }
            }
        },
        version=version,
        **({"components": components} if components else {}),
    )

    @app.route("/post", methods=["POST"])
    def post():
        return jsonify({}), 201

    return ctx.openapi.load_app_schema(app)["/post"]["POST"]


@pytest.mark.parametrize(
    ("media_type", "properties", "value", "wire"),
    [
        (MULTIPART, None, True, b'name="description"\r\n\r\ntrue\r\n'),
        (URLENCODED, None, True, "description=true"),
        (MULTIPART, {"count": {"type": "string", "pattern": "^[0-9]+$"}}, 42, b'name="count"\r\n\r\n42\r\n'),
        (MULTIPART, None, 1.5, b'name="description"\r\n\r\n1.5\r\n'),
        (URLENCODED, None, 1.5, "description=1.5"),
        (MULTIPART, None, [True, 1], b'name="description"\r\n\r\n1\r\n'),
        (MULTIPART, None, ["x", {"b": None}], b'name="description"\r\n\r\n{"b": null}\r\n'),
        (MULTIPART, {"count": {"type": "integer", "maximum": 10}}, 5, b'name="count"\r\n\r\n5\r\n'),
        (URLENCODED, None, {"x": 1}, "description=x"),
        (MULTIPART, {"file": {"type": "string", "format": "binary"}}, True, b"octet-stream\r\n\r\ntrue\r\n"),
        (
            MULTIPART,
            {"files": {"type": "array", "items": {"type": "string", "format": "binary"}}},
            [None, None],
            b"octet-stream\r\n\r\nnull\r\n",
        ),
        (MULTIPART, {"tags": {"type": "array", "items": {"type": "string"}}}, [1, 2], b'name="tags"\r\n\r\n2\r\n'),
        (MULTIPART, {"ids": {"type": "array", "items": {"type": "integer"}}}, ["1", "2"], b'name="ids"\r\n\r\n2\r\n'),
        (URLENCODED, {"tags": {"type": "array", "items": {"type": "string"}}}, [1, 2], "tags=1&tags=2"),
        (URLENCODED, {"ids": {"type": "array", "items": {"type": "integer"}}}, ["1", "2"], "ids=1&ids=2"),
        (
            MULTIPART,
            {
                "files": {
                    "anyOf": [{"type": "array", "items": {"type": "string", "format": "binary"}}, {"type": "null"}]
                }
            },
            [True, 1],
            b"octet-stream\r\n\r\ntrue\r\n",
        ),
        (MULTIPART, {"files": {"$ref": "#/components/schemas/Files"}}, [True, 1], b"octet-stream\r\n\r\ntrue\r\n"),
        (MULTIPART, {"draft": {"type": "boolean"}}, "0", b'name="draft"\r\n\r\n0\r\n'),
        (MULTIPART, {"drafts": BOOLEANS}, ["yes", "0"], b'name="drafts"\r\n\r\nyes\r\n'),
        (MULTIPART, {"drafts": OPTIONAL_BOOLEANS}, ["yes", "0"], b'name="drafts"\r\n\r\nyes\r\n'),
        (URLENCODED, {"drafts": OPTIONAL_BOOLEANS}, ["yes", "0"], "drafts=yes&drafts=0"),
        (URLENCODED, {"drafts": OPTIONAL_BOOLEANS}, ["yes"], "drafts=yes"),
        (MULTIPART, {"count": {"type": "integer", "maximum": 10}}, "05", b'name="count"\r\n\r\n05\r\n'),
        (MULTIPART, {"count": {"type": "integer"}}, " 5", b'name="count"\r\n\r\n 5\r\n'),
        (MULTIPART, {"count": {"type": "integer"}}, "1" + "0" * 400, b'name="count"\r\n\r\n1000'),
        (MULTIPART, {"rate": {"type": "number"}}, ".5", b'name="rate"\r\n\r\n.5\r\n'),
        (MULTIPART, {"rate": {"type": "number"}}, "1e400", b'name="rate"\r\n\r\n1e400\r\n'),
    ],
    ids=[
        "multipart-boolean",
        "urlencoded-boolean",
        "multipart-integer",
        "multipart-float",
        "urlencoded-float",
        "repeated-values",
        "repeated-values-with-object",
        "integer-read-from-text",
        "object-sent-as-its-keys",
        "file-part",
        "file-parts-of-array",
        "parts-of-string-array",
        "parts-of-integer-array",
        "urlencoded-string-array",
        "urlencoded-integer-array",
        "file-parts-of-optional-array",
        "file-parts-of-referenced-array",
        "multipart-boolean-text",
        "parts-of-boolean-array",
        "parts-of-optional-boolean-array",
        "urlencoded-optional-boolean-array",
        "urlencoded-optional-boolean-array-of-one",
        "integer-with-leading-zero",
        "integer-after-space",
        "integer-too-large-for-float",
        "number-without-integer-part",
        "number-too-large-for-float",
    ],
)
def test_negative_data_rejection_accepts_form_fields_valid_as_sent(ctx, media_type, properties, value, wire):
    components = {"schemas": {"Files": {"type": "array", "items": {"type": "string", "format": "binary"}}}}
    operation = _load_form_operation(ctx, media_type, properties, components=components)
    name = next(iter(properties)) if properties else "description"
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"reason": "dmca", name: value},
        media_type=media_type,
    )
    response = case.call()
    assert wire in response.request.body
    assert negative_data_rejection(check_context(), response, case) is None


def test_negative_data_rejection_accepts_form_scalars_declared_with_media_type_parameters(ctx):
    # Generated cases have the media type without the declared `; charset=utf-8`.
    operation = _load_form_operation(ctx, f"{URLENCODED}; charset=utf-8")
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"reason": "dmca", "description": True},
        media_type=URLENCODED,
    )
    response = case.call()
    assert "description=true" in response.request.body
    assert negative_data_rejection(check_context(), response, case) is None


@pytest.mark.parametrize(
    ("media_type", "value"),
    [(MULTIPART, []), (URLENCODED, []), (URLENCODED, {})],
    ids=["multipart-empty-list", "urlencoded-empty-list", "urlencoded-empty-object"],
)
def test_negative_data_rejection_accepts_optional_form_fields_not_sent(ctx, media_type, value):
    operation = _load_form_operation(ctx, media_type)
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"reason": "dmca", "description": value},
        media_type=media_type,
    )
    response = case.call()
    assert "description" not in (
        response.request.body.decode() if isinstance(response.request.body, bytes) else response.request.body
    )
    assert negative_data_rejection(check_context(), response, case) is None


PROFILE = {"type": "object", "properties": {"name": {"type": "string"}, "extension": {"type": "string"}}}


@pytest.mark.parametrize(
    ("schema", "declared", "media_type", "body", "reported"),
    [
        (PROFILE, MULTIPART, MULTIPART, [], False),
        (PROFILE, MULTIPART, MULTIPART, False, False),
        (PROFILE, MULTIPART, MULTIPART, None, False),
        (PROFILE, MULTIPART, MULTIPART, 5138, False),
        ({**PROFILE, "required": ["name"]}, MULTIPART, MULTIPART, [], True),
        (PROFILE, "application/json", "application/json", [], True),
        (PROFILE, "application/json", MULTIPART, [], True),
        ({"type": "object", "properties": {"name": {"enum": [b"\x00"]}}}, MULTIPART, MULTIPART, [], True),
        (PROFILE, URLENCODED, URLENCODED, [("", "arbitrary-value")], False),
        (PROFILE, URLENCODED, URLENCODED, 5138, False),
        ({**PROFILE, "required": ["name"]}, URLENCODED, URLENCODED, [("", "arbitrary-value")], True),
        ({**PROFILE, "additionalProperties": False}, URLENCODED, URLENCODED, [("", "arbitrary-value")], True),
        (PROFILE, URLENCODED, URLENCODED, "", False),
        (PROFILE, URLENCODED, URLENCODED, "K", False),
        ({**PROFILE, "required": ["name"]}, URLENCODED, URLENCODED, "K", True),
        ({"type": "string", "minLength": 3}, URLENCODED, URLENCODED, "ab", True),
    ],
    ids=[
        "array",
        "boolean",
        "null",
        "integer",
        "required-field",
        "json",
        "undeclared-media-type",
        "yaml-binary-schema",
        "urlencoded-array",
        "urlencoded-integer",
        "urlencoded-required-field",
        "urlencoded-closed-object",
        "urlencoded-empty-text",
        "urlencoded-text",
        "urlencoded-text-required-field",
        "urlencoded-short-text",
    ],
)
def test_negative_data_rejection_reads_non_object_form_body_as_sent(
    ctx, app_runner, schema, declared, media_type, body, reported
):
    app = Flask(__name__)
    app.add_url_rule("/profile", "profile", lambda: ("", 200), methods=["PATCH"])
    operation = ctx.openapi.load_operation(
        "PATCH /profile",
        {
            "requestBody": ctx.openapi.request_body(schema, media_type=declared),
            "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
        },
        version="3.0.3",
    )
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body=body,
        media_type=media_type,
    )
    _assert_rejection(case, case.call(base_url=app_runner.openapi_url(app, path="")), reported=reported)


ID_ITEMS = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}}}}


@pytest.mark.parametrize(
    ("declared", "schema", "version", "media_type", "body", "reported"),
    [
        ("multipart/mixed", ID_ITEMS, "3.0.2", "multipart/mixed", {}, False),
        ("multipart/related", ID_ITEMS, "3.1.0", "multipart/related", {"ids": []}, False),
        ("multipart/mixed", {**ID_ITEMS, "minItems": 1}, "3.0.2", "multipart/mixed", {}, True),
        ("multipart/mixed", ID_ITEMS, "3.0.2", "multipart/mixed", {"id": 1}, True),
        ("multipart/form-data", ID_ITEMS, "3.0.2", "multipart/form-data", {}, True),
        ("application/json", ID_ITEMS, "3.0.2", "multipart/mixed", {}, True),
        ("multipart/mixed", {"type": "array", "items": {"enum": [b"\x00", 1]}}, "3.0.2", "multipart/mixed", {}, True),
    ],
    ids=[
        "empty-object",
        "only-empty-fields",
        "min-items",
        "one-part",
        "named-parts",
        "undeclared-media-type",
        "yaml-binary-schema",
    ],
)
def test_negative_data_rejection_reads_multipart_without_parts_as_empty_array(
    ctx, app_runner, declared, schema, version, media_type, body, reported
):
    # Parts of multipart types other than forms are array items, so a document with no parts is the empty array.
    app = Flask(__name__)
    app.add_url_rule("/items", "items", lambda: ("", 200), methods=["POST"])
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(schema, media_type=declared),
        },
        version=version,
    )
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body=body,
        media_type=media_type,
    )
    _assert_rejection(case, case.call(base_url=app_runner.openapi_url(app, path="")), reported=reported)


@pytest.mark.parametrize(
    ("media_type", "properties", "encoding", "version", "body", "query"),
    [
        (MULTIPART, {"description": {"type": "string", "maxLength": 3}}, None, "3.0.2", {"description": True}, None),
        (MULTIPART, None, None, "3.0.2", {"reason": True}, None),
        (URLENCODED, None, None, "3.0.2", {"reason": True}, None),
        (MULTIPART, None, None, "3.0.2", {"reason": True, "description": True}, None),
        (MULTIPART, None, None, "3.0.2", {"description": True}, {"limit": "bad"}),
        ("application/json", None, None, "3.0.2", {"description": True}, None),
        (MULTIPART, None, {"description": {"contentType": "application/json"}}, "3.0.2", {"description": True}, None),
        (MULTIPART, {"meta": {"type": ["object", "string"]}}, None, "3.1.0", {"meta": True}, None),
        (
            MULTIPART,
            {"tags": {"type": ["array", "string"], "items": {"type": "object"}}},
            None,
            "3.1.0",
            {"tags": True},
            None,
        ),
        (
            MULTIPART,
            {"files": {"type": "array", "items": {"type": "string", "format": "binary"}, "maxItems": 1}},
            None,
            "3.0.2",
            {"files": [b"a", b"b"]},
            None,
        ),
        (MULTIPART, {"ids": {"type": "array", "items": {"type": "integer"}}}, None, "3.0.2", {"ids": ["a"]}, None),
        (
            URLENCODED,
            {"tags": {"type": "array", "items": {"type": "string"}, "maxItems": 1}},
            {"tags": {"explode": False}},
            "3.0.2",
            {"tags": ["a", "b"]},
            None,
        ),
        (MULTIPART, None, None, "3.0.2", {"reason": ["bad", "worse"]}, None),
        (MULTIPART, None, None, "3.0.2", {"reason": []}, None),
        (URLENCODED, None, None, "3.0.2", {"reason": {}}, None),
        (
            MULTIPART,
            {'fi"le': {"type": "string", "format": "binary"}},
            None,
            "3.0.2",
            {'fi"le': b"\x00", "description": True},
            None,
        ),
        (
            MULTIPART,
            {'na"me': {"type": "string"}},
            {'na"me': {"contentType": "application/json"}},
            "3.0.2",
            {'na"me': True},
            None,
        ),
        (URLENCODED, {"count": {"type": "string", "minLength": 1}}, None, "3.0.2", {"count": ""}, None),
        (
            MULTIPART,
            {"description": {"type": "string", "maxLength": 3, "nullable": True}},
            None,
            "3.0.2",
            {"description": True},
            None,
        ),
        (MULTIPART, {"draft": {"type": "boolean"}}, None, "3.0.2", {"draft": "abc"}, None),
        (MULTIPART, {"drafts": OPTIONAL_BOOLEANS}, None, "3.1.0", {"drafts": ["yes", "abc"]}, None),
        (URLENCODED, {"drafts": OPTIONAL_BOOLEANS}, None, "3.1.0", {"drafts": ["yes", "abc"]}, None),
        (MULTIPART, {"count": {"type": "integer"}}, None, "3.0.2", {"count": "nan"}, None),
        (MULTIPART, {"rate": {"type": "number", "maximum": 10}}, None, "3.0.2", {"rate": "1e400"}, None),
    ],
    ids=[
        "max-length",
        "enum",
        "urlencoded-enum",
        "one-of-two-fields-still-invalid",
        "invalid-query",
        "json",
        "json-encoded-part",
        "object-field",
        "array-field",
        "too-many-file-parts",
        "array-item-text",
        "urlencoded-joined-array-items",
        "repeated-field-all-invalid",
        "required-field-omitted",
        "urlencoded-required-field-omitted",
        "binary-content-cannot-be-validated",
        "escaped-name-typed-part",
        "urlencoded-blank-field",
        "nullable-max-length",
        "boolean-text",
        "optional-boolean-array-item",
        "urlencoded-optional-boolean-array-item",
        "integer-not-a-number",
        "number-above-maximum",
    ],
)
def test_negative_data_rejection_reports_form_fields_invalid_as_sent(
    ctx, media_type, properties, encoding, version, body, query
):
    operation = _load_form_operation(ctx, media_type, properties, encoding, version)
    case = operation.Case(
        _meta=build_metadata(
            body=GenerationMode.NEGATIVE,
            query=GenerationMode.NEGATIVE if query else None,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query=query or {},
        body={"reason": "dmca", **body},
        media_type=media_type,
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), case.call(), case)


@pytest.mark.parametrize("media_type", [MULTIPART, URLENCODED])
def test_negative_data_rejection_reads_forms_with_shared_branches(ctx, media_type):
    counted = {"properties": {"count": {"type": "integer"}}, "required": ["count"]}
    schema = {"allOf": [{"$ref": "#/components/schemas/Left0"}]}
    operation = _load_form_operation(
        ctx, media_type, schema=schema, components={"schemas": shared_branches("allOf", counted)}
    )
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"count": "5"},
        media_type=media_type,
    )
    _assert_rejection(case, case.call(), reported=False)


@pytest.mark.parametrize(("count", "reported"), [("5", False), ("x", True)], ids=["valid", "invalid"])
@pytest.mark.parametrize(
    "schema",
    [COUNTED_NAME, {"allOf": [COUNTED_NAME]}, {"$ref": "#/components/schemas/CountedName"}],
    ids=["root", "all-of", "behind-reference"],
)
@pytest.mark.parametrize("media_type", [MULTIPART, URLENCODED])
def test_negative_data_rejection_reads_form_fields_next_to_references(ctx, media_type, schema, count, reported):
    components = {"schemas": {"Name": NAME, "CountedName": COUNTED_NAME}}
    operation = _load_form_operation(ctx, media_type, schema=schema, components=components, version="3.1.0")
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"name": "a", "count": count},
        media_type=media_type,
    )
    _assert_rejection(case, case.call(), reported=reported)


@pytest.mark.parametrize("media_type", [MULTIPART, URLENCODED])
def test_negative_data_rejection_reads_forms_with_fields_next_to_shared_references(ctx, media_type):
    size = {"properties": {"size": {"type": "integer"}}}
    schemas = {
        name: {"allOf": [{**branch, **size} for branch in schema["allOf"]]} if "allOf" in schema else schema
        for name, schema in shared_branches("allOf", {"properties": {"count": {"type": "integer"}}}).items()
    }
    schema = {"allOf": [{"$ref": "#/components/schemas/Left0"}]}
    operation = _load_form_operation(ctx, media_type, schema=schema, components={"schemas": schemas}, version="3.1.0")
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"count": "5", "size": "5"},
        media_type=media_type,
    )
    _assert_rejection(case, case.call(), reported=False)


ADDRESS = {
    "type": "object",
    "properties": {
        "zip": {"type": "integer"},
        "city": {"type": "string"},
        "geo": {"type": "object", "properties": {"lat": {"type": "integer"}}},
    },
    "required": ["zip"],
}


@pytest.mark.parametrize("required", [("reason",), ("reason", "address")], ids=["optional", "required"])
@pytest.mark.parametrize(
    ("schema", "encoding", "address", "reported"),
    [
        (ADDRESS, None, {"zip": 5, "city": 7}, False),
        (ADDRESS, DEEP_OBJECT, {"zip": 5, "city": 7}, False),
        (ADDRESS, JOINED, {"zip": 5, "city": 7}, False),
        (ADDRESS, None, {"zip": "x"}, True),
        (ADDRESS, DEEP_OBJECT, {"zip": "x"}, True),
        (ADDRESS, JOINED, {"zip": "x"}, True),
        (ADDRESS, None, {"city": "Prague"}, True),
        (ADDRESS, DEEP_OBJECT, {"zip": 5, "geo": {"lat": 50}}, False),
        (ADDRESS, None, {"zip": 5, "geo": {"lat": "x"}}, True),
        (ADDRESS, DEEP_OBJECT, {"zip": 5, "geo": {"lat": "x"}}, True),
        ({"type": "object", "additionalProperties": {"type": "string"}}, None, {"city": 7}, False),
        ({"allOf": [ADDRESS]}, None, {"zip": 5, "city": 7}, False),
        ({"allOf": [ADDRESS]}, None, {"zip": "x"}, True),
    ],
    ids=[
        "members-apart",
        "deep-object",
        "joined",
        "members-apart-wrong-member",
        "deep-object-wrong-member",
        "joined-wrong-member",
        "missing-member",
        "deep-object-nested",
        "members-apart-wrong-nested-member",
        "deep-object-wrong-nested-member",
        "any-members",
        "all-of",
        "all-of-wrong-member",
    ],
)
def test_negative_data_rejection_reads_form_objects_as_sent(ctx, required, schema, encoding, address, reported):
    operation = _load_form_operation(
        ctx, URLENCODED, {"address": schema}, encoding and {"address": encoding}, required=required
    )
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"reason": "dmca", "address": address},
        media_type=URLENCODED,
    )
    _assert_rejection(case, case.call(), reported=reported)


@pytest.mark.parametrize(
    ("schema", "reported"),
    [
        ({"allOf": [{"$ref": "#/components/schemas/Contact"}], "unevaluatedProperties": False}, False),
        ({"$ref": "#/components/schemas/Contact", "required": ["name"]}, True),
        ({"$ref": "#/components/schemas/Contact", "properties": {"address": ADDRESS}}, False),
        ({"allOf": [{"$ref": "#/components/schemas/Contact", "properties": {"address": ADDRESS}}]}, False),
        ({"$ref": "#/components/schemas/Name", "properties": {"address": ADDRESS}}, False),
    ],
    ids=["closed", "missing-required", "next-to-reference", "next-to-reference-in-branch", "only-next-to-reference"],
)
def test_negative_data_rejection_reads_objects_of_extended_forms(ctx, schema, reported):
    contact = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "address": ADDRESS},
        "required": ["address"],
    }
    operation = _load_form_operation(
        ctx,
        URLENCODED,
        schema=schema,
        encoding={"address": JOINED},
        version="3.1.0",
        components={"schemas": {"Contact": contact, "Name": {"properties": {"name": {"type": "string"}}}}},
    )
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"address": {"zip": 5, "city": 7}},
        media_type=URLENCODED,
    )
    _assert_rejection(case, case.call(), reported=reported)


@pytest.mark.parametrize(
    ("schema", "key"),
    [
        (DEEP_OBJECT_FORM, "V"),
        (DEEP_OBJECT_FORM, ""),
        (DEEP_OBJECT_FORM, "0"),
        ({"$ref": "#/components/schemas/Form"}, "V"),
        ({**DEEP_OBJECT_FORM, "additionalProperties": {"type": "array"}}, "V"),
        ({**DEEP_OBJECT_FORM, "properties": {"fields": {"anyOf": [DEEP_OBJECT_FIELDS, {"type": "string"}]}}}, "V"),
        ({**DEEP_OBJECT_FORM, "properties": {"fields": {**DEEP_OBJECT_FIELDS, "required": ["W"]}}}, "V"),
    ],
    ids=[
        "inline",
        "inline-empty-key",
        "inline-digit-key",
        "nested-ref",
        "other-fields-are-arrays",
        "object-or-string",
        "required-member",
    ],
)
@DEEP_OBJECT_MEMBERS
def test_negative_data_rejection_reads_deep_object_form_members_as_sent(ctx, schema, key, member, reported):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            URLENCODED: {
                                "schema": schema,
                                "encoding": {"fields": {"style": "deepObject", "explode": True}},
                            }
                        },
                    },
                }
            }
        },
        version="3.1.0",
        components=DEEP_OBJECT_COMPONENTS,
    )

    @app.route("/items", methods=["POST"])
    def items():
        return jsonify({})

    operation = ctx.openapi.load_app_schema(app)["/items"]["POST"]
    case = operation.Case(
        _meta=build_metadata(
            body=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=(_additional_properties_mutation(ParameterLocation.BODY, (), ""),),
        ),
        body={"fields": {key: member, "W": "ok"}},
        media_type=URLENCODED,
    )

    _assert_rejection(case, case.call(), reported=reported)


def test_negative_data_rejection_reports_form_body_with_undeclared_media_type(ctx):
    operation = _load_form_operation(ctx, URLENCODED)
    case = operation.Case(
        _meta=build_metadata(body=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        body={"reason": "dmca", "description": True},
        media_type=MULTIPART,
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), case.call(), case)


def test_response_schema_conformance_with_unspecified_method(ctx, response_factory, sample_raw_schema):
    response = response_factory.requests()
    response = Response.from_requests(response, True)
    sample_raw_schema["paths"]["/test"]["post"]["responses"] = {
        "200": ctx.openapi.response(
            {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                "required": ["id", "name"],
            },
            description="Successful response",
        )
    }
    schema = schemathesis.openapi.from_dict(sample_raw_schema)
    operation = schema["/test"]["POST"]
    case = operation.Case(
        _meta=CaseMetadata(
            generation=GenerationInfo(
                time=0.1,
                mode=GenerationMode.NEGATIVE,
            ),
            components={
                ParameterLocation.QUERY: ComponentInfo(mode=GenerationMode.NEGATIVE),
            },
            phase=PhaseInfo.coverage(
                CoverageScenario.UNSPECIFIED_HTTP_METHOD,
                description="Unspecified HTTP method: PUT",
            ),
        ),
        query={"key": 5, "unknown": 3},
    )

    result = response_schema_conformance(
        check_context(),
        response,
        case,
    )
    assert result is True


@pytest.mark.parametrize(
    ("status_code", "expected_statuses", "is_positive", "should_raise"),
    [
        (200, ["200", "400"], True, False),
        (400, ["200", "400"], True, False),
        (300, ["200", "400"], True, True),
        (200, ["2XX", "4XX"], True, False),
        (299, ["2XX", "4XX"], True, False),
        (400, ["2XX", "4XX"], True, False),
        (500, ["2XX", "4XX"], True, True),
        (200, ["200", "201", "400", "401"], True, False),
        (201, ["200", "201", "400", "401"], True, False),
        (400, ["200", "201", "400", "401"], True, False),
        (402, ["200", "201", "400", "401"], True, True),
        (200, ["2XX", "3XX", "4XX"], True, False),
        (300, ["2XX", "3XX", "4XX"], True, False),
        (400, ["2XX", "3XX", "4XX"], True, False),
        (500, ["2XX", "3XX", "4XX"], True, True),
        # Configured statuses replace the default ones, which include 410
        (410, ["2XX", "404"], True, True),
        # Negative data
        (200, ["200", "400"], False, False),
        (400, ["200", "400"], False, False),
    ],
)
def test_positive_data_acceptance(
    response_factory,
    sample_schema,
    status_code,
    expected_statuses,
    is_positive,
    should_raise,
):
    operation = sample_schema["/test"]["POST"]
    response = response_factory.requests(status_code=status_code)
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.POSITIVE if is_positive else GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.POSITIVE if is_positive else GenerationMode.NEGATIVE],
        ),
    )
    ctx = check_context(ChecksConfig.from_dict({"positive_data_acceptance": {"expected-statuses": expected_statuses}}))

    if should_raise:
        with pytest.raises(Failure) as exc_info:
            positive_data_acceptance(ctx, response, case)
        assert "Schema-valid request rejected" in exc_info.value.title
    else:
        assert positive_data_acceptance(ctx, response, case) is None


def test_positive_data_acceptance_passes_for_rate_limiting(response_factory, sample_schema):
    # A throttle refuses the request without checking its data.
    case = sample_schema["/test"]["POST"].Case(_meta=build_metadata())
    assert positive_data_acceptance(check_context(), response_factory.requests(status_code=429), case) is None


def test_grpc_status_name_is_invalid_for_openapi(ctx):
    api = ctx.openapi.apps.failure()
    operation = schemathesis.openapi.from_url(api.schema_url)["/api/failure"]["GET"]
    case = operation.Case()
    response = case.call()
    with pytest.raises(ConfigError, match="Invalid status value `UNAVAILABLE` for Open API"):
        config = ChecksConfig.from_dict({"not_a_server_error": {"expected-statuses": ["UNAVAILABLE"]}})
        not_a_server_error(check_context(config), response, case)


@pytest.mark.parametrize(
    ["path", "header_name", "expected_status"],
    [
        ("/success", "X-API-Key-1", "200"),  # Passes
        ("/success", "X-API-Key-1", "406"),  # Fails: the response is 200
        ("/basic", "Authorization", "406"),  # Passes: `Authorization` has its own check
        ("/success", "Authorization", "200"),  # Fails: the response is not 401
    ],
)
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_missing_required_header(ctx, cli, snapshot_cli, path, header_name, expected_status):
    api = ctx.openapi.apps.success_and_basic()
    schema_path = ctx.openapi.write_schema(
        {
            path: {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("header", header_name, {"type": "string"}),
                        ctx.openapi.parameter("header", "X-API-Key-2", {"type": "string"}, required=None),
                    ],
                }
            }
        }
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--phases=coverage",
            "--mode=negative",
            "--checks=missing_required_header",
            config={"checks": {"missing_required_header": {"expected-statuses": [expected_status]}}},
        )
        == snapshot_cli
    )


def verify_missing_required_header(cassette_path, header, expected_status):
    with cassette_path.open(encoding="utf-8") as fd:
        cassette = yaml.safe_load(fd)
    interactions = cassette["http_interactions"]

    missing_header_interaction = next(
        (
            interaction
            for interaction in interactions
            if (
                interaction["phase"]["name"] == "coverage"
                and interaction["generation"]["mode"] == "negative"
                and interaction["phase"]["data"]["description"] == f"Missing `{header}` at header"
            )
        ),
        None,
    )

    assert missing_header_interaction is not None, f"Should find missing required header: {header}"
    phase_data = missing_header_interaction["phase"]["data"]
    assert phase_data["parameter"] == header
    assert phase_data["parameter_location"] == "header"

    request_headers = missing_header_interaction["request"]["headers"]
    assert header not in request_headers, f"{header} header should be missing, but found: {request_headers}"

    checks = missing_header_interaction["checks"]
    missing_header_check = next((c for c in checks if c["name"] == "missing_required_header"), None)
    assert missing_header_check is not None
    assert missing_header_check["status"] == expected_status


def test_missing_required_header_default_accepts_401(ctx, cli, tmp_path):
    # Non-Authorization required headers may be rejected with 401 by auth-first middleware.
    api = ctx.openapi.apps.basic()
    cassette_path = tmp_path / "missing_token_header.yaml"

    schema_path = ctx.openapi.write_schema(
        {
            "/basic": {
                "get": {
                    "parameters": [ctx.openapi.parameter("header", "X-API-Token", {"type": "string"})],
                }
            }
        }
    )

    cli.run(
        str(schema_path),
        f"--url={api.base_url}/api",
        f"--report-vcr-path={cassette_path}",
        "--phases=coverage",
        "--mode=negative",
        "--checks=missing_required_header",
        "--max-examples=1",
    )

    verify_missing_required_header(cassette_path, "X-API-Token", "SUCCESS")


@pytest.mark.parametrize("name", ["X-Token", "Authorization"])
def test_missing_required_header_restored_by_hook(ctx, cli, name):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {"/success": {"get": {"parameters": [ctx.openapi.parameter("header", name, {"type": "string"})]}}}
    )
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def before_call(context, case, kwargs):
    case.headers[{name!r}] = "secret"
"""
    )

    result = cli.run(
        str(schema_path),
        f"--url={api.base_url}/api",
        "--phases=coverage",
        "--mode=negative",
        "--checks=missing_required_header",
        hooks=module,
    )

    sent = [request.headers.get(name) for request in api.requests if request.path == "/api/success"]
    assert "secret" in sent
    assert result.exit_code == 0, result.stdout


@pytest.mark.parametrize("name", ["User-Agent", "Accept-Encoding"])
def test_missing_required_header_that_clients_add(ctx, cli, name):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [ctx.openapi.parameter("header", name, {"type": "string"})]}}}
    )
    received = []

    @app.route("/items")
    def items():
        received.append(request.headers.get(name))
        return ("", 200) if name in request.headers else ("", 400)

    result = cli.run_openapi_app(
        app,
        "--phases=coverage",
        "--mode=negative",
        "--checks=missing_required_header",
    )

    assert None in received
    assert result.exit_code == 0, result.stdout


def test_missing_required_accept_header(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    cassette_path = tmp_path / "missing_accept_header.yaml"

    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("header", "Accept", {"type": "string", "enum": ["application/json"]}),
                    ],
                }
            }
        }
    )

    cli.run(
        str(schema_path),
        f"--url={api.base_url}",
        f"--report-vcr-path={cassette_path}",
        "--phases=coverage",
        "--mode=negative",
        "--checks=missing_required_header",
        "--max-examples=1",
    )

    verify_missing_required_header(cassette_path, "Accept", "SUCCESS")


_JSON_ONLY = {"type": "string", "enum": ["application/json"]}
_COUNT_HEADER = {"in": "header", "name": "X-Count", "schema": {"type": "integer"}}
_IDS_HEADER = {"in": "header", "name": "X-Ids", "schema": {"type": "array", "items": {"type": "integer"}}}
_KEY_HEADER = {"in": "header", "name": "X-Key", "required": True, "schema": {"type": "string", "enum": ["a"]}}


def _failed_checks(ctx, parameters, phase, version="3.0.2"):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"parameters": parameters}}}, version=version)

    @app.route("/items")
    @app.route("/api/items")
    def items():
        return jsonify({})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    schema.config.continue_on_failure = True
    stream = EventStream(
        schema,
        checks=[negative_data_rejection, missing_required_header],
        phases=[phase],
        modes=[GenerationMode.NEGATIVE],
        max_examples=30,
        seed=1,
    ).execute()
    recorders = [event.recorder for event in stream.find_all(events.ScenarioFinished)]
    assert any(recorder.cases for recorder in recorders)
    return {
        check.name
        for recorder in recorders
        for checks in recorder.checks.values()
        for check in checks
        if check.failure_info is not None
    }


@pytest.mark.parametrize("phase", [PhaseName.COVERAGE, PhaseName.FUZZING], ids=["coverage", "fuzzing"])
@pytest.mark.parametrize(
    ("name", "version"), [("Accept", "3.0.2"), ("content-type", "3.1.0"), ("Content-Type", "3.2.0")]
)
def test_ignored_header_definitions_are_not_enforced(ctx, name, version, phase):
    # Open API 3: definitions of `Accept` and `Content-Type` header parameters "SHALL be ignored"
    assert _failed_checks(ctx, [ctx.openapi.parameter("header", name, _JSON_ONLY)], phase, version) == set()


@pytest.mark.parametrize("beside", [_COUNT_HEADER, _IDS_HEADER], ids=["integer", "array"])
def test_ignored_header_definitions_beside_valid_headers(ctx, response_factory, beside):
    operation = ctx.openapi.load_operation(
        "GET /items", {"parameters": [ctx.openapi.parameter("header", "Accept", _JSON_ONLY), beside]}
    )

    def only_accept_is_invalid(case):
        mutations = case.meta.phase.data.mutations
        return bool(mutations) and all(mutation.parameter == "Accept" for mutation in mutations)

    @run_given(
        case=operation.as_strategy(generation_mode=GenerationMode.NEGATIVE).filter(only_accept_is_invalid),
        max_examples=30,
        derandomize=True,
    )
    def test(case):
        case.headers[beside["name"]] = "1"
        assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


@pytest.mark.parametrize("phase", [PhaseName.COVERAGE, PhaseName.FUZZING], ids=["coverage", "fuzzing"])
def test_other_violations_beside_ignored_header_definitions_are_reported(ctx, phase):
    failed = _failed_checks(ctx, [ctx.openapi.parameter("header", "Accept", _JSON_ONLY), _KEY_HEADER], phase)
    assert "negative_data_rejection" in failed


@pytest.mark.parametrize("name", ["Accept", "Content-Type"])
def test_swagger_2_enforces_header_definitions(ctx, name):
    parameter = {"in": "header", "name": name, "required": True, **_JSON_ONLY}
    assert _failed_checks(ctx, [parameter], PhaseName.COVERAGE, "2.0") == {
        "negative_data_rejection",
        "missing_required_header",
    }


@pytest.mark.parametrize(
    "arg",
    [
        "--header=Authorization: ABC",
        "--auth=test:test",
    ],
)
def test_missing_required_authorization_if_provided_explicitly(ctx, cli, tmp_path, arg):
    api = ctx.openapi.apps.basic()
    cassette_path = tmp_path / "missing_authorization_header.yaml"

    cli.run(
        api.schema_url,
        f"--report-vcr-path={cassette_path}",
        "--phases=coverage",
        "--mode=negative",
        "--checks=missing_required_header",
        "--max-examples=1",
        arg,
    )

    verify_missing_required_header(cassette_path, "Authorization", "SUCCESS")


@pytest.mark.parametrize(
    ("status_code", "should_raise"),
    [
        (400, False),
        (401, False),
        (403, False),
        (406, False),
        (415, False),
        (422, False),
        (200, True),
        (500, True),
    ],
)
def test_missing_required_header_default_statuses(ctx, response_factory, status_code, should_raise):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "parameters": [ctx.openapi.parameter("header", "X-API-Token", {"type": "string"})],
        },
    )
    response = response_factory.requests(status_code=status_code)
    case = operation.Case(
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.COVERAGE,
                data=CoveragePhaseData(
                    scenario=CoverageScenario.MISSING_PARAMETER,
                    description="Missing `X-API-Token` at header",
                    location="header",
                    parameter="X-API-Token",
                    parameter_location=ParameterLocation.HEADER,
                ),
            ),
        ),
    )
    context = check_context()
    if should_raise:
        with pytest.raises(Failure, match="header, expected 400, 401, 403, 406, 415, 422$"):
            missing_required_header(context, response, case)
    else:
        assert missing_required_header(context, response, case) is None


@pytest.mark.parametrize("path, method", [("/success", "get"), ("/basic", "post")])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_method_not_allowed(ctx, cli, snapshot_cli, path, method):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            path: {
                method: {
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}",
            "--phases=coverage",
            "--mode=negative",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("query", "mutated", "reported"),
    [
        ({"tag": ["a"], "page": ["2"]}, ("page",), False),
        ({"extra": "x", "page": ["2"]}, ("page",), False),
        ({"q": [], "page": ["2"]}, ("q", "page"), False),
        ({"page": ["5"]}, ("page",), True),
        ({"tag": [["a"]]}, ("tag",), False),
    ],
    ids=["after-array-parameter", "after-extra-key", "after-unsent-parameter", "invalid-element", "nested-array"],
)
def test_negative_data_rejection_single_element_array_beside_other_parameters(
    ctx, response_factory, query, mutated, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "tag", {"type": "array", "items": {"type": "string"}}, required=None),
                ctx.openapi.parameter("query", "page", {"type": "integer", "maximum": 3}, required=None),
                ctx.openapi.parameter("query", "q", {"type": "string"}, required=None),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            mutations=tuple(
                _mutation(OperatorKind.NEGATE_CONSTRAINTS, ("items",), name)
                if name == "tag"
                else _mutation(OperatorKind.CHANGE_TYPE, ("type",), name)
                for name in mutated
            ),
        ),
        query=query,
    )
    response = response_factory.requests()
    response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])

    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize("is_required", [True, False], ids=["required", "optional"])
def test_negative_data_rejection_reports_coverage_query_violation_beside_valid_parameter(
    ctx, response_factory, is_required
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "limit", {"type": "integer"}),
                ctx.openapi.parameter("query", "flag", {"type": "boolean"}, required=is_required),
            ],
        },
    )
    unreported = []
    for case in operation.schema.iter_coverage_cases(
        operation,
        generation_modes=[GenerationMode.NEGATIVE],
        generation_config=operation.schema.config.generation,
    ):
        if case.meta.phase.data.scenario in (CoverageScenario.INCORRECT_TYPE, CoverageScenario.MISSING_PARAMETER):
            response = response_factory.requests()
            response.request.prepare_url("http://127.0.0.1/items", case.as_transport_kwargs()["params"])
            try:
                negative_data_rejection(check_context(), response, case)
            except AcceptedNegativeData:
                continue
            unreported.append(response.request.path_url)
    assert unreported == []


def test_negative_data_rejection_single_element_array_serialization(ctx, response_factory):
    # `[67]` serializes as `page=67`, a valid integer, so a 200 is not a failure.

    operation = ctx.openapi.load_operation(
        "GET /job_info/scroll",
        {
            "parameters": [ctx.openapi.parameter("query", "page", {"type": "integer"}, required=False)],
            "responses": {
                "200": {"description": "Success"},
                "400": {"description": "Bad Request"},
            },
        },
    )

    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
        ),
        query={"page": [67]},
    )

    response = response_factory.requests(status_code=200)

    result = negative_data_rejection(
        check_context(),
        response,
        case,
    )

    assert result is None


def test_negative_data_rejection_non_mapping_query_with_another_invalid_location(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "a", {"type": "integer"}, required=None),
                ctx.openapi.parameter("header", "X-Id", {"type": "integer"}),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            parameter="X-Id",
            parameter_location=ParameterLocation.HEADER,
            mutations=(
                _mutation(
                    OperatorKind.CHANGE_TYPE,
                    ("type",),
                    parameter="X-Id",
                    location=ParameterLocation.HEADER,
                ),
            ),
        ),
        query="a=1",
        headers={"X-Id": "abc"},
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(), case)


@pytest.mark.parametrize(
    ("value", "reported"),
    [(["false"], True), ([-1], True), (["5"], False), ([5], False)],
    ids=["non-numeric-string", "below-minimum", "numeric-string", "valid-integer"],
)
def test_negative_data_rejection_single_element_array_element_validity(ctx, response_factory, value, reported):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer", "minimum": 1})],
        },
    )
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"id": value},
    )
    response = response_factory.requests(status_code=200)
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("version", "schema"),
    [
        ("3.0.2", {"anyOf": [{"type": "integer"}]}),
        ("3.0.2", {"oneOf": [{"type": "integer", "minimum": 1}]}),
        ("3.1.0", {"enum": [12345678901234567890]}),
    ],
    ids=["any-of-integer", "one-of-integer", "enum-large-integer"],
)
def test_negative_data_rejection_single_element_array_with_untyped_schema(ctx, response_factory, version, schema):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "id", schema)],
        },
        version=version,
    )
    value = str(schema["enum"][0]) if "enum" in schema else "5"
    case = operation.Case(
        _meta=build_metadata(query=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]),
        query={"id": [value]},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(), case) is None


def _type_mutation(name, location, new_value):
    return Mutation(
        path=(name,),
        parameter_location=location,
        schema_pointer=f"/properties/{name}",
        channel=MutationChannel.SCHEMA,
        operator=OperatorKind.CHANGE_TYPE,
        keywords=("type",),
        parameter=name,
        original_value="integer",
        new_value=new_value,
    )


@pytest.mark.parametrize("other_location", [ParameterLocation.QUERY, ParameterLocation.HEADER], ids=["query", "header"])
@pytest.mark.parametrize(
    ("other_value", "other_is_negated", "reported"),
    [("not-an-int", True, True), ("7", False, False)],
    ids=["other-invalid", "other-valid"],
)
def test_negative_data_rejection_valid_array_element_beside_invalid_parameter(
    ctx, response_factory, other_location, other_value, other_is_negated, reported
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "a", {"type": "integer"}),
                ctx.openapi.parameter(other_location.value, "b", {"type": "integer"}),
            ],
        },
    )
    mutations = [_type_mutation("a", ParameterLocation.QUERY, "array")]
    components = {"query": GenerationMode.NEGATIVE}
    if other_is_negated:
        mutations.append(_type_mutation("b", other_location, "string"))
        components[other_location.container_name] = GenerationMode.NEGATIVE
    query = {"a": [5]}
    headers = None
    if other_location == ParameterLocation.QUERY:
        query["b"] = other_value
    else:
        headers = {"b": other_value}
    case = operation.Case(
        _meta=build_metadata(**components, generation_modes=[GenerationMode.NEGATIVE], mutations=tuple(mutations)),
        query=query,
        headers=headers,
    )
    response = response_factory.requests(status_code=200)
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize("page", ["null", ["null", "null"]], ids=["single", "repeated"])
def test_negative_data_rejection_nullable_query_beside_invalid_header(ctx, page):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "page", {"type": "integer", "minimum": 1, "nullable": True}),
                        ctx.openapi.parameter("header", "X-Token", {"type": "string", "minLength": 1}),
                    ],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    case = schema["/items"]["GET"].Case(
        query={"page": page},
        headers={"X-Token": ""},
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE, headers=GenerationMode.NEGATIVE, generation_modes=[GenerationMode.NEGATIVE]
        ),
    )

    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), case.call(), case)


def test_negative_data_rejection_multiple_mutations_name_parameters(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /api/items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "kind", {"type": "string", "minLength": 2}),
                ctx.openapi.parameter("query", "tag", {"type": "string", "minLength": 2}, required=False),
            ],
            "responses": {"200": {"description": "Success"}, "400": {"description": "Bad Request"}},
        },
    )

    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Violates `minLength` at /properties/kind\nViolates `minLength` at /properties/tag",
            parameter_location=ParameterLocation.QUERY,
            mutations=tuple(
                Mutation(
                    path=(),
                    parameter_location=ParameterLocation.QUERY,
                    schema_pointer=f"/properties/{name}",
                    channel=MutationChannel.SCHEMA,
                    operator=OperatorKind.NEGATE_CONSTRAINTS,
                    keywords=("minLength",),
                    parameter=name,
                    original_value=None,
                    new_value=None,
                )
                for name in ("kind", "tag")
            ),
        ),
        query={"kind": "", "tag": ""},
    )

    with pytest.raises(AcceptedNegativeData) as exc:
        negative_data_rejection(check_context(), response_factory.requests(status_code=200), case)

    assert "Invalid component: parameters `kind`, `tag` in query" in str(exc.value)


@pytest.mark.parametrize(
    ("value", "reported"),
    [
        (7, False),
        (True, False),
        ({"7": "x"}, True),
    ],
    ids=["scalar-valid", "boolean-valid", "object-as-json-text"],
)
def test_negative_data_rejection_query_string_parameter_wire_form(ctx, response_factory, value, reported):
    # A wrong-typed query value can still reach the server as text that satisfies the declared schema.
    operation = ctx.openapi.load_operation(
        "GET /api/items",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "query", "kind", {"type": "string", "minLength": 1, "maxLength": 100, "pattern": "^\\S+$"}
                )
            ],
            "responses": {"200": {"description": "Success"}, "400": {"description": "Bad Request"}},
        },
    )

    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Invalid type object (expected string)",
            parameter="kind",
            parameter_location=ParameterLocation.QUERY,
        ),
        query={"kind": value},
    )
    response = response_factory.requests(status_code=200)

    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    "parameter_schema",
    [{"type": "boolean"}, {"type": "string", "enum": ["asc"]}, {"type": "string", "minLength": 1}],
    ids=["boolean", "enum", "min-length"],
)
@pytest.mark.parametrize("allow_empty_value", [True, False, None], ids=["allowed", "forbidden", "default"])
def test_negative_data_rejection_query_allow_empty_value(ctx, response_factory, parameter_schema, allow_empty_value):
    parameter = ctx.openapi.parameter("query", "filter", parameter_schema)
    if allow_empty_value is not None:
        parameter["allowEmptyValue"] = allow_empty_value
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [parameter],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Invalid query parameter",
            parameter="filter",
            parameter_location=ParameterLocation.QUERY,
        ),
        query={"filter": ""},
    )
    response = response_factory.requests(status_code=200)

    _assert_rejection(case, response, reported=allow_empty_value is not True)


@pytest.mark.parametrize(
    ("value", "reported"),
    [
        (EncodedPath("18"), False),
        (EncodedPath("3,4"), False),
        (EncodedPath("1.5"), True),
        (EncodedPath("a"), True),
    ],
    ids=["integer", "comma-joined-integers", "float", "non-numeric-string"],
)
def test_negative_data_rejection_path_array_negated_to_scalar(ctx, response_factory, value, reported):
    # `simple` style joins items with commas, so `18` is the wire form of the valid `[18]`.
    operation = ctx.openapi.load_operation(
        "GET /api/items/{ids}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "ids", {"type": "array", "items": {"type": "integer"}, "minItems": 1})
            ],
            "responses": {"200": {"description": "Success"}, "400": {"description": "Bad Request"}},
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="violates `type` at /properties/ids (was array, became integer)",
            parameter="ids",
            parameter_location=ParameterLocation.PATH,
            mutations=(
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="ids", location=ParameterLocation.PATH),
            ),
        ),
        path_parameters={"ids": value},
    )
    response = response_factory.requests(status_code=200)

    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize(
    ("collection_format", "items", "value", "reported"),
    [
        ("pipes", {"type": "integer"}, "1|2", False),
        ("pipes", {"type": "integer"}, "1,2", True),
        ("pipes", {"type": "array", "items": {"type": "integer"}}, "1,2|3", False),
        ("pipes", {"type": "array", "items": {"type": "integer"}, "maxItems": 1}, "1,2|3", True),
        ("csv", {"type": "array", "items": {"type": "integer"}}, "1,,2", False),
        ("csv", {"type": "array", "items": {"type": "integer"}}, "1,a", True),
        ("csv", {"type": "array", "items": {"type": "integer"}, "collectionFormat": "pipes"}, "1|2,3", False),
        ("csv", {"type": "array", "items": {"type": "number"}}, "1.5,inf", False),
        ("csv", {"type": "array", "items": {"type": "string"}, "minItems": 1}, "a,", False),
        ("csv", INTEGER_AND_STRING["items"], "1,a", False),
        ("csv", INTEGER_AND_STRING["items"], "a,1", True),
        ("csv", [{"type": "integer"}], "1,a", False),
        ("pipes", INTEGER_AND_STRING, "1,a|2,b", False),
        ("pipes", INTEGER_AND_STRING, "1,a|b,2", True),
    ],
    ids=[
        "flat",
        "flat-other-separator",
        "nested",
        "nested-too-many-items",
        "nested-blank-item",
        "nested-non-numeric-item",
        "nested-inner-format",
        "nested-non-finite-item",
        "nested-blank-string",
        "by-position",
        "by-position-wrong-order",
        "by-position-more-items",
        "nested-by-position",
        "nested-by-position-wrong-order",
    ],
)
def test_negative_data_rejection_splits_path_array_by_collection_format(
    ctx, response_factory, collection_format, items, value, reported
):
    parameter = {
        "name": "ids",
        "in": "path",
        "required": True,
        "type": "array",
        "items": items,
        "collectionFormat": collection_format,
    }
    _assert_path_rejection(
        ctx, response_factory, "/items/{ids}", [parameter], {"ids": value}, reported=reported, version="2.0"
    )


INTEGERS = {"type": "array", "items": {"type": "integer"}}
STRINGS = {"type": "array", "items": {"type": "string"}}
NESTED_INTEGERS = {"type": "array", "items": INTEGERS}


def _call_with_form_array(ctx, media_type, definition, body, mode, status_code):
    parameters = [
        {"name": "ids", "in": "formData", "required": True, **definition},
        {"name": "kind", "in": "formData", "type": "integer"},
    ]
    app = ctx.openapi.make_flask_app(
        {"/items": {"post": {"consumes": [media_type], "parameters": parameters}}}, version="2.0"
    )

    @app.route("/api/items", methods=["POST"])
    def items():
        return "", status_code

    operation = ctx.openapi.load_app_schema(app)["/items"]["POST"]
    case = operation.Case(
        _meta=build_metadata(body=mode, generation_modes=[mode]),
        body=body,
        media_type=media_type,
    )
    return case, case.call()


@pytest.mark.parametrize("media_type", [MULTIPART, URLENCODED])
@pytest.mark.parametrize(
    ("definition", "body", "reported"),
    [
        (INTEGERS, {"ids": 0}, False),
        ({**INTEGERS, "maxItems": 2}, {"ids": [1, 2, 3]}, True),
        (INTEGERS, {"ids": ["a"]}, True),
        (INTEGERS, {"ids": [None]}, True),
        (INTEGERS, {"ids": None}, False),
        ({**INTEGERS, "minItems": 1}, {"ids": None}, True),
        ({**INTEGERS, "collectionFormat": "pipes"}, {"ids": "1|2"}, False),
        ({**INTEGERS, "collectionFormat": "pipes"}, {"ids": "1,2"}, True),
        ({**INTEGERS, "collectionFormat": "multi"}, {"ids": 0}, False),
        ({**INTEGERS, "collectionFormat": "multi", "maxItems": 2}, {"ids": [1, 2, 3]}, True),
        ({**STRINGS, "minItems": 2}, {"ids": ["a,b"]}, False),
        (NESTED_INTEGERS, {"ids": [0]}, False),
        ({**NESTED_INTEGERS, "collectionFormat": "pipes"}, {"ids": [0, [1, 2]]}, False),
        ({**NESTED_INTEGERS, "collectionFormat": "pipes", "maxItems": 1}, {"ids": [[1], [2]]}, True),
        ({**NESTED_INTEGERS, "collectionFormat": "multi"}, {"ids": [0, 1]}, False),
        ({**NESTED_INTEGERS, "collectionFormat": "multi"}, {"ids": [["a"]]}, True),
        ({**NESTED_INTEGERS, "collectionFormat": "multi"}, {"ids": None}, True),
        ({**INTEGERS, "allowEmptyValue": True}, {"ids": 0}, False),
        ({**INTEGERS, "allowEmptyValue": True}, {"ids": ["a"]}, True),
        (INTEGERS, {"ids": 0, "kind": "a"}, True),
        (INTEGERS, {"ids": 0, "unknown": 1}, True),
        (INTEGERS, {"kind": 1}, True),
        (INTEGERS, [], True),
    ],
    ids=[
        "scalar",
        "too-many-items",
        "invalid-item",
        "null-item",
        "null",
        "null-with-min-items",
        "pipes-text",
        "pipes-other-separator",
        "multi-scalar",
        "multi-too-many-items",
        "separator-in-item",
        "nested-scalar",
        "nested-pipes-scalar",
        "nested-pipes-too-many-items",
        "nested-multi-scalars",
        "nested-multi-invalid-item",
        "nested-multi-null",
        "allow-empty-value-scalar",
        "allow-empty-value-invalid-item",
        "other-field-invalid",
        "unknown-field",
        "array-omitted",
        "non-object",
    ],
)
def test_negative_data_rejection_splits_form_array_by_collection_format(ctx, media_type, definition, body, reported):
    case, response = _call_with_form_array(ctx, media_type, definition, body, GenerationMode.NEGATIVE, 200)
    _assert_rejection(case, response, reported=reported)


@pytest.mark.parametrize("media_type", [MULTIPART, URLENCODED])
@pytest.mark.parametrize(
    ("definition", "value", "reported"),
    [
        (INTEGERS, [1, 2], True),
        ({**STRINGS, "maxItems": 2}, ["a,b", "c"], False),
        ({**STRINGS, "maxItems": 2}, ["a", "c"], True),
        ({**STRINGS, "maxItems": 2, "collectionFormat": "pipes"}, ["a,b", "c"], True),
        ({**STRINGS, "maxItems": 2, "collectionFormat": "multi"}, ["a,b", "c"], True),
        ({**NESTED_INTEGERS, "collectionFormat": "pipes"}, [[1, 2], [3]], True),
        ({**INTEGERS, "allowEmptyValue": True}, "", True),
        ({"type": "array", "items": {"type": "string", "pattern": "["}}, ["a,b"], True),
    ],
    ids=[
        "integers",
        "separator-in-item",
        "separator-not-in-item",
        "other-separator-in-item",
        "multi-separator-in-item",
        "nested",
        "allow-empty-value-blank",
        "schema-without-validator",
    ],
)
def test_positive_data_acceptance_skips_form_array_misread_by_splitting(ctx, media_type, definition, value, reported):
    case, response = _call_with_form_array(ctx, media_type, definition, {"ids": value}, GenerationMode.POSITIVE, 400)
    if reported:
        with pytest.raises(RejectedPositiveData):
            positive_data_acceptance(check_context(), response, case)
    else:
        assert positive_data_acceptance(check_context(), response, case) is None


PATH_OBJECT = {"type": "object", "properties": {"a": {"type": "integer"}}, "minProperties": 1}
PATH_STRING = {"type": "string", "minLength": 2}


@pytest.mark.parametrize(
    ("schema", "style", "value", "reported"),
    [
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "label"}, ".0", False),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "label"}, ".0,5", False),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "label"}, ".0,5,7", True),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "label"}, ".a", True),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "label", "explode": True}, ".0.5", False),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "matrix"}, ";ids=0,5", False),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "matrix", "explode": True}, ";ids=0;ids=5", False),
        (NON_EMPTY_ARRAY_PARAMETER, {"style": "matrix", "explode": True}, ";ids=0,5", True),
        (PATH_OBJECT, {}, ",0", False),
        (PATH_OBJECT, {}, "a,1", False),
        (PATH_OBJECT, {}, "a,b", True),
        (PATH_OBJECT, {}, "a", True),
        (PATH_OBJECT, {"explode": True}, "a=1,b=2", False),
        (PATH_OBJECT, {"style": "label"}, ".a,1", False),
        (PATH_OBJECT, {"style": "label", "explode": True}, ".a=1.b=2", False),
        (PATH_OBJECT, {"style": "matrix"}, ";ids=a,1", False),
        (PATH_OBJECT, {"style": "matrix", "explode": True}, ";a=1;b=2", False),
        (PATH_OBJECT, {"style": "matrix", "explode": True}, ";a=b", True),
        (PATH_STRING, {}, "%20", True),
        (PATH_STRING, {"style": "label"}, ".a", True),
        (PATH_STRING, {"style": "matrix"}, ";ids=a", True),
    ],
    ids=[
        "label-array-scalar",
        "label-array",
        "label-array-too-many-items",
        "label-array-invalid-item",
        "label-array-exploded",
        "matrix-array",
        "matrix-array-exploded",
        "matrix-array-exploded-comma-in-item",
        "simple-object-blank-name",
        "simple-object",
        "simple-object-invalid-member",
        "simple-object-without-value",
        "simple-object-exploded",
        "label-object",
        "label-object-exploded",
        "matrix-object",
        "matrix-object-exploded",
        "matrix-object-exploded-invalid-member",
        "encoded-string-too-short",
        "label-string-too-short",
        "matrix-string-too-short",
    ],
)
def test_negative_data_rejection_reads_path_value_by_style(ctx, response_factory, schema, style, value, reported):
    parameter = {"name": "ids", "in": "path", "required": True, "schema": schema, **style}
    _assert_path_rejection(
        ctx, response_factory, "/items/{ids}", [parameter], {"ids": EncodedPath(value)}, reported=reported
    )


SCHEMA_INTEGER = {"schema": {"type": "integer"}}
SCHEMA_STRING = {"schema": {"type": "string"}}
SCHEMA_ARRAY = {"schema": NON_EMPTY_ARRAY_PARAMETER}
SCHEMA_UP_TO_TWO_STRINGS = {"schema": {**STRING_ARRAY_PARAMETER, "maxItems": 2}}
JSON_ENUM = {"content": {"application/json": {"schema": {"enum": ["x"]}}}}


@pytest.mark.parametrize(
    ("other", "value", "container", "sent", "reported"),
    [
        (SCHEMA_INTEGER, EncodedPath("abc"), SCHEMA_ARRAY, "1,2", True),
        (SCHEMA_INTEGER, EncodedPath("abc"), {"schema": PATH_OBJECT}, "a,1", True),
        (SCHEMA_INTEGER, EncodedPath("5"), SCHEMA_ARRAY, "1,2", False),
        (SCHEMA_ARRAY, EncodedPath("a"), SCHEMA_ARRAY, "1,2", True),
        ({**SCHEMA_INTEGER, "style": "label"}, EncodedPath(".5"), SCHEMA_ARRAY, "1,2", False),
        (JSON_ENUM, EncodedPath('"x"'), SCHEMA_ARRAY, "1,2", False),
        (JSON_ENUM, EncodedPath('"y"'), SCHEMA_ARRAY, "1,2", True),
        (SCHEMA_STRING, 5, SCHEMA_UP_TO_TWO_STRINGS, "a,b", False),
        (SCHEMA_STRING, EncodedPath("x"), SCHEMA_UP_TO_TWO_STRINGS, "a,b", False),
        (SCHEMA_STRING, EncodedPath("x"), SCHEMA_UP_TO_TWO_STRINGS, "a,b,c", True),
        (SCHEMA_STRING, EncodedPath("x"), {**SCHEMA_UP_TO_TWO_STRINGS, "style": "label"}, "a,b", True),
    ],
    ids=[
        "invalid-integer-beside-array",
        "invalid-integer-beside-object",
        "valid-integer-beside-array",
        "invalid-array-beside-array",
        "valid-label-integer-beside-array",
        "valid-json-beside-array",
        "invalid-json-beside-array",
        "non-string-value-beside-array",
        "valid-string-beside-array",
        "valid-string-beside-too-many-items",
        "valid-string-beside-array-without-label-prefix",
    ],
)
def test_negative_data_rejection_checks_every_path_parameter_beside_container(
    ctx, response_factory, other, value, container, sent, reported
):
    parameters = [
        {"name": "other", "in": "path", "required": True, **other},
        {"name": "ids", "in": "path", "required": True, **container},
    ]
    _assert_path_rejection(
        ctx,
        response_factory,
        "/items/{other}/{ids}",
        parameters,
        {"other": value, "ids": EncodedPath(sent)},
        reported=reported,
    )


@pytest.mark.parametrize(("sent", "reported"), [("1,2", False), ("1,abc", True)], ids=["valid-array", "invalid-array"])
def test_negative_data_rejection_ignores_undeclared_path_value_beside_container(ctx, response_factory, sent, reported):
    # Hooks may add path values that the schema does not declare.
    parameter = {"name": "ids", "in": "path", "required": True, "schema": NON_EMPTY_ARRAY_PARAMETER}
    _assert_path_rejection(
        ctx,
        response_factory,
        "/items/{ids}",
        [parameter],
        {"tenant": "acme", "ids": EncodedPath(sent)},
        reported=reported,
    )


def test_negative_data_rejection_path_string_numeric_serialization_with_other_negation(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "POST /api/run/{id}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "id", {"type": "integer"}),
                ctx.openapi.parameter("query", "key", {"type": "integer"}, required=False),
            ],
            "responses": {"200": {"description": "Success"}, "400": {"description": "Bad Request"}},
        },
    )

    case = operation.Case(
        _meta=build_metadata(
            path_parameters=GenerationMode.NEGATIVE,
            query=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Invalid type string (expected integer)",
            parameter="id",
            parameter_location=ParameterLocation.PATH,
        ),
        path_parameters={"id": "%2B1"},
        query={"key": "abc"},
    )
    response = response_factory.requests(status_code=200)

    with pytest.raises(Failure):
        negative_data_rejection(
            check_context(),
            response,
            case,
        )


def test_response_schema_conformance_with_surrogate_chars_in_response(response_factory, ctx):
    # `json.loads` accepts the lone surrogate `\uDCF3`, which the validator then fails to encode as UTF-8.
    operation = ctx.openapi.load_operation(
        "GET /test",
        {"responses": {"200": ctx.openapi.response({"type": "string"})}},
    )
    case = operation.Case()
    response = response_factory.requests(content=b'"\\udcf3"')
    response = Response.from_requests(response, True)

    with pytest.raises(MalformedJson) as exc_info:
        response_schema_conformance(
            check_context(),
            response,
            case,
        )
    failure = exc_info.value
    assert failure.document == '"\\udcf3"'
    assert failure.position == 1
    assert failure.lineno == 1
    assert failure.colno == 2


def test_compact_jwt_response_is_not_parsed_as_json(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /token",
        {"responses": {"200": ctx.openapi.response({"type": "string"}, media_type="application/jwt")}},
    )
    response = response_factory.requests(content=b"eyJhbGciOiJIUzI1NiJ9.e30.c2ln", content_type="application/jwt")
    response = Response.from_requests(response, True)

    assert response_schema_conformance(check_context(), response, operation.Case()) is None


def test_response_validation_reports_surrogate_returned_by_deserializer(ctx, response_factory):
    @schemathesis.deserializer("application/vnd.surrogate")
    def deserialize(_ctx, response):
        return "\udcf3"

    operation = ctx.openapi.load_operation(
        "GET /test",
        {"responses": {"200": ctx.openapi.response({"type": "string"}, media_type="application/vnd.surrogate")}},
    )
    response = Response.from_requests(
        response_factory.requests(content=b"x", content_type="application/vnd.surrogate"), True
    )
    with pytest.raises(MalformedJson) as exc_info:
        operation.validate_response(response)
    failure = exc_info.value
    assert (failure.document, failure.position, failure.lineno, failure.colno) == ("x", 0, 1, 1)


def test_response_schema_conformance_reports_malformed_response_media_type(response_factory, ctx):
    operation = ctx.openapi.load_operation(
        "GET /foo", {"responses": {"200": ctx.openapi.response({"type": "object"}, media_type="text")}}
    )
    case = operation.Case()
    response = response_factory.requests(content=b'{"a": 1}', content_type="text")

    with pytest.raises(FailureGroup) as exc_info:
        case.validate_response(response, checks=[response_schema_conformance])

    failures = exc_info.value.exceptions
    assert [type(failure) for failure in failures] == [ContentDeserializationError]
    assert failures[0].title == "Content deserialization error"
    assert "Malformed media type: `text`" in failures[0].message


BODY_SCHEMA = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
OPENAPI_3_RESPONSES = {"200": {"description": "OK", "content": {"application/json": {"schema": BODY_SCHEMA}}}}
SWAGGER_2_RESPONSES = {"200": {"description": "OK", "schema": BODY_SCHEMA}}


def _operation_with_json_response(ctx, method, version):
    if version == "2.0":
        definition = {"produces": ["application/json"], "responses": SWAGGER_2_RESPONSES}
    else:
        definition = {"responses": OPENAPI_3_RESPONSES}
    schema = ctx.openapi.load_schema({"/x": {method: definition}}, version=version)
    return schema["/x"][method.upper()]


@pytest.mark.parametrize("version", ["3.0.2", "2.0"], ids=["openapi-3", "swagger-2"])
def test_response_schema_conformance_skips_empty_head_body(ctx, response_factory, version):
    case = _operation_with_json_response(ctx, "head", version).Case()
    response = Response.from_requests(response_factory.requests(content=b"", method="HEAD"), True)
    assert response_schema_conformance(check_context(), response, case) is None


@pytest.mark.parametrize("version", ["3.0.2", "2.0"], ids=["openapi-3", "swagger-2"])
def test_response_schema_conformance_rejects_empty_get_body(ctx, response_factory, version):
    case = _operation_with_json_response(ctx, "get", version).Case()
    response = Response.from_requests(response_factory.requests(content=b"", method="GET"), True)
    with pytest.raises(MalformedJson, match=r"line 1 column 1 \(char 0\)"):
        response_schema_conformance(check_context(), response, case)


def _operation_with_ref_sibling_response(ctx, version, sibling):
    reference = {"$ref": "#/definitions/Base" if version == "2.0" else "#/components/schemas/Base", **sibling}
    base = {"type": "object", "properties": {"id": {"type": "integer"}}}
    if version == "2.0":
        definition = {
            "produces": ["application/json"],
            "responses": {"200": {"description": "OK", "schema": reference}},
        }
        schema = ctx.openapi.load_schema({"/x": {"get": definition}}, version=version, definitions={"Base": base})
    else:
        definition = {"responses": {"200": ctx.openapi.response(reference)}}
        schema = ctx.openapi.load_schema(
            {"/x": {"get": definition}}, version=version, components={"schemas": {"Base": base}}
        )
    return schema["/x"]["GET"]


@pytest.mark.parametrize("version", ["3.0.2", "2.0"], ids=["openapi-3.0", "swagger-2"])
def test_response_schema_conformance_ignores_keywords_next_to_ref(ctx, response_factory, version):
    case = _operation_with_ref_sibling_response(ctx, version, {"required": ["extra"], "minProperties": 3}).Case()
    response = Response.from_requests(response_factory.requests(content=b'{"id": 1}'), True)
    assert response_schema_conformance(check_context(), response, case) is None


@pytest.mark.parametrize(
    ("version", "keyword"),
    [("3.0.2", "nullable"), ("2.0", "x-nullable")],
    ids=["openapi-3.0", "swagger-2"],
)
def test_response_schema_conformance_honors_nullable_next_to_ref(ctx, response_factory, version, keyword):
    case = _operation_with_ref_sibling_response(ctx, version, {keyword: True, "required": ["extra"]}).Case()
    response = Response.from_requests(response_factory.requests(content=b"null"), True)
    assert response_schema_conformance(check_context(), response, case) is None


def test_response_schema_conformance_applies_keywords_next_to_ref_in_openapi_31(ctx, response_factory):
    case = _operation_with_ref_sibling_response(ctx, "3.1.0", {"required": ["extra"]}).Case()
    response = Response.from_requests(response_factory.requests(content=b'{"id": 1}'), True)
    with pytest.raises(JsonSchemaError, match='"extra" is a required property'):
        response_schema_conformance(check_context(), response, case)


@pytest.mark.parametrize(
    ("response_key", "expected_note"),
    [
        ("404", "Validated against the response schema for status code 404."),
        ("4XX", "Validated against the response schema for `4XX` (status code 404)."),
        ("default", "Validated against the `default` response schema (status code 404)."),
    ],
    ids=["exact", "wildcard", "default"],
)
def test_response_schema_conformance_names_matched_response(ctx, response_factory, response_key, expected_note):
    # Two definitions share a `code` field with different types; the note must state which response schema was used.
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "responses": {
                "200": ctx.openapi.response({"properties": {"code": {"type": "string"}}}),
                response_key: ctx.openapi.response({"properties": {"code": {"type": "integer"}}}, description="Error"),
            }
        },
    )
    case = operation.Case()
    response = response_factory.requests(status_code=404, content=b'{"code": "213"}')
    response = Response.from_requests(response, True)

    with pytest.raises(Failure) as exc_info:
        response_schema_conformance(_CHECK_CTX, response, case)
    assert expected_note in exc_info.value.message


_CHECK_CTX = check_context()

_DATE_TIME_PATHS = {
    "/test": {
        "get": {
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {"application/json": {"schema": {"type": "string", "format": "date-time"}}},
                }
            }
        }
    }
}
# `str(datetime)` renders a space separator, not the RFC 3339 `T`.
_STR_DATETIME_RESPONSE = b'"2018-03-26 14:43:59.004000+00:00"'


def test_response_schema_conformance_invalid_format_fails_by_default(ctx, response_factory):
    schema = ctx.openapi.load_schema(_DATE_TIME_PATHS)
    case = schema["/test"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(content=_STR_DATETIME_RESPONSE), True)

    with pytest.raises(JsonSchemaError, match='is not a "date-time"'):
        response_schema_conformance(_CHECK_CTX, response, case)


# A `writeOnly` property is rewritten to a schema nothing satisfies; the message must still read as English.
def test_response_schema_conformance_forbidden_property_message(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "object",
                        "properties": {"secret": {"type": "string", "writeOnly": True}},
                    }
                )
            }
        },
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(content=b'{"secret": "s"}'), True)

    with pytest.raises(JsonSchemaError) as exc_info:
        response_schema_conformance(_CHECK_CTX, response, case)
    assert exc_info.value.message.startswith('Property "secret" is not allowed')


nested_write_only_property = pytest.mark.parametrize(
    ("property_schema", "object_type", "version"),
    [
        pytest.param({"$ref": "#/components/schemas/Secret"}, "object", "3.0.2", id="reference"),
        pytest.param({"allOf": [{"$ref": "#/components/schemas/Secret"}]}, "object", "3.0.2", id="allOf-reference"),
        pytest.param({"allOf": [{"writeOnly": True}, {"type": "string"}]}, "object", "3.0.2", id="allOf-inline"),
        pytest.param(
            {"anyOf": [{"$ref": "#/components/schemas/Secret"}, {"type": "null"}]},
            "object",
            "3.1.0",
            id="anyOf-nullable",
        ),
        pytest.param(
            {"$ref": "#/components/schemas/Secret", "nullable": True},
            "object",
            "3.0.2",
            id="openapi-30-nullable",
        ),
        pytest.param({"writeOnly": True}, None, "3.0.2", id="untyped-object"),
        pytest.param({"writeOnly": True}, ["object", "null"], "3.1.0", id="object-null-union"),
    ],
)


@nested_write_only_property
def test_response_schema_conformance_rejects_nested_write_only_property(
    ctx, response_factory, property_schema, object_type, version
):
    response_schema = {"properties": {"secret": property_schema}}
    if object_type is not None:
        response_schema["type"] = object_type
    operation = ctx.openapi.load_operation(
        "GET /test",
        {"responses": json_ok(response_schema)},
        version=version,
        components={"schemas": {"Secret": {"type": "string", "writeOnly": True}}},
    )
    response = response_factory.requests(content=b'{"secret": "s"}')

    with pytest.raises(FailureGroup, match='Property "secret" is not allowed'):
        operation.Case().validate_response(response, checks=[response_schema_conformance])


@nested_write_only_property
def test_response_schema_conformance_accepts_missing_nested_write_only_property(
    ctx, response_factory, property_schema, object_type, version
):
    # `required` on a writeOnly field applies to requests only.
    response_schema = {"properties": {"secret": property_schema}, "required": ["secret"]}
    if object_type is not None:
        response_schema["type"] = object_type
    operation = ctx.openapi.load_operation(
        "GET /test",
        {"responses": json_ok(response_schema)},
        version=version,
        components={"schemas": {"Secret": {"type": "string", "writeOnly": True}}},
    )
    response = response_factory.requests(content=b"{}")

    assert operation.Case().validate_response(response, checks=[response_schema_conformance]) is None


def test_response_schema_conformance_reports_boolean_branch_rejection(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {"responses": {"200": ctx.openapi.response({"allOf": [{"type": "object"}, False]})}},
        version="3.1.0",
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(content=b"{}"), True)

    with pytest.raises(JsonSchemaError) as exc:
        response_schema_conformance(_CHECK_CTX, response, case)
    assert exc.value.message == (
        "False schema does not allow {}\n\n"
        "Validated against the response schema for status code 200.\n\n"
        "Schema at /allOf:\n\n    false\n\nValue:\n\n    {}"
    )


def _dynamic_tree(identifier):
    return {
        "$id": identifier,
        "$dynamicAnchor": "node",
        "type": "object",
        "properties": {"id": {"type": "integer"}, "children": {"type": "array", "items": {"$dynamicRef": "#node"}}},
    }


_INTEGER_SCHEMA_SECTION = '    {\n        "type": "integer"\n    }\n\n'


@pytest.mark.parametrize(
    ("version", "media_type", "media_type_object", "body", "schema_section"),
    [
        (
            "3.2.0",
            "application/json",
            {"schema": {"type": "array", "items": _dynamic_tree("https://example.com/tree")}},
            '[{"id":1,"children":[{"id":"y"}]}]',
            "Schema at /items/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION,
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": _dynamic_tree("https://example.com/tree")},
            '{"id":1,"children":[{"id":"y"}]}\n',
            "Schema at /items/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION,
        ),
        (
            "3.2.0",
            "application/json",
            {
                "schema": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "tree": _dynamic_tree("https://example.com/tree")},
                }
            },
            '{"id":"s","tree":{"id":1,"children":[{"id":"y"}]}}',
            "Schema at /properties/tree/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION,
        ),
        (
            "3.2.0",
            "application/json",
            {
                "schema": {
                    "allOf": [
                        {"$id": "https://example.com/list", "type": "array"},
                        {"items": _dynamic_tree("https://example.com/tree")},
                    ]
                }
            },
            '[{"id":1,"children":[{"id":"y"}]}]',
            "Schema at /allOf/1/items/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION,
        ),
        (
            "3.2.0",
            "application/json",
            {"schema": {"type": "array", "items": _dynamic_tree("tree")}},
            '[{"id":1,"children":[{"id":"y"}]}]',
            "",
        ),
        (
            "3.0.2",
            "application/json",
            {
                "schema": {
                    "type": "array",
                    "items": {"id": "https://example.com/item", "properties": {"id": {"type": "integer"}}},
                }
            },
            '[{"id":"y"}]',
            "Schema at /items/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION,
        ),
    ],
    ids=["json", "jsonl-item-schema", "same-path-in-outer-schema", "next-to-another-id", "relative-id", "draft-4-id"],
)
def test_response_schema_conformance_renders_failure_inside_embedded_resource(
    ctx, response_factory, version, media_type, media_type_object, body, schema_section
):
    # A keyword reached through `$dynamicRef` is located relative to the schema that declares `$id`.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"responses": {"200": {"description": "OK", "content": {media_type: media_type_object}}}},
        version=version,
    )
    response = response_factory.core(content=body.encode(), headers={"content-type": [media_type]})

    with pytest.raises(JsonSchemaError) as exc:
        operation.validate_response(response)
    record = "Item #0: " if media_type == "application/jsonl" else ""
    assert exc.value.message == (
        f'{record}"y" is not of type "integer"\n\n'
        "Validated against the response schema for status code 200.\n\n"
        f'{schema_section}Value:\n\n    "y"'
    )


def _tree_items(keyword, identifier, reference):
    tree = {
        keyword: identifier,
        "type": "object",
        "properties": {"id": {"type": "integer"}, "children": {"type": "array", "items": {"$ref": reference}}},
    }
    return {"type": "array", "items": tree}


_TREE = "https://example.com/tree"
_TREE_BODY = '[{"id":1,"children":[{"id":"y"}]}]'


def _resource_with_own_id(uri, id_type):
    return {"$id": uri, "properties": {"id": {"$ref": "#/$defs/Id"}}, "$defs": {"Id": {"type": id_type}}}


@pytest.mark.parametrize(
    ("version", "schema", "schemas", "body", "location"),
    [
        ("3.1.0", _resource_with_own_id("https://example.com/item", "integer"), {}, '{"id":"y"}', "/$defs/Id"),
        (
            "3.0.2",
            {
                "id": "https://example.com/item",
                "properties": {"id": {"$ref": "#/definitions/Id"}},
                "definitions": {"Id": {"type": "integer"}},
            },
            {},
            '{"id":"y"}',
            "/definitions/Id",
        ),
        (
            "3.1.0",
            {
                "$id": "https://example.com/item",
                "properties": {"id": {"type": "integer"}, "copy": {"$ref": "#/properties/id"}},
            },
            {},
            '{"id":1,"copy":"y"}',
            "/properties/id",
        ),
        (
            "3.1.0",
            {
                "$id": "https://example.com/outer",
                "properties": {
                    "name": {"$ref": "#/$defs/Id"},
                    "inner": _resource_with_own_id("https://example.com/inner", "integer"),
                },
                "$defs": {"Id": {"type": "string"}},
            },
            {},
            '{"name":"x","inner":{"id":"y"}}',
            "/$defs/Id",
        ),
        (
            "3.1.0",
            {"properties": {"a": {"$ref": "https://example.com/a"}, "b": {"$ref": "https://example.com/b"}}},
            {
                "A": _resource_with_own_id("https://example.com/a", "string"),
                "B": _resource_with_own_id("https://example.com/b", "integer"),
            },
            '{"a":{"id":"x"},"b":{"id":"y"}}',
            "/$defs/Id",
        ),
        (
            "3.1.0",
            {"$id": "https://example.com/item", "properties": {"id": {"$ref": "#/components/schemas/Id"}}},
            {"Id": {"type": "integer"}},
            '{"id":"y"}',
            "/components/schemas/Id",
        ),
        ("3.1.0", _tree_items("$id", _TREE, _TREE), {}, _TREE_BODY, "/tree/properties/id"),
        ("3.0.2", _tree_items("id", _TREE, _TREE), {}, _TREE_BODY, "/tree/properties/id"),
        ("3.1.0", _tree_items("$id", "tree", "tree"), {}, _TREE_BODY, "/tree/properties/id"),
        (
            "3.1.0",
            _tree_items("$id", "https://example.com/schemas/tree", "tree"),
            {},
            _TREE_BODY,
            "/tree/properties/id",
        ),
        ("3.1.0", _tree_items("$id", "schemas/tree", "tree"), {}, _TREE_BODY, "/tree/properties/id"),
        ("3.1.0", _tree_items("$id", "./tree", "tree"), {}, _TREE_BODY, "/tree/properties/id"),
    ],
    ids=[
        "defs",
        "draft-4-definitions",
        "own-property",
        "nested-resource",
        "named-resources",
        "document-component",
        "reference-to-id",
        "reference-to-draft-4-id",
        "reference-to-relative-id",
        "reference-relative-to-id",
        "reference-relative-to-relative-id",
        "reference-to-dot-segment-id",
    ],
)
def test_response_schema_conformance_resolves_references_inside_embedded_resource(
    ctx, response_factory, version, schema, schemas, body, location
):
    # A reference inside a schema that declares `$id` resolves against that schema, falling back to the document.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"responses": {"200": ctx.openapi.response(schema)}},
        version=version,
        components={"schemas": schemas},
    )
    response = response_factory.core(content=body.encode())

    with pytest.raises(JsonSchemaError) as exc:
        operation.validate_response(response)
    assert exc.value.message == (
        '"y" is not of type "integer"\n\n'
        "Validated against the response schema for status code 200.\n\n"
        f"Schema at {location}:\n\n" + _INTEGER_SCHEMA_SECTION + 'Value:\n\n    "y"'
    )


@pytest.mark.parametrize("version", ["2.0", "3.0.2", "3.1.0"])
def test_response_schema_conformance_names_negated_reference(ctx, response_factory, version):
    prefix = "#/definitions/" if version == "2.0" else "#/components/schemas/"
    schema = {"type": "object", "properties": {"tag": {"not": {"$ref": f"{prefix}Tag"}}}}
    if version == "2.0":
        response = {"description": "OK", "schema": schema}
        components = {"definitions": {"Tag": {"type": "string"}}}
    else:
        response = ctx.openapi.response(schema)
        components = {"components": {"schemas": {"Tag": {"type": "string"}}}}
    operation = ctx.openapi.load_operation(
        "GET /items", {"responses": {"200": response}}, version=version, **components
    )

    with pytest.raises(JsonSchemaError) as exc:
        operation.validate_response(response_factory.core(content=b'{"tag": "x"}'))
    assert exc.value.validation_message == '{"$ref":"#/components/schemas/Tag"} is not allowed for "x"'


def test_response_schema_conformance_validate_formats_disabled(ctx, response_factory):
    config = SchemathesisConfig.from_dict({"checks": {"response_schema_conformance": {"validate-formats": False}}})
    schema = ctx.openapi.load_schema(_DATE_TIME_PATHS, config=config)
    case = schema["/test"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(content=_STR_DATETIME_RESPONSE), True)

    assert response_schema_conformance(_CHECK_CTX, response, case) is None


@pytest.mark.parametrize(
    ("identifier", "reference"),
    [("tree", "tree"), ("schemas/tree", "tree")],
    ids=["relative-id", "reference-relative-to-relative-id"],
)
def test_response_schema_conformance_follows_relative_id_in_document_loaded_from_file(
    ctx, tmp_path, response_factory, identifier, reference
):
    # The relative `$id` names a resource relative to the document file, and no file exists there.
    tree = {
        "$id": identifier,
        "type": "object",
        "properties": {"id": {"type": "integer"}, "children": {"type": "array", "items": {"$ref": reference}}},
    }
    raw_schema = ctx.openapi.build_schema(
        {"/items": {"get": {"responses": {"200": ctx.openapi.response(tree)}}}},
        version="3.1.0",
    )
    (tmp_path / "openapi.json").write_text(json.dumps(raw_schema))
    operation = schemathesis.openapi.from_path(tmp_path / "openapi.json")["/items"]["GET"]

    with pytest.raises(JsonSchemaError) as exc:
        operation.validate_response(response_factory.core(content=b'{"id":1,"children":[{"id":"y"}]}'))
    assert exc.value.message == (
        '"y" is not of type "integer"\n\n'
        "Validated against the response schema for status code 200.\n\n"
        "Schema at /tree/properties/id:\n\n" + _INTEGER_SCHEMA_SECTION + 'Value:\n\n    "y"'
    )


def _discriminator_schema(ctx, *, discriminator, version="3.0.2"):
    return ctx.openapi.load_schema(
        {
            "/pets": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "anyOf": [
                                    {"$ref": "#/components/schemas/Cat"},
                                    {"$ref": "#/components/schemas/Dog"},
                                    {"$ref": "#/components/schemas/Bird"},
                                    {"$ref": "#/components/schemas/Feline"},
                                    {"$ref": "#/components/schemas/Lion"},
                                ],
                                "discriminator": discriminator,
                            }
                        )
                    }
                }
            }
        },
        version=version,
        components={
            "schemas": {
                "Cat": {"type": "object", "properties": {"petType": {"type": "string"}}},
                "Dog": {"type": "object", "properties": {"petType": {"type": "string"}}},
                "Bird": {"type": "object", "properties": {"petType": {"type": "string", "enum": ["bird"]}}},
                "Feline": {"type": "object", "properties": {"petType": {"type": "string", "enum": ["cat", "kitten"]}}},
                "Lion": {"type": "object", "properties": {"petType": {"type": "string", "enum": ["cat", "lion"]}}},
            }
        },
    )


@pytest.mark.parametrize(
    ("body", "discriminator", "should_fail"),
    [
        # Implicit mapping: schema name matches discriminator value
        ({"petType": "Cat"}, {"propertyName": "petType"}, False),
        ({"petType": "Dog"}, {"propertyName": "petType"}, False),
        ({"petType": "Fish"}, {"propertyName": "petType"}, True),
        # Explicit mapping values are valid
        (
            {"petType": "feline"},
            {
                "propertyName": "petType",
                "mapping": {"feline": "#/components/schemas/Cat", "canine": "#/components/schemas/Dog"},
            },
            False,
        ),
        # Implicit schema names stay valid next to an explicit mapping
        (
            {"petType": "Cat"},
            {
                "propertyName": "petType",
                "mapping": {"feline": "#/components/schemas/Cat", "canine": "#/components/schemas/Dog"},
            },
            False,
        ),
        # Unknown value fails
        (
            {"petType": "Fish"},
            {
                "propertyName": "petType",
                "mapping": {"feline": "#/components/schemas/Cat", "canine": "#/components/schemas/Dog"},
            },
            True,
        ),
        # Missing property: the check defers to JSON Schema `required`
        ({}, {"propertyName": "petType"}, False),
        # No `propertyName`: the check skips
        ({"petType": "Fish"}, {}, False),
        # Open API 3.2 routes unknown values to the `defaultMapping` schema
        ({"petType": "Fish"}, {"propertyName": "petType", "defaultMapping": "#/components/schemas/Dog"}, False),
        # The single value a branch pins for the property selects that branch
        ({"petType": "bird"}, {"propertyName": "petType"}, False),
        (
            {"petType": "bird"},
            {
                "propertyName": "petType",
                "mapping": {"feline": "#/components/schemas/Cat", "canine": "#/components/schemas/Dog"},
            },
            False,
        ),
        ({"petType": "parrot"}, {"propertyName": "petType"}, True),
        # Every value of a branch's multi-value `enum` selects it, including values another branch shares
        ({"petType": "kitten"}, {"propertyName": "petType"}, False),
        ({"petType": "cat"}, {"propertyName": "petType"}, False),
    ],
    ids=[
        "implicit-valid-cat",
        "implicit-valid-dog",
        "implicit-invalid-fish",
        "explicit-valid-feline",
        "explicit-and-implicit-valid-cat",
        "explicit-invalid-fish",
        "missing-property-skip",
        "no-property-name-skip",
        "default-mapping-unknown-value",
        "literal-tag-valid-bird",
        "explicit-and-literal-tag-valid-bird",
        "literal-tag-invalid-parrot",
        "multi-value-tag-valid-kitten",
        "multi-value-tag-shared-cat",
    ],
)
def test_response_schema_conformance_discriminator(ctx, response_factory, body, discriminator, should_fail):
    schema = _discriminator_schema(ctx, discriminator=discriminator)
    operation = schema["/pets"]["GET"]
    case = operation.Case()
    response = response_factory.requests(content=json.dumps(body).encode())
    response = Response.from_requests(response, True)

    if should_fail:
        with pytest.raises(DiscriminatorMismatch) as exc_info:
            response_schema_conformance(_CHECK_CTX, response, case)
        assert exc_info.value.title == "Unknown discriminator value"
    else:
        assert response_schema_conformance(_CHECK_CTX, response, case) is None


def test_response_schema_conformance_discriminator_whole_file_ref(ctx, tmp_path, response_factory):
    (tmp_path / "cat.json").write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {"petType": {"type": "string"}, "name": {"type": "string"}},
                "required": ["petType", "name"],
            }
        )
    )
    (tmp_path / "openapi.json").write_text(
        json.dumps(
            {
                "openapi": "3.0.2",
                "info": {"title": "Pets", "version": "1.0"},
                "paths": {
                    "/pets": {
                        "get": {
                            "responses": {
                                "200": ctx.openapi.response(
                                    {
                                        "anyOf": [
                                            {"$ref": "cat.json"},
                                            {"$ref": "#/components/schemas/Dog"},
                                        ],
                                        "discriminator": {"propertyName": "petType"},
                                    }
                                )
                            }
                        }
                    }
                },
                "components": {
                    "schemas": {
                        "Dog": {
                            "type": "object",
                            "properties": {"petType": {"type": "string"}, "bark": {"type": "boolean"}},
                            "required": ["petType", "bark"],
                        }
                    }
                },
            }
        )
    )
    operation = schemathesis.openapi.from_path(tmp_path / "openapi.json")["/pets"]["GET"]

    assert (
        operation.validate_response(response_factory.requests(content=b'{"petType": "cat", "name": "Misty"}')) is None
    )
    with pytest.raises(Failure, match="known schema values: 'Dog', 'cat'"):
        operation.validate_response(response_factory.requests(content=b'{"petType": "cow", "name": "Misty"}'))


def test_response_schema_conformance_discriminator_ignores_nameless_reference(ctx, response_factory):
    # A reference to an `$id` ending in `/` has no implicit name, so it adds no known value.
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "anyOf": [
                            {"$ref": "https://example.invalid/"},
                            {"$ref": "#/components/schemas/Dog"},
                        ],
                        "discriminator": {"propertyName": "petType"},
                    }
                )
            }
        },
        version="3.1.0",
        components={
            "schemas": {
                "Root": {"$id": "https://example.invalid/", "type": "object"},
                "Dog": {"type": "object"},
            }
        },
    )
    with pytest.raises(Failure, match="known schema values: 'Dog'$"):
        operation.validate_response(response_factory.requests(content=b'{"petType": ""}'))


LEGACY_INTEGER_TUPLE = {"type": "array", "items": [{"type": "integer"}]}


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
@pytest.mark.parametrize(
    ("schema", "body", "instance_path"),
    [
        (INTEGER_THEN_STRINGS, [1, "a"], None),
        (INTEGER_THEN_STRINGS, ["x"], [0]),
        (INTEGER_THEN_STRINGS, [1, 2], [1]),
        (LEGACY_INTEGER_TUPLE, [1], None),
        (LEGACY_INTEGER_TUPLE, ["x"], [0]),
    ],
    ids=[
        "prefix-items-valid",
        "prefix-items-invalid-prefix",
        "prefix-items-invalid-rest",
        "tuple-valid",
        "tuple-invalid",
    ],
)
def test_response_schema_conformance_tuple_arrays(ctx, response_factory, version, schema, body, instance_path):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"responses": {"200": ctx.openapi.response(schema)}},
        version=version,
    )
    response = response_factory.requests(content=json.dumps(body).encode())
    if instance_path is None:
        operation.validate_response(response)
    else:
        with pytest.raises(JsonSchemaError) as exc:
            operation.validate_response(response)
        assert list(exc.value.instance_path) == instance_path


JSON_SEQUENCE_ITEM = {
    "type": "object",
    "properties": {"id": {"type": "integer"}},
    "required": ["id"],
    "additionalProperties": False,
}


def _validated_sequence(operation, response_factory, media_type, body):
    response = response_factory.core(content=body.encode(), headers={"content-type": [media_type]})
    try:
        operation.validate_response(response)
    except FailureGroup as group:
        failures = list(group.exceptions)
    except Failure as failure:
        failures = [failure]
    else:
        failures = []
    return [
        (type(failure), list(failure.instance_path), failure.message.partition("\n")[0])
        if isinstance(failure, JsonSchemaError)
        else (type(failure), (failure.lineno, failure.colno))
        if isinstance(failure, MalformedJson)
        else (type(failure), failure.message)
        for failure in failures
    ]


@pytest.mark.parametrize(
    ("version", "media_type", "media_type_object", "body", "expected"),
    [
        ("3.2.0", "application/jsonl", {"itemSchema": JSON_SEQUENCE_ITEM}, '{"id":1}\r\n\r\n{"id":2}\n', []),
        ("3.2.0", "application/jsonl", {"itemSchema": JSON_SEQUENCE_ITEM}, '\ufeff{"id":1}\n', []),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n{"id":"x"}\n',
            [(JsonSchemaError, [1, "id"], 'Item #1: "x" is not of type "integer"')],
        ),
        (
            "3.2.0",
            "application/x-ndjson",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n{"id":"x"}\n',
            [(JsonSchemaError, [1, "id"], 'Item #1: "x" is not of type "integer"')],
        ),
        (
            "3.2.0",
            "application/json-seq",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '\x1e{"id":1}\n\x1e{"id":"x"}\n',
            [(JsonSchemaError, [1, "id"], 'Item #1: "x" is not of type "integer"')],
        ),
        (
            "3.2.0",
            "application/geo+json-seq",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '\x1e{"id":"x"}\n',
            [(JsonSchemaError, [0, "id"], 'Item #0: "x" is not of type "integer"')],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM, "schema": {"maxItems": 1}},
            '{"id":1}\n{"id":2}\n',
            [(JsonSchemaError, [], '[{"id":1},{"id":2}] has more than 1 item')],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n{"id":2}\n{oops\n',
            [(MalformedJson, (3, 2))],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n\xa0\n',
            [(MalformedJson, (2, 1))],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n\u3000\n',
            [(MalformedJson, (2, 1))],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n\x1c\n',
            [(MalformedJson, (2, 1))],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '{"id":1}\n\x85\n',
            [(MalformedJson, (2, 1))],
        ),
        (
            "3.2.0",
            "application/json-seq",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            '\x1e{"id":1}\n\x1e\xa0\n',
            [(MalformedJson, (2, 2))],
        ),
        (
            "3.2.0",
            "application/jsonl",
            {
                "itemSchema": {
                    "properties": {
                        "payload": {"contentMediaType": "application/json", "contentSchema": {"type": "object"}}
                    }
                }
            },
            '{"payload":{"a":1}}\n{"payload":"[1]"}\n',
            [],
        ),
        ("3.1.0", "application/x-ndjson", {"schema": JSON_SEQUENCE_ITEM}, '{"id":1}\n{"id":2}\n', []),
        (
            "3.1.0",
            "application/x-ndjson",
            {"schema": {"type": "array", "items": {"type": "string"}}},
            '{"id":1}\n',
            [],
        ),
    ],
    ids=[
        "jsonl-valid",
        "jsonl-byte-order-mark",
        "jsonl-bad-item",
        "ndjson-bad-item",
        "json-seq-bad-item",
        "json-seq-suffix-bad-item",
        "stream-schema",
        "malformed-record-position",
        "jsonl-no-break-space-line",
        "jsonl-ideographic-space-line",
        "jsonl-file-separator-line",
        "jsonl-next-line-line",
        "json-seq-no-break-space-record",
        "content-keywords-annotate-only",
        "openapi-3-1-record-schema-unvalidated",
        "openapi-3-1-array-schema-unvalidated",
    ],
)
def test_response_schema_conformance_json_sequence(
    ctx, response_factory, version, media_type, media_type_object, body, expected
):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {"responses": {"200": {"description": "OK", "content": {media_type: media_type_object}}}},
        version=version,
    )
    assert _validated_sequence(operation, response_factory, media_type, body) == expected


@pytest.mark.parametrize(
    ("version", "definition", "media_type"),
    [
        (
            "2.0",
            {
                "produces": ["application/x-ndjson"],
                "responses": {"200": {"description": "OK", "schema": JSON_SEQUENCE_ITEM}},
            },
            "application/x-ndjson",
        ),
        (
            "3.0.2",
            {"responses": {"200": {"description": "OK", "content": {"*/*": {"schema": JSON_SEQUENCE_ITEM}}}}},
            "application/x-ndjson",
        ),
    ],
    ids=["swagger-2-produces", "wildcard-media-type"],
)
def test_response_schema_conformance_json_sequence_without_item_schema(
    ctx, response_factory, version, definition, media_type
):
    operation = ctx.openapi.load_operation("GET /items", definition, version=version)
    assert _validated_sequence(operation, response_factory, media_type, '{"id":1}\n{"id":2}\n') == []


MULTIPART_JSON_PART = '--b\r\nContent-Type: application/json\r\n\r\n{"id":%s}\r\n'


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("multipart/mixed; boundary=b", MULTIPART_JSON_PART % 1 + MULTIPART_JSON_PART % 2 + "--b--\r\n", []),
        (
            "multipart/mixed; boundary=b",
            MULTIPART_JSON_PART % 1 + MULTIPART_JSON_PART % '"x"' + "--b--\r\n",
            [(JsonSchemaError, [1, "id"], 'Item #1: "x" is not of type "integer"')],
        ),
        (
            "multipart/mixed; boundary=b",
            MULTIPART_JSON_PART % 1 + "--b\r\nContent-Type: application/yaml\r\n\r\nid: x\r\n--b--\r\n",
            [(JsonSchemaError, [1, "id"], 'Item #1: "x" is not of type "integer"')],
        ),
        ("multipart/mixed; boundary=b", MULTIPART_JSON_PART % '"x"' + "--b\r\n\r\nhello\r\n--b--\r\n", []),
        (
            "multipart/mixed; boundary=b",
            "--b\r\nContent-Type: multipart/mixed; boundary=c\r\n\r\n--c\r\n\r\nhello\r\n--c--\r\n--b--\r\n",
            [],
        ),
        ("multipart/mixed; boundary=b", "--b--\r\n", []),
        (
            "multipart/mixed; boundary=b",
            "hello",
            [
                (
                    ContentDeserializationError,
                    "Failed to deserialize response content:\n\n  Multipart body has no part delimited by boundary 'b'",
                )
            ],
        ),
        (
            "multipart/mixed",
            MULTIPART_JSON_PART % '"x"' + "--b--\r\n",
            [
                (
                    ContentDeserializationError,
                    "Failed to deserialize response content:\n\n  Multipart body has no boundary",
                )
            ],
        ),
    ],
    ids=[
        "json-valid",
        "json-bad-part",
        "yaml-bad-part",
        "part-without-deserializer",
        "nested-multipart",
        "no-parts",
        "no-delimiter",
        "missing-boundary",
    ],
)
def test_response_schema_conformance_multipart_mixed(ctx, response_factory, content_type, body, expected):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "responses": {
                "200": {"description": "OK", "content": {"multipart/mixed": {"itemSchema": JSON_SEQUENCE_ITEM}}}
            }
        },
        version="3.2.0",
    )
    assert _validated_sequence(operation, response_factory, content_type, body) == expected


def test_response_schema_conformance_json_sequence_discriminator(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {"application/jsonl": {"itemSchema": {"$ref": "#/components/schemas/Pet"}}},
                }
            }
        },
        version="3.2.0",
        components={
            "schemas": {
                "Pet": {
                    "anyOf": [{"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/Dog"}],
                    "discriminator": {"propertyName": "kind"},
                },
                "Cat": {"type": "object"},
                "Dog": {"type": "object"},
            }
        },
    )
    with pytest.raises(DiscriminatorMismatch, match="value 'Bird'"):
        operation.validate_response(
            response_factory.core(
                content=b'{"kind": "Cat"}\n{"kind": "Bird"}\n', headers={"content-type": ["application/jsonl"]}
            )
        )


def test_response_schema_conformance_discriminator_boolean_schema(ctx, response_factory):
    # Open API 3.1 allows boolean schemas in `anyOf`/`oneOf`; only `$ref` branches contribute implicit names.
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "anyOf": [
                            {"$ref": "#/components/schemas/Cat"},
                            True,
                        ],
                        "discriminator": {"propertyName": "petType"},
                    }
                )
            }
        },
        version="3.1.0",
        components={
            "schemas": {
                "Cat": {"type": "object", "properties": {"petType": {"type": "string"}}},
            }
        },
    )
    case = operation.Case()

    valid = response_factory.requests(content=b'{"petType": "Cat"}')
    assert response_schema_conformance(_CHECK_CTX, Response.from_requests(valid, True), case) is None

    invalid = response_factory.requests(content=b'{"petType": "Fish"}')
    with pytest.raises(DiscriminatorMismatch) as exc_info:
        response_schema_conformance(_CHECK_CTX, Response.from_requests(invalid, True), case)
    assert exc_info.value.title == "Unknown discriminator value"


def _single_response_schema(ctx, content):
    return ctx.openapi.load_schema(
        {"/test": {"get": {"responses": {"200": {"description": "OK", "content": content}}}}}
    )


def test_response_schema_conformance_skips_malformed_media_type_key(ctx, response_factory):
    schema = _single_response_schema(
        ctx,
        {
            "not a media type": {"schema": {"type": "string"}},
            "application/*": {"schema": {"type": "integer"}},
        },
    )
    case = schema["/test"]["GET"].Case()
    valid = Response.from_requests(response_factory.requests(content=b"42"), True)
    assert response_schema_conformance(_CHECK_CTX, valid, case) is None

    invalid = Response.from_requests(response_factory.requests(content=b'"text"'), True)
    with pytest.raises(JsonSchemaError, match='is not of type "integer"'):
        response_schema_conformance(_CHECK_CTX, invalid, case)


def test_response_schema_conformance_ignores_non_object_media_type_entry(ctx, response_factory):
    schema = _single_response_schema(ctx, {"application/json": "not an object"})
    case = schema["/test"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(content=b'"anything"'), True)
    assert response_schema_conformance(_CHECK_CTX, response, case) is None


def test_response_schema_conformance_discriminator_inline_branch(ctx, response_factory):
    schema = _single_response_schema(
        ctx,
        {
            "application/json": {
                "schema": {
                    "oneOf": [{"type": "object", "properties": {"petType": {"type": "string"}}}],
                    "discriminator": {"propertyName": "petType", "mapping": {"cat": "#/components/schemas/Cat"}},
                }
            }
        },
    )
    case = schema["/test"]["GET"].Case()
    valid = Response.from_requests(response_factory.requests(content=b'{"petType": "cat"}'), True)
    assert response_schema_conformance(_CHECK_CTX, valid, case) is None

    invalid = Response.from_requests(response_factory.requests(content=b'{"petType": "fish"}'), True)
    with pytest.raises(DiscriminatorMismatch) as exc_info:
        response_schema_conformance(_CHECK_CTX, invalid, case)
    assert exc_info.value.title == "Unknown discriminator value"


_KIND_BRANCHES = [{"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/Dog"}]
_KIND_MAPPING = {"propertyName": "kind", "mapping": {"cat": "#/components/schemas/Cat"}}


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
@pytest.mark.parametrize(
    ("response_schema", "body", "should_fail"),
    [
        ({"$ref": "#/components/schemas/AnyPet"}, {"kind": "parrot"}, True),
        ({"$ref": "#/components/schemas/OneOfPet"}, {"kind": "parrot"}, True),
        ({"$ref": "#/components/schemas/AnyPet"}, {"kind": "Cat"}, False),
        (
            {"type": "array", "items": {"anyOf": _KIND_BRANCHES, "discriminator": _KIND_MAPPING}},
            [{"kind": "parrot"}],
            True,
        ),
        (
            {"type": "array", "items": {"anyOf": _KIND_BRANCHES, "discriminator": _KIND_MAPPING}},
            [{"kind": "cat"}],
            False,
        ),
        (
            {"type": "object", "properties": {"pet": {"$ref": "#/components/schemas/OneOfPet"}}},
            {"pet": {"kind": "parrot"}},
            True,
        ),
        (
            {"type": "object", "properties": {"pet": {"$ref": "#/components/schemas/OneOfPet"}}},
            {"pet": {"kind": "Dog"}},
            False,
        ),
        (
            {"$ref": "#/components/schemas/Tree"},
            {"pets": [{"kind": "Cat"}], "children": [{"pets": [{"kind": "parrot"}]}]},
            True,
        ),
        (
            {"$ref": "#/components/schemas/Tree"},
            {"pets": [{"kind": "Cat"}], "children": [{"pets": [{"kind": "Dog"}]}]},
            False,
        ),
    ],
    ids=[
        "ref-any-of-invalid",
        "ref-one-of-invalid",
        "ref-component-name-valid",
        "array-items-invalid",
        "array-items-mapping-valid",
        "property-invalid",
        "property-valid",
        "recursive-invalid",
        "recursive-valid",
    ],
)
def test_response_schema_conformance_discriminator_nested(
    ctx, response_factory, version, response_schema, body, should_fail
):
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {"responses": {"200": ctx.openapi.response(response_schema)}},
        version=version,
        components={
            "schemas": {
                "Cat": {"type": "object", "properties": {"kind": {"type": "string"}}},
                "Dog": {"type": "object", "properties": {"kind": {"type": "string"}}, "required": ["barks"]},
                "AnyPet": {"anyOf": _KIND_BRANCHES, "discriminator": {"propertyName": "kind"}},
                "OneOfPet": {"oneOf": _KIND_BRANCHES, "discriminator": {"propertyName": "kind"}},
                "Tree": {
                    "type": "object",
                    "properties": {
                        "pets": {"type": "array", "items": {"$ref": "#/components/schemas/AnyPet"}},
                        "children": {"type": "array", "items": {"$ref": "#/components/schemas/Tree"}},
                    },
                },
            }
        },
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(content=json.dumps(body).encode()), True)

    if should_fail:
        with pytest.raises(Failure) as exc_info:
            response_schema_conformance(_CHECK_CTX, response, case)
        assert exc_info.value.title == "Unknown discriminator value"
    else:
        assert response_schema_conformance(_CHECK_CTX, response, case) is None


def test_response_schema_conformance_discriminator_walk_handles_shared_recursive_data(ctx):
    # YAML anchors can make a parsed response body share and nest the same object.
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "object",
                        "properties": {
                            "first": {"$ref": "#/components/schemas/Node"},
                            "second": {"$ref": "#/components/schemas/Node"},
                        },
                    }
                )
            }
        },
        version="3.1.0",
        components={
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"},
                        "passthrough": True,
                    },
                    "discriminator": {"propertyName": "kind", "mapping": {"node": "#/components/schemas/Node"}},
                }
            }
        },
    )
    definition = operation.responses.find_by_status_code(200)
    assert definition is not None
    resolved = definition.get_schema("application/json")
    assert resolved.has_discriminator is True
    shared = {"kind": "node", "passthrough": 1}
    shared["child"] = shared

    assert _check_discriminator(operation, {"first": shared, "second": shared}, resolved) is None


@pytest.mark.parametrize("array_schema", [{}, {"items": True}, {"items": []}], ids=["absent", "boolean", "list"])
def test_response_schema_conformance_discriminator_walk_ignores_non_object_items(ctx, array_schema):
    operation = ctx.openapi.load_operation(
        "GET /pets",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "object",
                        "properties": {
                            "values": {"type": "array", **array_schema},
                            "pet": {
                                "type": "object",
                                "discriminator": {
                                    "propertyName": "kind",
                                    "mapping": {"cat": "#/components/schemas/Cat"},
                                },
                            },
                        },
                    }
                )
            }
        },
        version="3.1.0",
        components={"schemas": {"Cat": {"type": "object"}}},
    )
    definition = operation.responses.find_by_status_code(200)
    assert definition is not None

    assert (
        _check_discriminator(
            operation,
            {"values": [{}], "pet": {"kind": "cat"}},
            definition.get_schema("application/json"),
        )
        is None
    )


def test_response_schema_conformance_keeps_large_instance_when_truncation_is_disabled(ctx, response_factory):
    value = "x" * 200
    operation = ctx.openapi.load_operation(
        "GET /value",
        {"responses": {"200": ctx.openapi.response({"type": "string", "maxLength": 1})}},
        config=SchemathesisConfig.from_dict({"output": {"truncation": {"enabled": False}}}),
    )
    response = Response.from_requests(response_factory.requests(content=json.dumps(value).encode()), True)

    with pytest.raises(JsonSchemaError) as exc_info:
        response_schema_conformance(_CHECK_CTX, response, operation.Case())
    assert exc_info.value.validation_message == f'"{value}" is longer than 1 character'


def test_response_schema_conformance_discriminator_with_file_branches(ctx, tmp_path, response_factory):
    pet = json.dumps({"type": "object", "properties": {"petType": {"type": "string"}}})
    (tmp_path / "cat.json").write_text(pet)
    (tmp_path / "bird.json").write_text(pet)
    schema_path = tmp_path / "openapi.json"
    schema_path.write_text(
        json.dumps(
            {
                "openapi": "3.0.2",
                "info": {"title": "Test", "version": "1"},
                "paths": {
                    "/pets": {
                        "get": {
                            "responses": {
                                "200": ctx.openapi.response(
                                    {
                                        "anyOf": [
                                            {"$ref": "cat.json"},
                                            {"$ref": "bird.json#"},
                                            {"$ref": "#/components/schemas/Dog"},
                                        ],
                                        "discriminator": {"propertyName": "petType"},
                                    }
                                )
                            }
                        }
                    }
                },
                "components": {"schemas": {"Dog": {"type": "object", "properties": {"petType": {"type": "string"}}}}},
            }
        )
    )
    operation = schemathesis.openapi.from_path(str(schema_path))["/pets"]["GET"]
    response = Response.from_requests(response_factory.requests(content=b'{"petType": "Dog"}'), True)
    assert operation.validate_response(response) is None


_USER_PROFILE_SCHEMA = {
    "/users": {
        "post": {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": {"type": "object", "properties": {"name": {"type": "string"}}}}
                },
            },
            "responses": {
                "201": {"content": {"application/json": {"schema": {"type": "object"}}}},
            },
        },
    },
    "/users/{userId}": {
        "delete": {
            "parameters": [{"name": "userId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"204": {"description": "Deleted"}, "500": {"description": "Server error"}},
        },
    },
    "/users/{userId}/profile": {
        "get": {
            "parameters": [{"name": "userId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"content": {"application/json": {"schema": {"type": "object"}}}}},
        },
    },
}


def _build_user_profile_chain(ctx, response_factory, *, delete_status: int, post_status: int = 201, get_headers=None):
    schema = ctx.openapi.load_schema(_USER_PROFILE_SCHEMA)
    post_operation = schema["/users"]["POST"]
    delete_operation = schema["/users/{userId}"]["DELETE"]
    get_operation = schema["/users/{userId}/profile"]["GET"]

    post_case = post_operation.Case(body={"name": "alice"})
    delete_case = delete_operation.Case(path_parameters={"userId": "alice"})
    get_case = get_operation.Case(path_parameters={"userId": "alice"})

    post_response = Response.from_requests(response_factory.requests(status_code=post_status), True)
    delete_response = Response.from_requests(response_factory.requests(status_code=delete_status), True)
    get_response = Response.from_requests(response_factory.requests(status_code=200, headers=get_headers), True)

    recorder = ScenarioRecorder(label="use-after-free-test")
    recorder.record_case(parent_id=None, case=post_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=post_case.id, response=post_response)
    recorder.record_case(parent_id=post_case.id, case=delete_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=delete_case.id, response=delete_response)
    recorder.record_case(parent_id=delete_case.id, case=get_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=get_case.id, response=get_response)

    return check_context(recorder=recorder), get_case, get_response


@pytest.mark.parametrize(
    ("post_status", "delete_status"),
    [(201, 500), (201, 404), (500, 204)],
    ids=["server-crash", "not-found", "create-failed"],
)
def test_use_after_free_skips_when_create_or_delete_failed(ctx, response_factory, post_status, delete_status):
    # A failed POST created nothing, and a DELETE returning 5xx or 404 freed nothing, so a later 2xx read is fine.
    context, get_case, get_response = _build_user_profile_chain(
        ctx, response_factory, post_status=post_status, delete_status=delete_status
    )
    assert use_after_free(context, get_response, get_case) is None


def test_use_after_free_fires_when_delete_succeeded(ctx, response_factory):
    context, get_case, get_response = _build_user_profile_chain(ctx, response_factory, delete_status=204)
    with pytest.raises(UseAfterFree):
        use_after_free(context, get_response, get_case)


@pytest.mark.parametrize("post_status", [500, None], ids=["server-error", "no-response"])
def test_ensure_resource_availability_skips_when_create_failed(ctx, response_factory, post_status):
    schema = ctx.openapi.load_schema(_USER_PROFILE_SCHEMA)
    post_case = schema["/users"]["POST"].Case(body={"name": "alice"})
    get_case = schema["/users/{userId}/profile"]["GET"].Case(path_parameters={"userId": "alice"})
    get_response = Response.from_requests(response_factory.requests(status_code=404), True)

    recorder = ScenarioRecorder(label="resource-availability-test")
    recorder.record_case(parent_id=None, case=post_case, transition=None, is_transition_applied=False)
    if post_status is not None:
        post_response = Response.from_requests(response_factory.requests(status_code=post_status), True)
        recorder.record_response(case_id=post_case.id, response=post_response)
    recorder.record_case(parent_id=post_case.id, case=get_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=get_case.id, response=get_response)

    assert ensure_resource_availability(check_context(recorder=recorder), get_response, get_case) is None


@pytest.mark.parametrize(
    ("headers", "hint"),
    [
        ({"Age": "75430"}, "\n\nThe response came from a cache (`Age: 75430`) and may be stale"),
        ({"X-Cache": "MISS, HIT"}, "\n\nThe response came from a cache (`X-Cache: MISS, HIT`) and may be stale"),
        ({"Age": "1"}, "\n\nThe response came from a cache (`Age: 1`) and may be stale"),
        ({"Age": "0", "X-Cache": "MISS"}, ""),
        ({"Age": "\u00b2"}, ""),
        (None, ""),
    ],
    ids=["age", "x-cache-hit", "one-second-age", "fresh", "non-ascii-digit-age", "no-cache-headers"],
)
def test_use_after_free_hints_at_cached_response(ctx, response_factory, headers, hint):
    context, get_case, get_response = _build_user_profile_chain(
        ctx, response_factory, delete_status=204, get_headers=headers
    )
    with pytest.raises(UseAfterFree) as exc_info:
        use_after_free(context, get_response, get_case)
    assert exc_info.value.message == (
        "The API did not return a `HTTP 404 Not Found` or `HTTP 410 Gone` response (got `HTTP 200 OK`) for a resource "
        f"that was previously deleted.\n\nThe resource was deleted with `DELETE /users/alice`{hint}"
    )


_NESTED_RESOURCE_SCHEMA = {
    "/foos": {
        "get": {"responses": {"200": {"description": "OK"}}},
    },
    "/foos/{fooId}/bars/{barId}": {
        "delete": {
            "parameters": [
                {"name": "fooId", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "barId", "in": "path", "required": True, "schema": {"type": "string"}},
            ],
            "responses": {"204": {"description": "Deleted"}},
        },
        "put": {
            "parameters": [
                {"name": "fooId", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "barId", "in": "path", "required": True, "schema": {"type": "string"}},
            ],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            "responses": {"201": {"description": "Created"}, "200": {"description": "Replaced"}},
        },
    },
}


def _record_steps(response_factory, *steps):
    recorder = ScenarioRecorder(label="use-after-free-test")
    for case, parent, status_code in steps:
        response = Response.from_requests(response_factory.requests(status_code=status_code), True)
        parent_id = parent.id if parent is not None else None
        recorder.record_case(parent_id=parent_id, case=case, transition=None, is_transition_applied=False)
        recorder.record_response(case_id=case.id, response=response)
    return check_context(recorder=recorder), response


@pytest.mark.parametrize("put_status", [201, 200], ids=["created", "replaced"])
def test_use_after_free_skips_recreation_via_put(ctx, response_factory, put_status):
    # PUT re-creates a resource at the target URI, so a success after DELETE is a re-creation, not a use-after-free.
    schema = ctx.openapi.load_schema(_NESTED_RESOURCE_SCHEMA)
    get_case = schema["/foos"]["GET"].Case()
    delete_case = schema["/foos/{fooId}/bars/{barId}"]["DELETE"].Case(path_parameters={"fooId": "1", "barId": "2"})
    put_case = schema["/foos/{fooId}/bars/{barId}"]["PUT"].Case(path_parameters={"fooId": "1", "barId": "2"}, body={})

    context, put_response = _record_steps(
        response_factory, (get_case, None, 200), (delete_case, get_case, 204), (put_case, delete_case, put_status)
    )

    assert use_after_free(context, put_response, put_case) is None


_RECREATION_SCHEMA = {
    **_USER_PROFILE_SCHEMA,
    "/users/{userId}": {
        **_USER_PROFILE_SCHEMA["/users/{userId}"],
        "put": {
            "parameters": [{"name": "userId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "Replaced"}},
        },
    },
    "/orders": {"post": {"responses": {"201": {"description": "Created"}}}},
}


@pytest.mark.parametrize(
    ("label", "path_parameters", "status_code", "order", "raises"),
    [
        ("POST /users", None, 201, ("other", "read"), False),
        ("POST /users", None, 200, ("other", "read"), False),
        ("PUT /users/{userId}", {"userId": "alice"}, 200, ("other", "read"), False),
        ("POST /users", None, 300, ("other", "read"), True),
        ("POST /users", None, 400, ("other", "read"), True),
        ("POST /users", None, None, ("other", "read"), True),
        ("POST /users", None, 201, ("read", "other"), True),
        ("DELETE /users/{userId}", {"userId": "alice"}, 204, ("other", "read"), True),
        ("POST /orders", None, 201, ("other", "read"), True),
    ],
    ids=[
        "created",
        "created-200",
        "replaced-at-own-path",
        "redirected",
        "creation-rejected",
        "no-response",
        "after-read",
        "delete",
        "unrelated-path",
    ],
)
def test_use_after_free_skips_resource_recreated_between_delete_and_read(
    ctx, response_factory, label, path_parameters, status_code, order, raises
):
    schema = ctx.openapi.load_schema(_RECREATION_SCHEMA)
    delete_case = schema["/users/{userId}"]["DELETE"].Case(path_parameters={"userId": "alice"})
    get_case = schema["/users/{userId}/profile"]["GET"].Case(path_parameters={"userId": "alice"})
    method, path = label.split(" ")
    other_case = schema[path][method].Case(path_parameters=path_parameters)
    get_response = Response.from_requests(response_factory.requests(status_code=200), True)

    recorder = ScenarioRecorder(label="use-after-free-recreation")
    post_case = schema["/users"]["POST"].Case(body={"name": "alice"})
    recorder.record_case(parent_id=None, case=post_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=post_case.id, response=response_factory.core(status_code=201))
    recorder.record_case(parent_id=post_case.id, case=delete_case, transition=None, is_transition_applied=False)
    recorder.record_response(case_id=delete_case.id, response=response_factory.core(status_code=204))
    other_response = response_factory.core(status_code=status_code) if status_code is not None else None
    steps = {"other": (None, other_case, other_response), "read": (delete_case.id, get_case, get_response)}
    for parent_id, case, response in (steps[name] for name in order):
        recorder.record_case(parent_id=parent_id, case=case, transition=None, is_transition_applied=False)
        if response is not None:
            recorder.record_response(case_id=case.id, response=response)

    if raises:
        with pytest.raises(UseAfterFree):
            use_after_free(check_context(recorder=recorder), get_response, get_case)
    else:
        assert use_after_free(check_context(recorder=recorder), get_response, get_case) is None


@pytest.mark.parametrize(
    ("path", "path_parameters", "status_code", "should_raise"),
    [
        ("/items/{item_id}", {"item_id": "42"}, 404, False),
        ("/items/{item_id}", {"item_id": "42"}, 410, False),
        ("/items/{item_id}", {"item_id": "42"}, 200, True),
        ("/items", None, 404, True),
    ],
)
def test_unsupported_method_missing_resource_on_templated_path(
    ctx, response_factory, path, path_parameters, status_code, should_raise
):
    # A generated path parameter rarely points at an existing resource, so routing 404s before method dispatch.
    parameters = [ctx.openapi.parameter("path", "item_id", {"type": "string"})] if path_parameters else []
    schema = ctx.openapi.load_schema({path: {"get": {"parameters": parameters}}})
    operation = schema[path]["GET"]
    case = operation.Case(
        path_parameters=path_parameters,
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.COVERAGE,
                data=CoveragePhaseData(
                    scenario=CoverageScenario.UNSPECIFIED_HTTP_METHOD,
                    description="Unspecified HTTP method: POST",
                    location=None,
                    parameter=None,
                    parameter_location=None,
                ),
            ),
        ),
    )
    context = check_context()
    response = response_factory.requests(status_code=status_code)
    if should_raise:
        with pytest.raises(Failure):
            unsupported_method(context, response, case)
    else:
        assert unsupported_method(context, response, case) is None


@pytest.mark.parametrize(
    "scenario", [CoverageScenario.MALFORMED_CONTENT_TYPE, CoverageScenario.UNSUPPORTED_CONTENT_TYPE]
)
def test_content_type_probes_skip_response_conformance(ctx, response_factory, scenario):
    operation = ctx.openapi.load_operation(
        "GET /items", {"responses": {"200": {"description": "OK", "content": {"application/json": {}}}}}
    )
    case = operation.Case(
        headers={"Content-Type": "multipart/form-data"},
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo.coverage(scenario=scenario, description="Content-Type probe"),
        ),
    )

    assert (
        content_type_conformance(check_context(), response_factory.requests(status_code=200, content_type=None), case)
        is True
    )


@pytest.mark.parametrize(
    ("pinned", "should_raise"),
    [(True, True), (False, False)],
    ids=["pinned", "generated"],
)
def test_unsupported_method_404_on_pinned_templated_path(ctx, response_factory, pinned, should_raise):
    # A pinned path parameter names a resource the user vouched for, so 404 is a finding rather than a miss.
    operation = ctx.openapi.load_operation(
        "GET /items/{item_id}",
        {
            "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
        },
    )
    case = operation.Case(
        path_parameters={"item_id": "42"},
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.COVERAGE,
                data=CoveragePhaseData(
                    scenario=CoverageScenario.UNSPECIFIED_HTTP_METHOD,
                    description="Unspecified HTTP method: TRACE",
                    location=None,
                    parameter=None,
                    parameter_location=None,
                ),
            ),
        ),
    )
    override = (
        Override(query={}, headers={}, cookies={}, path_parameters={"item_id": "42"}, body={}) if pinned else None
    )
    context = check_context(override=override)
    response = response_factory.requests(status_code=404, method="TRACE")
    if should_raise:
        with pytest.raises(UnsupportedMethodResponse, match=re.escape("Unsupported method TRACE returned 404")):
            unsupported_method(context, response, case)
    else:
        assert unsupported_method(context, response, case) is None


@pytest.mark.parametrize(
    ("pinned", "status_code", "should_raise"),
    [(True, 404, True), (False, 404, False), (False, 410, False)],
    ids=["pinned", "generated", "generated-gone"],
)
def test_missing_required_header_missing_resource_on_templated_path(
    ctx, response_factory, pinned, status_code, should_raise
):
    # A drawn identifier rarely exists, so the server can reject it before it ever looks at headers.
    operation = ctx.openapi.load_operation(
        "DELETE /items/{item_id}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "item_id", {"type": "string"}),
                ctx.openapi.parameter("header", "X-Token", {"type": "string"}),
            ],
            "responses": {"204": {"description": "Deleted"}},
        },
    )
    case = operation.Case(
        path_parameters={"item_id": "42"},
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.COVERAGE,
                data=CoveragePhaseData(
                    scenario=CoverageScenario.MISSING_PARAMETER,
                    description="Missing `X-Token` at header",
                    location=None,
                    parameter="X-Token",
                    parameter_location=ParameterLocation.HEADER,
                ),
            ),
        ),
    )
    override = (
        Override(query={}, headers={}, cookies={}, path_parameters={"item_id": "42"}, body={}) if pinned else None
    )
    context = check_context(override=override)
    response = response_factory.requests(status_code=status_code, method="DELETE")
    if should_raise:
        with pytest.raises(MissingHeaderNotRejected, match=re.escape("Got 404 when missing required 'X-Token' header")):
            missing_required_header(context, response, case)
    else:
        assert missing_required_header(context, response, case) is None


@pytest.mark.parametrize(
    ("secured", "status_code", "expected_message"),
    [
        (True, 401, None),
        (True, 403, None),
        (False, 401, "Unsupported method TRACE returned 401"),
        (False, 403, "Unsupported method TRACE returned 403"),
        (True, 500, "Unsupported method TRACE returned 500"),
        (True, 405, "TRACE returned 405 without required `Allow` header"),
        (True, 429, None),
        (False, 429, None),
    ],
    ids=[
        "secured-401",
        "secured-403",
        "open-401",
        "open-403",
        "secured-non-auth-status",
        "secured-405-without-allow",
        "secured-429",
        "open-429",
    ],
)
def test_unsupported_method_auth_before_routing(ctx, response_factory, secured, status_code, expected_message):
    # Many frameworks authenticate and rate-limit before method dispatch, so 401/403/429 can precede 405.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            **({"security": [{"basicAuth": []}]} if secured else {}),
        },
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )
    case = operation.Case(
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo(
                name=TestPhase.COVERAGE,
                data=CoveragePhaseData(
                    scenario=CoverageScenario.UNSPECIFIED_HTTP_METHOD,
                    description="Unspecified HTTP method: TRACE",
                    location=None,
                    parameter=None,
                    parameter_location=None,
                ),
            ),
        ),
    )
    response = response_factory.requests(status_code=status_code, method="TRACE")
    if expected_message is None:
        assert unsupported_method(check_context(), response, case) is None
    else:
        with pytest.raises(UnsupportedMethodResponse, match=re.escape(expected_message)):
            unsupported_method(check_context(), response, case)


@pytest.mark.parametrize(
    ("sibling_methods", "status_code", "should_raise"),
    [(["get", "patch"], 422, False), (["get"], 422, True), (["get", "patch"], 200, True)],
    ids=["sibling-declares-method", "sibling-lacks-method", "sibling-declares-method-success"],
)
def test_unsupported_method_routed_to_templated_sibling_with_typed_parameter(
    ctx, response_factory, sibling_methods, status_code, should_raise
):
    # Routers that validate path parameters after routing send `PATCH /items/headers` to `PATCH /items/{uid}`.
    uid = ctx.openapi.parameter("path", "uid", {"type": "integer"})
    schema = ctx.openapi.load_schema(
        {
            "/items/headers": {"get": {}},
            "/items/{uid}": {method: {"parameters": [uid]} for method in sibling_methods},
        }
    )
    case = schema["/items/headers"]["GET"].Case(
        method="PATCH",
        _meta=CaseMetadata(
            generation=GenerationInfo(time=0.1, mode=GenerationMode.NEGATIVE),
            components={},
            phase=PhaseInfo.coverage(
                scenario=CoverageScenario.UNSPECIFIED_HTTP_METHOD, description="Unspecified HTTP method: PATCH"
            ),
        ),
    )
    response = response_factory.requests(status_code=status_code, method="PATCH")
    if should_raise:
        with pytest.raises(
            UnsupportedMethodResponse, match=re.escape(f"Unsupported method PATCH returned {status_code}")
        ):
            unsupported_method(check_context(), response, case)
    else:
        assert unsupported_method(check_context(), response, case) is None


def _token_endpoint_paths():
    return {
        "/token": {"post": {"responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}}}},
        "/items": {"post": {"responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}}}},
    }


@pytest.mark.parametrize(
    ("token_url", "path", "status_code", "should_raise"),
    [
        ("/token", "/token", 400, False),
        ("/token", "/token", 422, False),
        ("https://example.com/token", "/token", 400, False),
        ("token", "/token", 400, False),
        ("/token", "/items", 400, True),
        ("/token", "/token", 405, True),
        ("/other", "/token", 400, True),
    ],
    ids=[
        "token-endpoint-400",
        "token-endpoint-422",
        "absolute-token-url",
        "relative-token-url-without-slash",
        "other-operation-still-fails",
        "unrelated-status-still-fails",
        "token-url-elsewhere",
    ],
)
def test_positive_data_acceptance_token_endpoint(ctx, response_factory, token_url, path, status_code, should_raise):
    schema = ctx.openapi.load_schema(
        _token_endpoint_paths(),
        components={
            "securitySchemes": {
                "oauth2": {"type": "oauth2", "flows": {"password": {"tokenUrl": token_url, "scopes": {}}}}
            }
        },
    )
    case = schema[path]["POST"].Case(_meta=build_metadata())
    response = response_factory.requests(status_code=status_code)

    if should_raise:
        with pytest.raises(Failure):
            positive_data_acceptance(check_context(), response, case)
    else:
        assert positive_data_acceptance(check_context(), response, case) is None


@pytest.mark.parametrize(
    "components",
    [
        {},
        {"securitySchemes": {"oauth2": {"type": "oauth2", "flows": {"password": {"tokenUrl": "", "scopes": {}}}}}},
    ],
    ids=["no-schemes", "after-empty-token-url"],
)
def test_positive_data_acceptance_configured_dynamic_auth_path(ctx, response_factory, components):
    schema = ctx.openapi.load_schema(_token_endpoint_paths(), components=components)
    schema.config.auth.dynamic.schemes["oauth2"] = DynamicTokenAuthConfig(
        path="/token", extract_from="body", extract_selector="/access_token"
    )
    response = response_factory.requests(status_code=400)

    granting = schema["/token"]["POST"].Case(_meta=build_metadata())
    assert positive_data_acceptance(check_context(), response, granting) is None

    other = schema["/items"]["POST"].Case(_meta=build_metadata())
    with pytest.raises(Failure):
        positive_data_acceptance(check_context(), response, other)


def test_positive_data_acceptance_token_url_includes_base_path(ctx, response_factory):
    # Swagger 2.0 states the token URL with `basePath`, which operation paths do not include.
    operation = ctx.openapi.load_operation(
        "POST /token",
        version="2.0",
        basePath="/api/v1",
        securityDefinitions={
            "oauth2": {"type": "oauth2", "flow": "password", "tokenUrl": "/api/v1/token", "scopes": {}}
        },
    )
    case = operation.Case(_meta=build_metadata())
    assert positive_data_acceptance(check_context(), response_factory.requests(status_code=400), case) is None


def test_positive_data_acceptance_empty_token_path_does_not_match_root(ctx, response_factory):
    schema = ctx.openapi.load_schema({"/": {"post": {}}})
    schema.config.auth.dynamic.schemes["oauth2"] = DynamicTokenAuthConfig(extract_from="body")
    case = schema["/"]["POST"].Case(_meta=build_metadata())
    with pytest.raises(Failure):
        positive_data_acceptance(check_context(), response_factory.requests(status_code=400), case)


ALLOW_SCHEMA_PATHS = {
    "/items": {
        "parameters": [{"name": "trace_id", "in": "header", "schema": {"type": "string"}}],
        "get": {"responses": {"200": {"description": "OK"}}},
        "post": {"responses": {"201": {"description": "Created"}}},
    }
}


@pytest.mark.parametrize(
    ("headers", "method", "expected"),
    [
        ({"Allow": "GET, POST, HEAD, OPTIONS"}, "OPTIONS", None),
        ({"Allow": "get,post"}, "OPTIONS", None),
        ({"Allow": "GET ,   POST"}, "OPTIONS", None),
        (
            {"Allow": "GET, HEAD, OPTIONS"},
            "OPTIONS",
            "`Allow: GET, HEAD, OPTIONS` does not match the schema. Missing documented methods: POST",
        ),
        (
            {"Allow": "GET, POST, DELETE"},
            "OPTIONS",
            "`Allow: GET, POST, DELETE` does not match the schema. Undocumented methods advertised: DELETE",
        ),
        (
            {"Allow": "GET, DELETE"},
            "OPTIONS",
            "Missing documented methods: POST. Undocumented methods advertised: DELETE",
        ),
        ({}, "OPTIONS", None),
        ({"Allow": ""}, "OPTIONS", None),
        ({"Allow": "GET"}, "GET", None),
    ],
    ids=[
        "match",
        "case-insensitive",
        "whitespace",
        "missing-method",
        "undocumented-method",
        "both",
        "no-allow-header",
        "empty-allow-header",
        "not-an-options-request",
    ],
)
def test_allow_header_conformance(ctx, response_factory, headers, method, expected):
    schema = ctx.openapi.load_schema(ALLOW_SCHEMA_PATHS)
    case = schema["/items"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(headers=headers, method=method), verify=True)
    context = check_context()
    if expected is None:
        assert allow_header_conformance(context, response, case) is None
    else:
        with pytest.raises(AllowHeaderMismatch, match=re.escape(expected)):
            allow_header_conformance(context, response, case)


@pytest.mark.parametrize(
    ("allow", "expected"),
    [
        ("GET", None),
        ("GET, DELETE", "`Allow: GET, DELETE` does not match the schema. Undocumented methods advertised: DELETE\n"),
    ],
    ids=["missing-method", "undocumented-method"],
)
def test_allow_header_conformance_options_not_allowed(ctx, response_factory, allow, expected):
    # Routers that refuse `OPTIONS` list only the methods of the first route matching the path.
    case = ctx.openapi.load_schema(ALLOW_SCHEMA_PATHS)["/items"]["GET"].Case()
    response = Response.from_requests(
        response_factory.requests(headers={"Allow": allow}, method="OPTIONS", status_code=405), verify=True
    )
    if expected is None:
        assert allow_header_conformance(check_context(), response, case) is None
    else:
        with pytest.raises(AllowHeaderMismatch, match=re.escape(expected)):
            allow_header_conformance(check_context(), response, case)


@pytest.mark.parametrize(
    ("allow", "expected"),
    [
        ("GET, COPY", None),
        ("GET, COPY, PURGE", None),
        ("GET", "`Allow: GET` does not match the schema. Missing documented methods: COPY"),
    ],
    ids=["match", "templated-sibling", "missing-additional-method"],
)
def test_allow_header_conformance_additional_operations(ctx, response_factory, allow, expected):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {},
                "additionalOperations": {"COPY": {"responses": {"201": {"description": "Copied"}}}},
            },
            "/{collection}": {
                "parameters": [ctx.openapi.parameter("path", "collection", {"type": "string"})],
                "additionalOperations": {"PURGE": {"responses": {"204": {"description": "Purged"}}}},
            },
        },
        version="3.2.0",
    )
    case = schema["/items"]["GET"].Case()
    response = Response.from_requests(
        response_factory.requests(headers={"Allow": allow}, method="OPTIONS"), verify=True
    )
    if expected is None:
        assert allow_header_conformance(check_context(), response, case) is None
    else:
        with pytest.raises(AllowHeaderMismatch, match=re.escape(expected)):
            allow_header_conformance(check_context(), response, case)


def test_allow_header_conformance_repeated_header(ctx, response_factory):
    raw = response_factory.requests(method="OPTIONS")
    raw.raw.headers.add("Allow", "GET")
    raw.raw.headers.add("Allow", "POST")
    case = ctx.openapi.load_schema(ALLOW_SCHEMA_PATHS)["/items"]["GET"].Case()
    assert allow_header_conformance(check_context(), Response.from_requests(raw, verify=True), case) is None


@pytest.mark.parametrize("allow", ["DELETE, OPTIONS, POST", "OPTIONS, POST"], ids=["with-sibling", "own-only"])
def test_allow_header_conformance_templated_sibling_path(ctx, response_factory, allow):
    # Routers may also advertise methods of a path template that matches the requested URL.
    schema = ctx.openapi.load_schema(
        {
            "/items/import": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/items/{slug}": {
                "parameters": [ctx.openapi.parameter("path", "slug", {"type": "string"})],
                "delete": {"responses": {"204": {"description": "Deleted"}}},
            },
        }
    )
    case = schema["/items/import"]["POST"].Case()
    response = Response.from_requests(
        response_factory.requests(headers={"Allow": allow}, method="OPTIONS"), verify=True
    )
    assert allow_header_conformance(check_context(), response, case) is None


def _negative_case(operation, location, parameter, mutation=None, phase=TestPhase.FUZZING, **kwargs):
    return operation.Case(
        _meta=build_metadata(
            generation_modes=[GenerationMode.NEGATIVE],
            parameter=parameter,
            parameter_location=location,
            mutations=(mutation,) if mutation else (),
            description="Invalid component",
            phase=phase,
            **{location.container_name: GenerationMode.NEGATIVE},
        ),
        **kwargs,
    )


PAGE_SIZE = {"type": "integer", "minimum": 1, "maximum": 100}


@pytest.mark.parametrize(
    ("location", "parameter_schema", "value", "type_mutation", "reported"),
    [
        # Repeated keys let frameworks such as Django pick the valid `1` (GH-3697).
        pytest.param(
            ParameterLocation.QUERY, PAGE_SIZE, [True, 1], True, False, id="multi_element_array_with_valid_element"
        ),
        pytest.param(
            ParameterLocation.QUERY, {"type": "integer"}, 8.45e43, True, True, id="whole_number_with_exponent"
        ),
        # `"44"` reaches the wire as `44`, which Django parses as an integer (GH-3931).
        pytest.param(
            ParameterLocation.QUERY,
            PAGE_SIZE,
            [-1.2097890770124232e65, {"a": None}, [[-8.080921524865554e-19], "x"], [], "44"],
            True,
            False,
            id="multi_element_array_string_numeric_element",
        ),
        # Objects are sent as JSON text, which is no integer.
        pytest.param(
            ParameterLocation.QUERY,
            {"type": "integer"},
            {"5": "x"},
            True,
            True,
            id="query_object_mutation_with_numeric_key",
        ),
        # A string `"7"` sends the same URL as the integer `7`.
        pytest.param(
            ParameterLocation.PATH, {"type": "integer"}, "7", True, False, id="path_numeric_string_for_integer"
        ),
        # Encoded `+1` decodes back to an integer-like value accepted by many servers.
        pytest.param(
            ParameterLocation.PATH, {"type": "integer"}, "%2B1", True, False, id="path_string_numeric_serialization"
        ),
        # Already-encoded path values are checked by the string they hold.
        pytest.param(
            ParameterLocation.PATH,
            {"type": "string", "minLength": 1},
            EncodedPath("abc"),
            True,
            False,
            id="encoded_path_value",
        ),
        pytest.param(
            ParameterLocation.PATH,
            {"type": "string", "minLength": 2},
            "ab",
            False,
            False,
            id="negative_path_value_that_matches_schema",
        ),
        pytest.param(
            ParameterLocation.PATH, {"type": "number"}, "abc", True, True, id="path_non_numeric_string_for_number"
        ),
    ],
)
@pytest.mark.parametrize("phase", [TestPhase.FUZZING, TestPhase.STATEFUL], ids=["fuzzing", "stateful"])
def test_negative_data_rejection_single_parameter(
    ctx, response_factory, location, parameter_schema, value, type_mutation, reported, phase
):
    path = "/items/{value}" if location == ParameterLocation.PATH else "/items"
    parameter = ctx.openapi.parameter(
        location.value, "value", parameter_schema, required=location == ParameterLocation.PATH
    )
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]})
    mutation = (
        _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="value", location=location) if type_mutation else None
    )
    case = _negative_case(
        operation, location, "value", mutation, phase=phase, **{location.container_name: {"value": value}}
    )
    response = response_factory.requests(status_code=200)
    _assert_rejection(case, response, reported=reported)


# Validity can't be decided when the validator rejects the schema itself, so nothing is reported.
@pytest.mark.parametrize(
    ("location", "parameter_schema", "value", "mutation"),
    [
        pytest.param(
            ParameterLocation.QUERY,
            # A literal in Python regex, but an invalid ECMA 262 pattern
            {"type": "string", "pattern": "{,3}"},
            ["a", "b"],
            None,
            id="query-array-invalid-pattern",
        ),
        pytest.param(
            ParameterLocation.PATH,
            {"type": "array", "items": {"type": "string", "pattern": "{,3}"}},
            "a,b",
            None,
            id="path-array-invalid-pattern",
        ),
        pytest.param(
            ParameterLocation.PATH,
            {"type": "array", "items": {"type": "integer", "multipleOf": 0}},
            "a,b",
            None,
            id="path-array-zero-multiple-of",
        ),
        pytest.param(
            ParameterLocation.HEADER,
            {"type": "object", "properties": {"a": {"type": "integer", "multipleOf": 0}}},
            "a,x",
            OperatorKind.CHANGE_TYPE,
            id="header-object-zero-multiple-of",
        ),
        pytest.param(
            ParameterLocation.PATH,
            {"type": "integer", "multipleOf": 0},
            "abc",
            OperatorKind.CHANGE_TYPE,
            id="path-type-mutation-zero-multiple-of",
        ),
        pytest.param(
            ParameterLocation.QUERY,
            {"type": "integer", "multipleOf": 0},
            "abc",
            None,
            id="query-zero-multiple-of",
        ),
    ],
)
def test_negative_data_rejection_skips_schemas_rejected_by_validator(
    ctx, response_factory, location, parameter_schema, value, mutation
):
    parameters = [ctx.openapi.parameter(location.value, "key", parameter_schema)]
    if location != ParameterLocation.PATH:
        parameters.append(ctx.openapi.parameter("path", "key", {"type": "string"}))
    operation = ctx.openapi.load_operation("GET /items/{key}", {"parameters": parameters})
    case = _negative_case(
        operation,
        location,
        "key",
        _mutation(mutation, ("type",), parameter="key", location=location) if mutation else None,
        **{location.container_name: {"key": value}},
    )
    assert negative_data_rejection(check_context(), response_factory.requests(status_code=200), case) is None


@pytest.mark.parametrize("query_value", ["abc", ["abc"]], ids=["scalar", "array"])
def test_negative_data_rejection_reports_header_beside_query_rejected_by_validator(ctx, response_factory, query_value):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("query", "q", {"type": "integer", "multipleOf": 0}),
                ctx.openapi.parameter("header", "X-Id", {"type": "integer"}),
            ],
        },
    )
    case = operation.Case(
        _meta=build_metadata(
            query=GenerationMode.NEGATIVE,
            headers=GenerationMode.NEGATIVE,
            generation_modes=[GenerationMode.NEGATIVE],
            description="Invalid component",
            mutations=(
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="q"),
                _mutation(OperatorKind.CHANGE_TYPE, ("type",), parameter="X-Id", location=ParameterLocation.HEADER),
            ),
        ),
        query={"q": query_value},
        headers={"X-Id": "abc"},
    )
    with pytest.raises(AcceptedNegativeData):
        negative_data_rejection(check_context(), response_factory.requests(status_code=200), case)


_NAME_PROPERTY = {"type": "object", "properties": {"name": {"type": "string"}}}


@pytest.mark.parametrize(
    ("version", "content", "components", "body", "media_type", "hint"),
    [
        pytest.param(
            "3.0.2",
            {"application/xml": {"schema": {"type": "object"}}, "application/json": {"schema": _NAME_PROPERTY}},
            {},
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="matching-media-type-after-another",
        ),
        pytest.param(
            "3.0.2",
            {"application/json; charset=utf-8": {"schema": _NAME_PROPERTY}},
            {},
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="declared-with-parameters",
        ),
        pytest.param(
            "3.1.0",
            {"application/json": {"schema": {"allOf": [True, _NAME_PROPERTY]}}},
            {},
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="boolean-branch",
        ),
        pytest.param(
            "3.0.2",
            {"application/json": {"schema": {**_NAME_PROPERTY, "additionalProperties": {"type": "string"}}}},
            {},
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="additional-properties-schema",
        ),
        pytest.param(
            "3.0.2",
            {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}},
            {
                "schemas": {
                    "Node": {
                        "allOf": [{"$ref": "#/components/schemas/Node"}],
                        "properties": {"name": {"type": "string"}},
                    }
                }
            },
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="recursive-ref",
        ),
        pytest.param(
            "3.0.2",
            {"application/json": {"schema": {"$ref": "#/components/schemas/Left0"}}},
            {"schemas": shared_branches("anyOf", _NAME_PROPERTY)},
            {"name": "x", "extra": "yes"},
            "application/json",
            _EXTRA_PROPERTY_HINT,
            id="shared-branches",
        ),
        pytest.param(
            "3.1.0",
            {"application/json": {"schema": True}},
            {},
            {"name": "x", "extra": "yes"},
            "application/json",
            "",
            id="boolean-schema",
        ),
        pytest.param(
            "3.0.2",
            {"application/json": {"schema": _NAME_PROPERTY}},
            {},
            {"name": 1, "extra": "yes"},
            "application/json",
            "",
            id="declared-properties-invalid",
        ),
        pytest.param(
            "3.0.2",
            {"application/json": {"schema": _NAME_PROPERTY}},
            {},
            {"name": "x", "extra": "yes"},
            "application/x-other",
            "",
            id="undeclared-media-type",
        ),
    ],
)
def test_positive_data_acceptance_additional_properties_hint(
    ctx, response_factory, version, content, components, body, media_type, hint
):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "requestBody": {"required": True, "content": content},
        },
        version=version,
        components=components,
    )
    case = operation.Case(body=body, media_type=media_type, _meta=build_metadata())
    with pytest.raises(RejectedPositiveData) as exc:
        positive_data_acceptance(check_context(), _opaque_rejection(response_factory), case)
    assert (
        exc.value.message
        == f"Valid data should have been accepted\nExpected: 2xx, 3xx, 401, 403, 404, 409, 410, 429, 5xx{hint}"
    )


def test_additional_properties_hint_ignores_blame_on_query_parameter(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None)],
            "requestBody": ctx.openapi.request_body(_NAME_PROPERTY),
        },
    )
    case = operation.Case(
        body={"name": "value", "extra": "yes"},
        query={"limit": 5},
        media_type="application/json",
        _meta=build_metadata(),
    )
    error_body = {"detail": [{"type": "missing", "loc": ["query", "limit"], "msg": "Field required"}]}
    response = Response.from_requests(
        response_factory.requests(status_code=400, content=json.dumps(error_body).encode()), verify=True
    )
    with pytest.raises(RejectedPositiveData) as exc:
        positive_data_acceptance(check_context(), response, case)
    assert exc.value.message == (
        f"Valid data should have been accepted\nExpected: 2xx, 3xx, 401, 403, 404, 409, 410, 429, 5xx{_EXTRA_PROPERTY_HINT}"
    )


@pytest.mark.parametrize(
    ("schema", "media_type", "body", "reported"),
    [
        ({"type": "array", "items": {"type": "integer"}}, "multipart/form-data", [], False),
        ({"type": "array", "items": {"type": "integer"}}, "multipart/form-data", [1], False),
        ({"type": "integer"}, "multipart/form-data", 1, False),
        ({"type": "object", "properties": {"id": {"type": "integer"}}}, "multipart/form-data", {"id": 1}, True),
        ({"type": "string", "format": "binary"}, "multipart/form-data", b"--B--\r\n", True),
        ({"type": "array", "items": {"type": "integer"}}, "application/json", [1], True),
        ({"type": "array", "items": {"type": "integer"}}, "multipart/mixed", [1], True),
        ({"type": "array", "items": {"type": "string"}}, URLENCODED, [("", "arbitrary-value")], False),
        ({"type": "integer"}, URLENCODED, 1, False),
        ({"type": "object", "properties": {"id": {"type": "integer"}}}, URLENCODED, {"id": 1}, True),
        ({"type": "string"}, URLENCODED, "id=1", True),
    ],
    ids=[
        "empty-array",
        "array",
        "scalar",
        "object",
        "raw-payload",
        "json",
        "unnamed-parts",
        "urlencoded-array",
        "urlencoded-scalar",
        "urlencoded-object",
        "urlencoded-raw-payload",
    ],
)
def test_positive_data_acceptance_skips_non_object_form_body(ctx, response_factory, schema, media_type, body, reported):
    operation = ctx.openapi.load_operation(
        "DELETE /bulk",
        {
            "requestBody": ctx.openapi.request_body(schema, media_type=media_type),
        },
    )
    case = operation.Case(body=body, media_type=media_type, _meta=build_metadata())
    response = _opaque_rejection(response_factory)
    if reported:
        with pytest.raises(RejectedPositiveData):
            positive_data_acceptance(check_context(), response, case)
    else:
        assert positive_data_acceptance(check_context(), response, case) is None


SHORT_STRING_ITEMS = {"type": "array", "items": {"type": "string", "maxLength": 4}, "maxItems": 3}
JSON_STRING_PAIR = {"application/json": {"schema": {"type": "array", "items": {"type": "string"}, "maxItems": 2}}}


@pytest.mark.parametrize(
    ("version", "definition", "value", "reported"),
    [
        ("3.0.2", {"in": "query", "explode": False}, "a,b,c", False),
        ("3.0.2", {"in": "query", "style": "pipeDelimited", "explode": False}, "a|b|c", False),
        ("3.0.2", {"in": "query", "style": "spaceDelimited", "explode": False}, "a b c", False),
        ("3.0.2", {"in": "path", "required": True}, "a,b,c", False),
        ("3.0.2", {"in": "header"}, "a,b,c", False),
        ("3.0.2", {"in": "cookie"}, "a,b,c", False),
        ("3.2.0", {"in": "cookie", "style": "cookie"}, "a,b; ids=c", True),
        ("3.0.2", {"in": "cookie", "schema": SHORT_STRING_ITEMS}, "00,00", False),
        ("3.0.2", {"in": "cookie", "schema": SHORT_STRING_ITEMS, "style": "form", "explode": True}, "00,00", False),
        ("3.0.2", {"in": "cookie", "schema": {"type": "array", "items": {"type": "integer"}}}, "1,2", False),
        ("3.0.2", {"in": "cookie", "schema": {"type": "array", "items": {"enum": ["a", "b"]}}}, "a,b", False),
        ("3.0.2", {"in": "cookie", "schema": {"type": "array", "minItems": 2}}, "a,b", False),
        ("3.0.2", {"in": "cookie", "schema": SHORT_STRING_ITEMS}, "a,b", True),
        ("3.0.2", {"in": "cookie", "schema": SHORT_STRING_ITEMS}, "00", True),
        ("3.0.2", {"in": "cookie", "schema": {"type": "array", "items": {"type": "integer"}}}, "1", True),
        ("3.0.2", {"in": "cookie", "schema": SHORT_STRING_ITEMS, "explode": False}, "00,00", True),
        ("3.2.0", {"in": "cookie", "schema": SHORT_STRING_ITEMS, "style": "cookie"}, "00; ids=00", True),
        ("3.2.0", {"in": "cookie", "schema": SHORT_STRING_ITEMS, "style": "cookie", "explode": False}, "00,00", True),
        ("3.0.2", {"in": "header", "schema": SHORT_STRING_ITEMS, "explode": True}, "00,00", True),
        ("3.0.2", {"in": "header", "content": JSON_STRING_PAIR}, '["a,b", "c"]', True),
        ("3.0.2", {"in": "path", "required": True, "content": JSON_STRING_PAIR}, '["a,b", "c"]', True),
        ("3.0.2", {"in": "query", "explode": False}, "a,c", True),
        ("3.0.2", {"in": "query"}, "a,b,c", True),
        ("3.0.2", {"in": "query", "style": "pipeDelimited", "explode": False}, "a,b,c", True),
        ("3.0.2", {"in": "path", "required": True, "style": "matrix", "explode": True}, ";ids=a,b,c", True),
        (
            "3.0.2",
            {"in": "query", "explode": False, "schema": {"type": "array", "items": {"pattern": "["}}},
            "a,b,c",
            True,
        ),
        (
            "3.0.2",
            {"in": "query", "explode": False, "schema": {"type": "array", "items": {"multipleOf": 0}}},
            "a,b,c",
            True,
        ),
        ("3.0.2", {"in": "header", "schema": INTEGER_AND_STRING}, "1,a", True),
        ("3.0.2", {"in": "cookie", "explode": False, "schema": INTEGER_AND_STRING}, "1,a", True),
        ("3.0.2", {"in": "header", "schema": INTEGER_AND_STRING}, "1,a,b", False),
        ("3.1.0", {"in": "header", "schema": INTEGER_STRING_TUPLE}, "1,2", True),
        ("3.0.2", {"in": "header", "schema": INTEGER_STRING_TUPLE}, "a,1", False),
        (
            "3.0.2",
            {
                "in": "header",
                "schema": {
                    "type": "array",
                    "items": {"anyOf": [{"type": "integer"}, {"type": "string", "enum": ["a"]}]},
                },
            },
            "1,a",
            True,
        ),
        ("2.0", {"in": "query"}, "a,b,c", False),
        ("2.0", {"in": "query", "collectionFormat": "ssv"}, "a b c", False),
        ("2.0", {"in": "path", "required": True, "collectionFormat": "pipes"}, "a|b|c", False),
        ("2.0", {"in": "header", "collectionFormat": "tsv"}, "a\tb\tc", False),
        ("2.0", {"in": "header", "collectionFormat": "pipes"}, "a,b,c", True),
        ("2.0", {"in": "query", "collectionFormat": "multi"}, "a,b,c", True),
        ("2.0", {"in": "query", "collectionFormat": "pipes", "items": {"type": "array"}}, "a,b,c", True),
        ("2.0", {"in": "query", "items": {"type": "array"}}, "a,b,c", False),
    ],
    ids=[
        "query-form",
        "query-pipe",
        "query-space",
        "path-simple",
        "header",
        "cookie",
        "cookie-repeated",
        "cookie-one-long-item",
        "cookie-one-long-item-explicit-style",
        "cookie-one-item-not-integer",
        "cookie-one-item-outside-enum",
        "cookie-one-item-below-min-items",
        "cookie-one-item-fits",
        "cookie-single-item",
        "cookie-single-integer",
        "cookie-joined",
        "cookie-style-repeated",
        "cookie-style-joined",
        "header-exploded",
        "header-json",
        "path-json",
        "query-form-fits",
        "query-exploded",
        "query-pipe-commas-in-item",
        "path-matrix-exploded",
        "query-schema-without-validator",
        "query-zero-multiple-of",
        "header-items-by-position",
        "cookie-items-by-position",
        "header-too-many-items-by-position",
        "header-prefix-items",
        "header-prefix-items-wrong-order-in-openapi-30",
        "header-items-of-different-types",
        "swagger-query-csv",
        "swagger-query-ssv",
        "swagger-path-pipes",
        "swagger-header-tsv",
        "swagger-header-pipes-commas-in-item",
        "swagger-query-multi",
        "swagger-query-nested",
        "swagger-query-nested-same-separator",
    ],
)
def test_positive_data_acceptance_skips_array_misread_by_splitting(
    ctx, response_factory, version, definition, value, reported
):
    # A server reads `["a,b", "c"]`, sent as `a,b,c`, as three items, or as a single one in an exploded cookie.
    path = "/items/{ids}" if definition["in"] == "path" else "/items"
    schema = {"type": "array", "items": {"type": "string"}, "maxItems": 2}
    if version == "2.0":
        parameter = {"name": "ids", **schema, **definition}
    elif "content" in definition:
        parameter = {"name": "ids", **definition}
    else:
        parameter = {"name": "ids", "schema": schema, **definition}
    operation = ctx.openapi.load_operation(f"GET {path}", {"parameters": [parameter]}, version=version)
    container = {"query": "query", "path": "path_parameters", "header": "headers", "cookie": "cookies"}[
        definition["in"]
    ]
    case = operation.Case(**{container: {"ids": value}}, _meta=build_metadata())
    response = _opaque_rejection(response_factory)
    if reported:
        with pytest.raises(RejectedPositiveData):
            positive_data_acceptance(check_context(), response, case)
    else:
        assert positive_data_acceptance(check_context(), response, case) is None


@pytest.mark.parametrize(
    ("location", "schema", "value"),
    [
        ("path", {"type": "string", "maxLength": 10}, "abc"),
        ("header", {"type": "string", "maxLength": 10}, "abc"),
        ("path", {"type": "array", "items": {"type": "string"}, "maxItems": 3}, "a,b"),
        ("path", {"type": "array", "items": {"type": "boolean"}}, "1,0"),
    ],
    ids=["path-string", "header-string", "path-array", "path-boolean-array"],
)
def test_positive_data_acceptance_reports_rejection_for_referenced_parameter(
    ctx, response_factory, location, schema, value
):
    path = "/items/{id}" if location == "path" else "/items"
    operation = ctx.openapi.load_operation(
        f"GET {path}",
        {"parameters": [ctx.openapi.parameter(location, "id", {"$ref": "#/components/schemas/Id"})]},
        # An alias of another component stays a reference into the bundle.
        components={"schemas": {"Id": {"$ref": "#/components/schemas/Value"}, "Value": schema}},
    )
    container = "path_parameters" if location == "path" else "headers"
    case = operation.Case(**{container: {"id": value}}, _meta=build_metadata())
    with pytest.raises(RejectedPositiveData):
        positive_data_acceptance(check_context(), _opaque_rejection(response_factory), case)


# An implicit flow has no token endpoint, so no operation is a credential grant.
def test_positive_data_acceptance_reports_rejection_on_implicit_oauth_flow_operation(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "POST /token",
        components={
            "securitySchemes": {
                "oauth": {
                    "type": "oauth2",
                    "flows": {"implicit": {"authorizationUrl": "/token", "scopes": {}}},
                }
            }
        },
    )
    case = operation.Case(_meta=build_metadata())
    with pytest.raises(RejectedPositiveData):
        positive_data_acceptance(check_context(), _opaque_rejection(response_factory), case)


ITEM = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}


def response_validator(schema, label, status="200", media_type="application/json", validate_formats=True):
    response = schema.find_operation_by_label(label).responses.get(status)
    resolved = response.get_schema(media_type)
    return response.get_validator(resolved.media_type, validate_formats=validate_formats)


def json_ok(schema):
    return {"200": {"description": "OK", "content": {"application/json": {"schema": schema}}}}


def test_operations_sharing_a_response_schema_share_one_validator(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/a": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}},
            "/b": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}},
        },
        components={"schemas": {"Item": ITEM}},
    )

    assert response_validator(schema, "GET /a") is response_validator(schema, "GET /b")


def test_shared_response_reference_shares_one_validator(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/a": {"get": {"responses": {"200": {"$ref": "#/components/responses/Ok"}}}},
            "/b": {"get": {"responses": {"200": {"$ref": "#/components/responses/Ok"}}}},
        },
        components={
            "schemas": {"Item": ITEM},
            "responses": {"Ok": ctx.openapi.response({"$ref": "#/components/schemas/Item"})},
        },
    )

    assert response_validator(schema, "GET /a") is response_validator(schema, "GET /b")


def test_response_validator_survives_operation_rebuilds(ctx):
    schema = ctx.openapi.load_schema(
        {"/a": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}}},
        components={"schemas": {"Item": ITEM}},
    )

    first = response_validator(schema, "GET /a")
    # Each lookup builds a fresh operation; its response validator is not rebuilt with it.
    assert response_validator(schema, "GET /a") is first


def test_different_validate_formats_do_not_share_a_response_validator(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/a": {"get": {"responses": json_ok({"type": "string", "format": "date"})}},
            "/b": {"get": {"responses": json_ok({"type": "string", "format": "date"})}},
        }
    )

    strict = response_validator(schema, "GET /a", validate_formats=True)
    lenient = response_validator(schema, "GET /b", validate_formats=False)

    assert (strict.is_valid("not a date"), lenient.is_valid("not a date")) == (False, True)


def test_separately_loaded_schemas_do_not_share_response_validators(ctx):
    paths = {"/a": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}}}
    first = ctx.openapi.load_schema(paths, components={"schemas": {"Item": ITEM}})
    second = ctx.openapi.load_schema(paths, components={"schemas": {"Item": {"type": "string"}}})

    verdicts = (
        response_validator(first, "GET /a").is_valid({"id": 1}),
        response_validator(second, "GET /a").is_valid({"id": 1}),
    )

    assert verdicts == (True, False)


def test_same_response_schema_text_in_two_documents_does_not_share_a_validator(ctx):
    paths = {
        "/a": {"get": {"responses": {"200": {"$ref": "./first/responses.json#/Ok"}}}},
        "/b": {"get": {"responses": {"200": {"$ref": "./second/responses.json#/Ok"}}}},
    }
    schema_path = ctx.openapi.write_schema(paths)
    ok = ctx.openapi.response({"$ref": "#/Item"})
    ctx.makefile({"Ok": ok, "Item": ITEM}, filename="responses", parent="first")
    ctx.makefile({"Ok": ok, "Item": {"type": "string"}}, filename="responses", parent="second")
    schema = schemathesis.openapi.from_path(str(schema_path))

    verdicts = (
        response_validator(schema, "GET /a").is_valid({"id": 1}),
        response_validator(schema, "GET /b").is_valid({"id": 1}),
    )

    assert verdicts == (True, False)


def test_unresolvable_response_reference_is_reported_for_every_response(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/a": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Missing"})}},
            "/b": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Missing"})}},
        }
    )

    unresolvable = [
        schema.find_operation_by_label(label).responses.get("200").get_schema("application/json").unresolvable_reference
        for label in ("GET /a", "GET /b")
    ]

    assert unresolvable == ["#/components/schemas/Missing", "#/components/schemas/Missing"]


def test_validating_responses_leaves_the_shared_schema_unchanged(ctx, response_factory):
    schema = ctx.openapi.load_schema(
        {
            "/a": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}},
            "/b": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Item"})}},
        },
        components={"schemas": {"Item": ITEM}},
    )
    shared = schema.find_operation_by_label("GET /a").responses.get("200").get_schema("application/json").schema
    before = deepclone(shared)

    for label in ("GET /a", "GET /b"):
        case = schema.find_operation_by_label(label).Case()
        response = response_factory.requests(content=b'{"id": "not an integer"}')
        with pytest.raises(FailureGroup):
            case.validate_response(response)

    assert shared == before


def test_concurrent_first_use_builds_one_shared_response_validator(ctx):
    # Switching threads often makes the race between first users likely.
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    wide = {"type": "object", "properties": {f"field{i}": {"type": "string"} for i in range(2000)}}
    labels = [f"GET /op{i}" for i in range(16)]
    schema = ctx.openapi.load_schema(
        {f"/op{i}": {"get": {"responses": json_ok({"$ref": "#/components/schemas/Wide"})}} for i in range(16)},
        components={"schemas": {"Wide": wide}},
    )
    operations = [schema.find_operation_by_label(label) for label in labels]
    barrier = threading.Barrier(len(operations))
    validators = []

    def validate(operation):
        barrier.wait()
        response = operation.responses.get("200")
        resolved = response.get_schema("application/json")
        validators.append(response.get_validator(resolved.media_type))

    threads = [threading.Thread(target=validate, args=(operation,)) for operation in operations]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sys.setswitchinterval(previous)

    assert len({id(validator) for validator in validators}) == 1


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize("format", ["uuid", "duration"])
def test_draft4_response_rejects_invalid_supplemental_format(ctx, response_factory, version, format):
    schema = {"type": "string", "format": format}
    if version == "2.0":
        responses = {"200": {"description": "OK", "schema": schema}}
    else:
        responses = json_ok(schema)
    operation = ctx.openapi.load_operation(
        "GET /a", {"produces": ["application/json"], "responses": responses}, version=version
    )
    response = response_factory.requests(content=b'"nope"')

    with pytest.raises(FailureGroup, match=f'is not a "{format}"'):
        operation.Case().validate_response(response, checks=[response_schema_conformance])


def _oas3_definition(schema, *, status="default", description="text", media_type="application/json"):
    return {"responses": {status: {"description": description, "content": {media_type: {"schema": schema}}}}}


def _swagger_definition(schema, *, status="default", description="text"):
    return {"responses": {status: {"description": description, "schema": schema}}}


@pytest.fixture
def spec(request):
    param = getattr(request, "param", None)
    if param == "swagger":
        return request.getfixturevalue("swagger_20")
    if param == "openapi":
        return request.getfixturevalue("openapi_30")
    return request.getfixturevalue("swagger_20")


@pytest.fixture
def response(request, response_factory):
    return Response.from_requests(response_factory.requests(content_type=request.param), True)


@pytest.fixture
def case(ctx, request, spec) -> Case:
    if "swagger" in spec.raw_schema:
        data = {"produces": getattr(request, "param", ["application/json"])}
    else:
        data = {
            "responses": {
                "200": {
                    "content": {
                        # Open API 3 requires a media type, so an empty param falls back to `application/json`.
                        key: {"schema": {"type": "string"}}
                        for key in request.param or ["application/json"]
                    }
                }
            }
        }
    return make_case(ctx, spec, data)


@pytest.mark.parametrize("spec", ["swagger", "openapi"], indirect=["spec"])
@pytest.mark.parametrize(
    ("response", "case"),
    [
        ("application/json", []),
        ("application/json", ["application/json"]),
        ("application/json;charset=utf-8", ["application/json"]),
    ],
    indirect=["response", "case"],
)
def test_content_type_conformance_valid(spec, response, case):
    assert content_type_conformance(check_context(), response, case) is None


@pytest.mark.parametrize(
    "raw_schema",
    [
        {
            "swagger": "2.0",
            "info": {"title": "Sample API", "description": "API description in Markdown.", "version": "1.0.0"},
            "host": "api.example.com",
            "basePath": "/",
            "schemes": ["https"],
            "produces": ["application/xml"],
            "paths": {
                "/users": {
                    "get": {
                        "summary": "Returns a list of users.",
                        "description": "Optional extended description in Markdown.",
                        "produces": ["application/json"],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        },
        {
            "openapi": "3.0.2",
            "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
            "paths": {
                "/users": {
                    "get": {
                        "responses": {
                            "200": {
                                "description": "OK",
                                "content": {"application/json": {"schema": {"type": "object"}}},
                            }
                        },
                    }
                }
            },
        },
    ],
)
@pytest.mark.parametrize(("content_type", "is_error"), [("application/json", False), ("application/xml", True)])
def test_content_type_conformance_integration(ctx, response_factory, raw_schema, content_type, is_error):
    schema = ctx.openapi.from_full_schema(raw_schema)
    assert_content_type_conformance(response_factory, schema, content_type, is_error)


@pytest.mark.parametrize(
    ("content_type", "is_error"),
    [
        ("application/json", False),
        ("application/xml", True),
    ],
)
def test_content_type_conformance_default_response(ctx, response_factory, content_type, is_error):
    raw_schema = {
        "openapi": "3.0.2",
        "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
        "paths": {
            "/users": {
                "get": {
                    "responses": {"default": ctx.openapi.response({})},
                }
            }
        },
    }
    schema = ctx.openapi.from_full_schema(raw_schema)
    assert_content_type_conformance(response_factory, schema, content_type, is_error)


@pytest.mark.parametrize(
    ("schema_media_type", "response_media_type"),
    [("application:json", "application/json"), ("application/json", "application:json")],
)
def test_malformed_content_type(ctx, schema_media_type, response_media_type, response_factory):
    raw_schema = {
        "openapi": "3.0.2",
        "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
        "paths": {
            "/users": {
                "get": {
                    "responses": {"default": ctx.openapi.response({}, media_type=schema_media_type)},
                }
            }
        },
    }
    schema = ctx.openapi.from_full_schema(raw_schema)
    location = "Schema" if schema_media_type == "application:json" else "Response"
    response = Response.from_requests(response_factory.requests(content_type=response_media_type), True)
    with pytest.raises(MalformedMediaType) as exc_info:
        content_type_conformance(check_context(), response, schema["/users"]["GET"].Case())
    failure = exc_info.value
    assert (failure.operation, failure.message, failure.actual, failure.defined) == (
        "GET /users",
        f"Media type for {location} is incorrect\n\nReceived: application:json\nDocumented: {schema_media_type}",
        "application:json",
        schema_media_type,
    )


def test_content_type_conformance_another_status_code(ctx, response_factory):
    raw_schema = {
        "openapi": "3.0.2",
        "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
        "paths": {
            "/users": {
                "get": {
                    "responses": {"400": ctx.openapi.response({}, description="Error")},
                }
            }
        },
    }
    # Only a 400 response is documented, so other statuses have no content type to check.
    schema = ctx.openapi.from_full_schema(raw_schema)
    assert_content_type_conformance(response_factory, schema, "application/xml", False)


_STRING = {"type": "string"}


@pytest.mark.parametrize(
    ("version", "method", "status_code", "definition", "is_error"),
    [
        ("2.0", "delete", 204, {}, False),
        ("2.0", "get", 204, {"schema": _STRING}, False),
        ("2.0", "post", 201, {}, False),
        ("2.0", "head", 200, {"schema": _STRING}, False),
        ("2.0", "get", 200, {"schema": _STRING}, True),
        ("3.0.2", "get", 204, {"content": {"application/json": {"schema": _STRING}}}, False),
        ("3.0.2", "head", 200, {"content": {"application/json": {"schema": _STRING}}}, False),
        ("3.0.2", "get", 200, {"content": {"application/json": {"schema": _STRING}}}, True),
    ],
    ids=[
        "v2-no-content",
        "v2-no-content-with-schema",
        "v2-without-schema",
        "v2-head",
        "v2-with-schema",
        "v3-no-content",
        "v3-head",
        "v3-with-content",
    ],
)
def test_missing_content_type_of_response_without_body(
    ctx, response_factory, version, method, status_code, definition, is_error
):
    operation = ctx.openapi.load_operation(
        f"{method.upper()} /users",
        {"responses": {str(status_code): {"description": "OK", **definition}}},
        version=version,
        **({"produces": ["application/json"]} if version == "2.0" else {}),
    )
    response = response_factory.core(status_code=status_code, content=b"", method=method.upper())
    response.headers.pop("content-type", None)
    if is_error:
        with pytest.raises(MissingContentType):
            content_type_conformance(check_context(), response, operation.Case())
    else:
        assert content_type_conformance(check_context(), response, operation.Case()) is None


def test_response_schema_conformance_ignores_content_documented_for_no_content(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "DELETE /users",
        {"responses": {"204": {"description": "OK", "content": {"application/json": {"schema": _STRING}}}}},
    )
    response = response_factory.core(status_code=204, content=b"")
    assert response_schema_conformance(check_context(), response, operation.Case()) is None


def test_missing_content_type_of_undocumented_body(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /users", {"responses": {"200": {"description": "OK"}}}, version="2.0", produces=["application/json"]
    )
    response = response_factory.core(content=b"{}")
    response.headers.pop("content-type", None)
    with pytest.raises(MissingContentType):
        content_type_conformance(check_context(), response, operation.Case())


@pytest.mark.parametrize(
    ("content_type", "is_error"),
    [
        ("application/*", False),
        ("*/xml", False),
        ("*/*", False),
        ("application/json", True),
    ],
)
def test_content_type_wildcards(ctx, content_type, is_error, response_factory):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "get": {
                    "responses": {"200": ctx.openapi.response({}, description="Error", media_type=content_type)},
                }
            }
        }
    )
    assert_content_type_conformance(response_factory, schema, "application/xml", is_error)


def assert_content_type_conformance(response_factory, schema, content_type, is_error, match=None):
    operation = schema["/users"]["get"]
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(content_type=content_type), True)
    if not is_error:
        assert content_type_conformance(check_context(), response, case) is None
    else:
        with pytest.raises(AssertionError, match=match):
            content_type_conformance(check_context(), response, case)


@pytest.mark.parametrize("value", [400, 405])
def test_status_code_conformance_valid(ctx, value, swagger_20, response_factory):
    response = response_factory.requests()
    response.status_code = value
    case = make_case(ctx, swagger_20, {"responses": {"4XX": {}}})
    status_code_conformance(check_context(), response, case)


@pytest.mark.parametrize("value", [400, 405])
def test_status_code_conformance_invalid(ctx, value, swagger_20, response_factory):
    response = response_factory.requests()
    response.status_code = value
    case = make_case(ctx, swagger_20, {"responses": {"5XX": {}}})
    with pytest.raises(UndefinedStatusCode):
        status_code_conformance(check_context(), response, case)


@pytest.mark.parametrize("spec", ["swagger", "openapi"], indirect=["spec"])
@pytest.mark.parametrize(
    ("response", "case"),
    [("text/plain", ["application/json"]), ("text/plain;charset=utf-8", ["application/json"])],
    indirect=["response", "case"],
)
def test_content_type_conformance_invalid(spec, response, case):
    with pytest.raises(UndefinedContentType, match="Undocumented Content-Type") as exc_info:
        content_type_conformance(check_context(), response, case)
    assert exc_info.value.message == f"Received: {response.headers['content-type'][0]}\nDocumented: application/json"


def test_invalid_schema_on_content_type_check(ctx, response_factory):
    # The operation lacks the required `responses` key.
    schema = schemathesis.openapi.from_dict(builders.build_schema({"/users": {"get": {}}}))
    operation = schema["/users"]["get"]
    case = operation.Case()
    response = response_factory.requests(content_type="application/json")
    content_type_conformance(check_context(), response, case)


def test_missing_content_type_header(case, response_factory):
    response = response_factory.requests(content_type=None)
    with pytest.raises(Failure, match="Missing Content-Type header"):
        content_type_conformance(check_context(), response, case)


SUCCESS_SCHEMA = {"type": "object", "properties": {"success": {"type": "boolean"}}, "required": ["success"]}
STRING_FORMAT_SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "string", "format": "date"}},
    "required": ["value"],
}


@pytest.mark.parametrize(
    ("content", "definition"),
    [
        (b'{"success": true}', {}),
        (b'{"success": true}', {"responses": {"200": {"description": "text"}}}),
        (b'{"random": "text"}', {"responses": {"200": {"description": "text"}}}),
        (b'{"success": true}', _swagger_definition(SUCCESS_SCHEMA, status="200")),
        (b'{"success": true}', _swagger_definition(SUCCESS_SCHEMA, status="2XX")),
        (b'{"success": true}', _swagger_definition(SUCCESS_SCHEMA)),
        (
            b'{"value": "2017-07-21"}',
            _swagger_definition(STRING_FORMAT_SCHEMA),
        ),
    ],
)
def test_response_schema_conformance_swagger(ctx, swagger_20, content, definition, response_factory):
    response = Response.from_requests(response_factory.requests(content=content), True)
    case = make_case(ctx, swagger_20, definition)
    assert response_schema_conformance(check_context(), response, case) is None
    assert case.operation.is_valid_response(response)


def test_response_schema_conformance_type_after_large_required(ctx, openapi_30, response_factory):
    many_fields = [f"field_{i}" for i in range(100)]
    schema = {
        "required": many_fields,
        "type": "object",
        "properties": {field: {"type": "string"} for field in many_fields},
    }

    response = Response.from_requests(response_factory.requests(content=b'"not an object"'), True)
    case = make_case(ctx, openapi_30, _oas3_definition(schema, status="200"))

    with pytest.raises(JsonSchemaError) as exc:
        response_schema_conformance(check_context(), response, case)
    assert (
        str(exc.value)
        == """Response violates schema

"not an object" is not of type "object"

Validated against the response schema for status code 200.

Schema:

    {
        "type": "object",
        "required": [
            "field_0",
            "field_1",
            "field_2",
            "field_3",
            "field_4",
            "field_5",
            "field_6",
            "field_7",
            "field_8",
            "field_9",
            "field_10",
            "field_11",
            "field_12",
            "field_13",
            "field_14",
            "field_15",
        // Output truncated...
    }

Value:

    "not an object\""""
    )


@pytest.mark.parametrize(
    ("content", "definition"),
    [
        (b'{"success": true}', {}),
        (b'{"success": true}', {"responses": {"200": {"description": "text"}}}),
        (b'{"random": "text"}', {"responses": {"200": {"description": "text"}}}),
        (
            b'{"success": null}',
            {
                "responses": {
                    "200": {
                        "description": "text",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"success": {"type": "boolean", "nullable": True}},
                                    "required": ["success"],
                                }
                            }
                        },
                    }
                }
            },
        ),
        (
            b'{"success": true}',
            _oas3_definition(SUCCESS_SCHEMA, status="200"),
        ),
        (
            b'{"success": true}',
            _oas3_definition(SUCCESS_SCHEMA, status="2XX"),
        ),
        (
            b'{"success": true}',
            {
                "responses": {
                    # The specific status code takes precedence over `2XX`.
                    "200": {
                        "description": "text",
                        "content": {"application/json": {"schema": SUCCESS_SCHEMA}},
                    },
                    "2XX": {
                        "description": "text",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"success": {"type": "string"}},
                                    "required": ["success"],
                                }
                            }
                        },
                    },
                }
            },
        ),
        (
            b'{"success": true}',
            {
                "responses": {
                    "default": {"description": "text", "content": {"application/json": {"schema": SUCCESS_SCHEMA}}}
                }
            },
        ),
        (
            b'{"value": "2017-07-21"}',
            {
                "responses": {
                    "default": {
                        "description": "text",
                        "content": {"application/json": {"schema": STRING_FORMAT_SCHEMA}},
                    }
                }
            },
        ),
    ],
)
def test_response_schema_conformance_openapi(ctx, openapi_30, content, definition, response_factory):
    response = Response.from_requests(response_factory.requests(content=content), True)
    case = make_case(ctx, openapi_30, definition)
    assert response_schema_conformance(check_context(), response, case) is None
    assert case.operation.is_valid_response(response)


def test_response_schema_conformance_yaml(ctx, openapi_30, response_factory):
    content = b"success: true"
    definition = _oas3_definition(SUCCESS_SCHEMA, media_type="application/yaml")
    response = Response.from_requests(
        response_factory.requests(
            content=content,
            content_type="application/yaml",
        ),
        True,
    )
    case = make_case(ctx, openapi_30, definition)
    assert response_schema_conformance(check_context(), response, case) is None
    assert case.operation.is_valid_response(response)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"success": True}, "required": ["success"]},
        True,
    ],
)
def test_response_schema_conformance_openapi_31_boolean(ctx, openapi_31, response_factory, schema):
    response = Response.from_requests(response_factory.requests(content=b'{"success": true}'), True)
    case = make_case(
        ctx,
        openapi_31,
        _oas3_definition(schema),
    )
    assert response_schema_conformance(check_context(), response, case) is None
    assert case.operation.is_valid_response(response)


def test_response_schema_conformance_nullable_type_array_enum(ctx, openapi_31, response_factory):
    # Regression for #4249: a `type: [string, "null"]` enum inside additionalProperties/anyOf accepts null.
    schema = {
        "type": "object",
        "additionalProperties": {
            "anyOf": [
                {"type": "array", "items": {"type": ["number", "null"], "minimum": 0, "maximum": 360}},
                {"type": "array", "items": {"type": ["string", "null"], "enum": ["N", "E", "S", "W"]}},
            ]
        },
    }
    response = Response.from_requests(
        response_factory.requests(content=b'{"direction": ["N", "E", "S", "W", null]}'), True
    )
    case = make_case(ctx, openapi_31, _oas3_definition(schema, status="200"))
    assert response_schema_conformance(check_context(), response, case) is None
    assert case.operation.is_valid_response(response)


def test_response_schema_conformance_invalid_properties(ctx, openapi_30, response_factory):
    response = Response.from_requests(response_factory.requests(content=b'{"success": true}'), True)
    case = make_case(
        ctx,
        openapi_30,
        {
            "responses": {
                "default": ctx.openapi.response(
                    {
                        # Seen in real-life schema
                        "properties": "ABC",
                    },
                    description="text",
                )
            }
        },
    )
    with pytest.raises(InvalidSchema):
        assert response_schema_conformance(check_context(), response, case) is None


@pytest.mark.parametrize("value", ["\ud800", datetime.date(2024, 1, 1), b"a"], ids=["lone-surrogate", "date", "bytes"])
def test_response_schema_conformance_with_non_json_value_in_schema(ctx, response_factory, value):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {"responses": {"200": ctx.openapi.response({"type": "string", "enum": [value, "a"]})}},
    )
    with pytest.raises(InvalidSchema, match="Invalid Schema Object in response definition") as exc:
        response_schema_conformance(check_context(), response_factory.core(content=b'"a"'), operation.Case())
    assert exc.value.label == "GET /data"


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"content": {}},
    ],
)
def test_response_conformance_openapi_no_media_types(ctx, openapi_30, extra, response_factory):
    definition = {"responses": {"default": {"description": "text", **extra}}}
    assert_no_media_types(ctx, response_factory, openapi_30, definition)


def test_response_conformance_swagger_no_media_types(ctx, swagger_20, response_factory):
    definition = {"responses": {"default": {"description": "text"}}}
    assert_no_media_types(ctx, response_factory, swagger_20, definition)


def assert_no_media_types(ctx, response_factory, schema, definition):
    case = make_case(ctx, schema, definition)
    response = Response.from_requests(response_factory.requests(content_type=None, status_code=204), True)
    assert response_schema_conformance(check_context(), response, case) is None


def test_response_conformance_unresolvable_file(ctx, cli, snapshot_cli):
    schema_path = ctx.openapi.write_schema(
        {
            "/test": {
                "put": {
                    "responses": {
                        "default": {
                            "schema": {
                                "$ref": "#/components/schemas/Unit",
                            }
                        }
                    }
                }
            }
        },
        components={
            "schemas": {
                "Unit": {
                    "$ref": "./unknown.json",
                }
            }
        },
        version="2.0",
    )
    api = ctx.openapi.apps.success()
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "--checks=response_schema_conformance") == snapshot_cli
    )


@pytest.mark.parametrize("spec", ["swagger_20", "openapi_30"])
def test_response_conformance_no_content_type(ctx, request, spec, response_factory):
    schema = request.getfixturevalue(spec)
    if spec == "swagger_20":
        definition = _swagger_definition(SUCCESS_SCHEMA)
        definition["produces"] = ["application/json"]
    else:
        definition = _oas3_definition(SUCCESS_SCHEMA)
    case = make_case(ctx, schema, definition)
    response = Response.from_requests(response_factory.requests(content_type=None, status_code=200), True)
    with pytest.raises(FailureGroup) as exc:
        response_schema_conformance(check_context(), response, case)
    assert (
        str(exc.value.exceptions[0])
        == """Missing Content-Type header

The following media types are documented in the schema:
- `application/json`"""
    )
    assert (
        str(exc.value.exceptions[1])
        == """Response violates schema

"success" is a required property

Validated against the `default` response schema (status code 200).

Schema:

    {
        "required": [
            "success"
        ],
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean"
            }
        }
    }

Value:

    {}"""
    )


@pytest.mark.parametrize(
    ("content", "definition"),
    [
        (b'{"random": "text"}', _swagger_definition(SUCCESS_SCHEMA, status="200")),
        (b'{"random": "text"}', _swagger_definition(SUCCESS_SCHEMA, status="2XX")),
        (b'{"random": "text"}', _swagger_definition(SUCCESS_SCHEMA)),
        (b'{"value": "text"}', _swagger_definition(STRING_FORMAT_SCHEMA)),
    ],
)
def test_response_schema_conformance_invalid_swagger(ctx, swagger_20, content, definition, response_factory):
    response = Response.from_requests(response_factory.requests(content=content), True)
    case = make_case(ctx, swagger_20, definition)
    with pytest.raises(JsonSchemaError):
        response_schema_conformance(check_context(), response, case)
    assert not case.operation.is_valid_response(response)


@pytest.mark.parametrize(
    ("media_type", "content", "definition"),
    [
        (
            "application/json",
            b'{"random": "text"}',
            _oas3_definition(SUCCESS_SCHEMA, status="200"),
        ),
        (
            "application/json",
            b'{"random": "text"}',
            _oas3_definition(SUCCESS_SCHEMA, status="2XX"),
        ),
        (
            "application/json",
            b'{"random": "text"}',
            _oas3_definition(SUCCESS_SCHEMA),
        ),
        (
            "application/json",
            b'{"value": "text"}',
            _oas3_definition(STRING_FORMAT_SCHEMA),
        ),
        (
            "application/json",
            b'{"value": "text"}',
            _oas3_definition(False),
        ),
        (
            "application/problem+json",
            b'{"random": "text"}',
            _oas3_definition(SUCCESS_SCHEMA, media_type="application/problem+json"),
        ),
    ],
)
def test_response_schema_conformance_invalid_openapi(
    ctx, openapi_31, media_type, content, definition, response_factory
):
    response = Response.from_requests(response_factory.requests(content=content, content_type=media_type), True)
    case = make_case(ctx, openapi_31, definition)
    with pytest.raises(AssertionError):
        response_schema_conformance(check_context(), response, case)
    assert not case.operation.is_valid_response(response)


def test_no_schema(ctx, openapi_30, response_factory):
    # See GH-1220
    response = Response.from_requests(response_factory.requests(), True)
    definition = {
        "responses": {
            "default": {
                "description": "text",
                "content": {"application/problem": {"examples": {"test": {}}}},
            }
        }
    }
    case = make_case(ctx, openapi_30, definition)
    response_schema_conformance(check_context(), response, case)
    assert case.operation.is_valid_response(response)


PROBLEM_JSON_BODY = b'{"detail":"nope","status":400,"title":"Bad Request","type":"about:blank"}'
PROBLEM_JSON_DEFINITION = {
    "responses": {
        "400": {
            "description": "Error",
            "content": {
                "application/json": {
                    "schema": {"type": "object", "properties": {"error": {"type": "string"}}, "required": ["error"]}
                }
            },
        }
    }
}


def test_response_schema_conformance_undocumented_json_subtype(ctx, openapi_30, response_factory):
    # An RFC 7807 body is not described by the schema documented for `application/json`.
    response = Response.from_requests(
        response_factory.requests(status_code=400, content=PROBLEM_JSON_BODY, content_type="application/problem+json"),
        True,
    )
    case = make_case(ctx, openapi_30, PROBLEM_JSON_DEFINITION)
    assert response_schema_conformance(check_context(), response, case) is None


def test_content_type_conformance_undocumented_json_subtype(ctx, openapi_30, response_factory):
    response = Response.from_requests(
        response_factory.requests(status_code=400, content=PROBLEM_JSON_BODY, content_type="application/problem+json"),
        True,
    )
    case = make_case(ctx, openapi_30, PROBLEM_JSON_DEFINITION)
    with pytest.raises(UndefinedContentType, match="Undocumented Content-Type"):
        content_type_conformance(check_context(), response, case)


@pytest.mark.hypothesis_nested
def test_response_schema_conformance_references_invalid(complex_schema, response_factory):
    schema = schemathesis.openapi.from_path(complex_schema)

    @run_given(case=schema["/teapot"]["POST"].as_strategy(), max_examples=3)
    def test(case):
        response = Response.from_requests(response_factory.requests(content=json.dumps({"foo": 1}).encode()), True)
        with pytest.raises(FailureGroup):
            case.validate_response(response)
        assert not case.operation.is_valid_response(response)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("value", ["foo", None])
def test_response_schema_conformance_references_valid(complex_schema, value, response_factory):
    schema = schemathesis.openapi.from_path(complex_schema)

    @run_given(case=schema["/teapot"]["POST"].as_strategy(), max_examples=3)
    def test(case):
        response = Response.from_requests(
            response_factory.requests(content=json.dumps({"key": value, "referenced": value}).encode()), True
        )
        case.validate_response(response)


def test_response_schema_conformance_custom_deserializer(ctx, openapi_30, response_factory):
    media_type = "application/vnd.custom"
    definition = _oas3_definition(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}, "count": {"type": "integer", "minimum": 1}},
            "required": ["name", "count"],
        },
        status="200",
        description="OK",
        media_type=media_type,
    )
    case = make_case(ctx, openapi_30, definition)
    # Response content that violates the schema
    response = Response.from_requests(
        response_factory.requests(content=b"name=Alice&count=0", content_type=media_type),
        True,
    )

    assert case.operation.validate_response(response) is None

    @schemathesis.deserializer(media_type)
    def _custom_deserializer(_ctx, http_response):
        text = http_response.content.decode("utf-8")
        result = {}
        for pair in text.split("&"):
            key, value = pair.split("=", 1)
            result[key] = int(value) if key == "count" else value
        return result

    with pytest.raises(AssertionError):
        case.operation.validate_response(response)


@pytest.fixture(params=["2.0", "3.0"])
def schema_with_optional_headers(ctx, request):
    if request.param == "2.0":
        return ctx.openapi.load_schema(
            {
                "/data": {
                    "get": {
                        "responses": {
                            "200": {
                                "description": "OK",
                                "schema": {"type": "object"},
                                "headers": {
                                    "X-Optional": {
                                        "description": "Optional header",
                                        "type": "integer",
                                        "x-required": False,
                                    }
                                },
                            }
                        },
                    }
                },
            },
            version="2.0",
        )
    if request.param == "3.0":
        return ctx.openapi.load_schema(
            {
                "/data": {
                    "get": {
                        "responses": {
                            "200": {
                                "description": "OK",
                                "content": {"application/json": {"schema": {"type": "object"}}},
                                "headers": {
                                    "X-Optional": {
                                        "description": "Optional header",
                                        "schema": {"type": "integer"},
                                        "required": False,
                                    }
                                },
                            }
                        },
                    }
                },
            }
        )


def test_optional_headers_missing(schema_with_optional_headers, response_factory):
    # Open API 2.0 headers have no notion of optionality, so Schemathesis supports `x-required` there.
    schema = schema_with_optional_headers
    case = schema["/data"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(), True)
    assert response_headers_conformance(check_context(), response, case) is None


INTEGER_HEADER = {"type": "integer", "maximum": 100}
DATETIME_HEADER = {"type": "string", "format": "date-time"}
EXTENT_SCHEMA = {
    "type": "object",
    "properties": {"start": {"type": "integer"}, "end": {"type": "integer"}},
    "required": ["start"],
}
RATE_LIMIT_ROWS = [
    ("X-RateLimit-Limit", INTEGER_HEADER, "42", True, "integer-valid"),
    ("X-RateLimit-Limit", INTEGER_HEADER, "150", False, "integer-above-maximum"),
    ("X-RateLimit-Reset", DATETIME_HEADER, "2021-01-01T00:00:00Z", True, "date-time-valid"),
    ("X-RateLimit-Reset", DATETIME_HEADER, "Invalid", False, "date-time-invalid"),
]


INTEGER_ARRAY_HEADER = {"type": "array", "items": {"type": "integer"}}
# The first text is valid for the schema, the second one is not.
COMPOSED_HEADER_ROWS = [
    ("nullable-integer", {**INTEGER_HEADER, "nullable": True}, "42", "150"),
    ("nullable-null", {**INTEGER_HEADER, "nullable": True}, "null", "none"),
    ("nullable-array", {**INTEGER_ARRAY_HEADER, "nullable": True}, "1,2", "1,x"),
    ("array-with-spaces", INTEGER_ARRAY_HEADER, "1, 2 ,\t3", "1, x"),
    ("string-array-with-spaces", {"type": "array", "items": {"enum": ["a b", "c"]}}, "a b, c", "a b, d"),
    ("object-with-spaces", EXTENT_SCHEMA, "start, 1, end, 2", "start, x"),
    ("nullable-object", {**EXTENT_SCHEMA, "nullable": True}, "start,1", "start,x"),
    ("nullable-items", {"type": "array", "items": {"type": "integer", "nullable": True}}, "1,null", "1,x"),
    ("all-of", {"allOf": [{"type": "integer"}, {"maximum": 100}]}, "42", "150"),
    ("all-of-array", {"allOf": [INTEGER_ARRAY_HEADER]}, "1,2", "1,x"),
    ("any-of", {"anyOf": [{"type": "integer"}, {"type": "boolean"}]}, "true", "abc"),
    ("one-of-array", {"oneOf": [{"type": "integer"}, INTEGER_ARRAY_HEADER]}, "1,2", "1,x"),
    ("one-of-string", {"oneOf": [{"type": "string", "minLength": 3}, {"type": "integer"}]}, "42", "ab"),
    ("enum", {"enum": [1, 2]}, "1", "3"),
    ("items-behind-ref", {"type": "array", "items": {"$ref": "#/components/schemas/Limit"}}, "1,2", "1,150"),
    (
        "property-behind-ref",
        {"type": "object", "properties": {"limit": {"$ref": "#/components/schemas/Limit"}}},
        "limit,42",
        "limit,150",
    ),
    ("recursive", {"$ref": "#/components/schemas/Tree"}, "1,2", "1,x"),
    ("untyped-pattern", {"pattern": "^v"}, "v1", "1"),
]


@pytest.mark.parametrize(
    ("schema", "value", "is_valid"),
    [
        pytest.param(schema, value, is_valid, id=f"{case_id}-{'valid' if is_valid else 'invalid'}")
        for case_id, schema, valid, invalid in COMPOSED_HEADER_ROWS
        for value, is_valid in ((valid, True), (invalid, False))
    ],
)
def test_header_conformance_composed_schema(ctx, response_factory, schema, value, is_valid):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {"responses": {"200": {"description": "OK", "headers": {"X-Limit": {"schema": schema}}}}},
        components={
            "schemas": {
                "Limit": INTEGER_HEADER,
                "Tree": {
                    "anyOf": [
                        {"type": "array", "items": {"$ref": "#/components/schemas/Tree"}},
                        {"type": "integer"},
                    ]
                },
            }
        },
    )
    response = response_factory.core(headers={"X-Limit": [value]})
    if is_valid:
        assert response_headers_conformance(check_context(), response, operation.Case()) is None
    else:
        with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
            response_headers_conformance(check_context(), response, operation.Case())


@pytest.mark.parametrize(
    ("name", "schema", "values", "is_valid"),
    [
        ("X-Limit", INTEGER_ARRAY_HEADER, ["1,2", "x"], False),
        ("X-Limit", {**INTEGER_ARRAY_HEADER, "minItems": 2}, ["1", "2"], True),
        ("X-Limit", {**INTEGER_ARRAY_HEADER, "maxItems": 2}, ["1,2", "3"], False),
        ("X-Limit", INTEGER_HEADER, ["42", "42"], True),
        ("X-Limit", INTEGER_HEADER, ["42", "150"], False),
        ("Set-Cookie", {"type": "string", "pattern": "^[a-z]+=[^,]+$"}, ["a=1", "b=2"], True),
    ],
    ids=[
        "array-invalid-item",
        "array-item-per-header",
        "array-too-many-items",
        "integer",
        "integer-invalid",
        "cookies",
    ],
)
def test_header_conformance_repeated_header(ctx, response_factory, name, schema, values, is_valid):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {"responses": {"200": {"description": "OK", "headers": {name: schema}}}},
        version="2.0",
    )
    response = response_factory.core(headers={name: values})
    if is_valid:
        assert response_headers_conformance(check_context(), response, operation.Case()) is None
    else:
        with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
            response_headers_conformance(check_context(), response, operation.Case())


@pytest.mark.parametrize(
    ("version", "name", "definition", "value", "expected"),
    [
        *(
            pytest.param(
                version,
                name,
                {"description": "Header", **({"schema": schema} if version == "3.0.2" else schema)},
                value,
                expected,
                id=f"{case_id}-{version}",
            )
            for version in ("2.0", "3.0.2")
            for name, schema, value, expected, case_id in RATE_LIMIT_ROWS
        ),
        *(
            pytest.param(
                version,
                "X-RateLimit-Limit",
                {"content": {"text/plain": {"schema": INTEGER_HEADER}}},
                value,
                expected,
                id=f"content-{case_id}-{version}",
            )
            for version in ("3.0.3", "3.2.0")
            for value, expected, case_id in (("42", True, "valid"), ("abc", False, "invalid"))
        ),
        pytest.param(
            "3.0.3",
            "X-Extent",
            {"content": {"application/json": {"schema": EXTENT_SCHEMA}}},
            '{"start": -5, "end": 7}',
            True,
            id="content-json-object",
        ),
        pytest.param(
            "3.0.3",
            "X-Extent",
            {"content": {"application/json": {"schema": EXTENT_SCHEMA}}},
            "start=-5",
            False,
            id="content-json-not-json",
        ),
        *(
            pytest.param(
                "3.0.3",
                "X-Extent",
                {"content": {"application/json": {"schema": EXTENT_SCHEMA}}},
                value,
                False,
                id=f"content-json-lone-surrogate-{case_id}",
            )
            for value, case_id in (
                (r'"\ud800"', "string"),
                (r'{"start": 1, "note": "\ud800"}', "value"),
                (r'{"start": 1, "\ud800": 1}', "key"),
            )
        ),
        pytest.param(
            "3.0.3",
            "X-RateLimit-Limit",
            {"content": {"json": {"schema": INTEGER_HEADER}}},
            "abc",
            False,
            id="content-malformed-media-type",
        ),
        pytest.param("3.0.3", "X-RateLimit-Limit", {"content": {}}, "abc", True, id="content-empty"),
        pytest.param("3.0.3", "X-RateLimit-Limit", {"content": {"text/plain": None}}, "abc", True, id="content-null"),
        pytest.param("3.1.0", "X-Count", {"schema": {"type": ["integer", "null"]}}, "5", True, id="type-list-integer"),
        pytest.param("3.1.0", "X-Count", {"schema": {"type": ["integer", "null"]}}, "null", True, id="type-list-null"),
        pytest.param(
            "3.1.0", "X-Count", {"schema": {"type": ["integer", "null"]}}, "five", False, id="type-list-invalid"
        ),
        pytest.param("3.1.0", "X-Count", {"schema": {"type": "integer"}}, "1_0", False, id="underscore-integer"),
        pytest.param("3.1.0", "X-Count", {"schema": {"type": "number"}}, "1_0.5", False, id="underscore-number"),
        pytest.param(
            "3.1.0",
            "X-Count",
            {"schema": {"type": ["array", "null"], "items": {"type": "integer"}}},
            "1,2",
            True,
            id="type-list-array",
        ),
        pytest.param(
            "3.1.0",
            "X-Count",
            {"schema": {"type": ["array", "null"], "items": {"type": "integer"}}},
            "1,x",
            False,
            id="type-list-array-invalid",
        ),
        pytest.param("3.0.2", "X-Pair", {"schema": INTEGER_AND_STRING}, "1,a", True, id="items-by-position"),
        pytest.param("3.0.2", "X-Pair", {"schema": INTEGER_AND_STRING}, "a,1", False, id="items-by-position-invalid"),
        pytest.param("3.1.0", "X-Pair", {"schema": INTEGER_THEN_STRINGS}, "1,2", True, id="prefix-items"),
        pytest.param(
            "3.0.2", "X-Extent", {"schema": EXTENT_SCHEMA, "explode": True}, "start=-5,end=7", True, id="exploded"
        ),
        pytest.param(
            "3.0.2",
            "X-Extent",
            {"schema": EXTENT_SCHEMA, "explode": False},
            "start,-5,end,7",
            True,
            id="not-exploded",
        ),
        pytest.param("3.0.2", "X-Extent", {"schema": EXTENT_SCHEMA}, "start,-5,end,7", True, id="default-not-exploded"),
        pytest.param(
            "3.0.2",
            "X-Extent",
            {"schema": EXTENT_SCHEMA, "explode": True},
            "start=x,end=7",
            False,
            id="exploded-invalid-value",
        ),
        pytest.param(
            "3.0.2",
            "X-Extent",
            {"schema": EXTENT_SCHEMA, "explode": True},
            "end=7",
            False,
            id="exploded-missing-required",
        ),
        pytest.param(
            "3.0.2", "X-Extent", {"schema": EXTENT_SCHEMA, "explode": True}, "start", False, id="exploded-malformed"
        ),
        pytest.param(
            "3.0.2",
            "X-Extent",
            {"schema": EXTENT_SCHEMA, "explode": False},
            "start,-5,end",
            False,
            id="not-exploded-odd-items",
        ),
        pytest.param(
            "3.1.0",
            "X-Count",
            {"schema": {"$ref": "#/components/schemas/Limited", "anyOf": [{"type": "integer"}, {"type": "null"}]}},
            "5",
            True,
            id="types-next-to-reference",
        ),
    ],
)
def test_header_conformance(ctx, response_factory, version, name, definition, value, expected):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {"responses": {"200": {"description": "OK", "headers": {name: definition}}}},
        version=version,
        # A target with references inside stays behind its own reference.
        components={
            "schemas": {
                "Limited": {"maximum": 10, "not": {"$ref": "#/components/schemas/Zero"}},
                "Zero": {"enum": [0]},
            }
        },
    )
    case = operation.Case()
    response = response_factory.core(headers={name: [value]})
    if expected:
        assert response_headers_conformance(check_context(), response, case) is None
    else:
        with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
            response_headers_conformance(check_context(), response, case)


def test_header_conformance_definition_behind_ref(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {
                        "Link": {
                            "$ref": "#/components/headers/Link",
                        }
                    },
                }
            },
        },
        components={
            "headers": {
                "Link": {
                    "schema": {"type": "integer"},
                },
            },
        },
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(headers={"Link": "Test"}), True)
    with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
        response_headers_conformance(check_context(), response, case)


def test_header_conformance_schema_behind_ref(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {
                        "X-RateLimit-Limit": {
                            "description": "Header",
                            "schema": {"$ref": "#/components/schemas/IntegerLimit"},
                        }
                    },
                }
            },
        },
        components={
            "schemas": {
                "IntegerLimit": {"type": "integer", "maximum": 100},
            },
        },
    )
    case = operation.Case()

    response = Response.from_requests(response_factory.requests(headers={"X-RateLimit-Limit": "50"}), True)
    assert response_headers_conformance(check_context(), response, case) is None

    response = Response.from_requests(response_factory.requests(headers={"X-RateLimit-Limit": "150"}), True)
    with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
        response_headers_conformance(check_context(), response, case)


def test_header_conformance_media_type_behind_ref(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {
                        "X-RateLimit-Limit": {"content": {"text/plain": {"$ref": "#/components/mediaTypes/Limit"}}}
                    },
                }
            }
        },
        version="3.2.0",
        components={"mediaTypes": {"Limit": {"schema": INTEGER_HEADER}}},
    )
    case = operation.Case()

    response = response_factory.core(headers={"X-RateLimit-Limit": ["50"]})
    assert response_headers_conformance(check_context(), response, case) is None

    response = response_factory.core(headers={"X-RateLimit-Limit": ["150"]})
    with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
        response_headers_conformance(check_context(), response, case)


def test_header_conformance_no_headers_defined(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {"200": ctx.openapi.response({"type": "object"})},
        },
    )
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(), True)

    assert response_headers_conformance(check_context(), response, case) is None


MULTIPLE_HEADERS = {
    "/data": {
        "get": {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {
                        "X-RateLimit-Limit": {"description": "Header", "schema": INTEGER_HEADER, "required": True},
                        "X-RateLimit-Reset": {"description": "Header", "schema": DATETIME_HEADER, "required": True},
                    },
                }
            },
        }
    },
}


def test_header_conformance_multiple_invalid_headers(ctx, response_factory):
    schema = ctx.openapi.load_schema(MULTIPLE_HEADERS)
    case = schema["/data"]["GET"].Case()
    response = Response.from_requests(
        response_factory.requests(headers={"X-RateLimit-Limit": "150", "X-RateLimit-Reset": "Invalid"}), True
    )
    with pytest.raises(FailureGroup) as exc:
        response_headers_conformance(check_context(), response, case)
    assert (
        str(exc.value.exceptions[0])
        == """Response header does not conform to the schema

150 is greater than the maximum of 100

Schema:

    {
        "maximum": 100,
        "type": "integer"
    }

Value:

    150"""
    )
    assert (
        str(exc.value.exceptions[1])
        == """Response header does not conform to the schema

"Invalid" is not a "date-time"

Schema:

    {
        "format": "date-time",
        "type": "string"
    }

Value:

    "Invalid\""""
    )


def test_header_conformance_missing_and_invalid(ctx, response_factory):
    schema = ctx.openapi.load_schema(MULTIPLE_HEADERS)
    case = schema["/data"]["GET"].Case()
    response = Response.from_requests(response_factory.requests(headers={"X-RateLimit-Limit": "150"}), True)
    with pytest.raises(FailureGroup) as exc:
        response_headers_conformance(check_context(), response, case)
    assert (
        str(exc.value.exceptions[0])
        == """Response header does not conform to the schema

150 is greater than the maximum of 100

Schema:

    {
        "maximum": 100,
        "type": "integer"
    }

Value:

    150"""
    )
    assert (
        str(exc.value.exceptions[1])
        == """Missing required response headers

The following required headers are missing from the response:
- `X-RateLimit-Reset`"""
    )


@pytest.mark.parametrize(
    ("value", "schema", "explode", "expected"),
    [
        ("test", {"type": "string"}, False, "test"),
        ("123", {"type": "string"}, False, "123"),
        ("123", {"type": "integer"}, False, 123),
        ("-456", {"type": "integer"}, False, -456),
        ("12.34", {"type": "integer"}, False, "12.34"),
        ("abc", {"type": "integer"}, False, "abc"),
        ("123.45", {"type": "number"}, False, 123.45),
        ("-67.89", {"type": "number"}, False, -67.89),
        ("123", {"type": "number"}, False, 123.0),
        ("abc", {"type": "number"}, False, "abc"),
        ("null", {"type": "null"}, False, None),
        ("NULL", {"type": "null"}, False, None),
        ("Null", {"type": "null"}, False, None),
        ("not null", {"type": "null"}, False, "not null"),
        ("true", {"type": "boolean"}, False, True),
        ("false", {"type": "boolean"}, False, False),
        ("1", {"type": "boolean"}, False, True),
        ("0", {"type": "boolean"}, False, False),
        # Swagger 2.0 `collectionFormat` splits the wire value into items.
        ("a,b,c", {"type": "array", "items": {"type": "string"}}, False, ["a", "b", "c"]),
        (
            "1,2,3",
            {"type": "array", "items": {"type": "integer"}, "collectionFormat": "csv"},
            False,
            [1, 2, 3],
        ),
        ("a b c", {"type": "array", "items": {"type": "string"}, "collectionFormat": "ssv"}, False, ["a", "b", "c"]),
        ("a, b", {"type": "array", "items": {"type": "string"}}, False, ["a", "b"]),
        ("a| b", {"type": "array", "items": {"type": "string"}, "collectionFormat": "pipes"}, False, ["a", " b"]),
        ("a,b", {"type": "array", "items": {"type": "string"}, "collectionFormat": "multi"}, False, "a,b"),
        ("123", {"type": ["string", "integer"]}, False, "123"),
        ("a,1,b,2", {"type": "object", "properties": {"a": {"type": "integer"}}}, False, {"a": 1, "b": "2"}),
        (
            "a,1,b,2",
            {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": {"type": "integer"}},
            False,
            {"a": 1, "b": 2},
        ),
        # Unsupported type
        ("test", {"type": "object"}, False, "test"),
        ("test", {}, False, "test"),
        (
            "a=1,b=x=y",
            {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}},
            True,
            {"a": 1, "b": "x=y"},
        ),
    ],
)
def test_coerce_header_value(value, schema, explode, expected):
    assert _coerce_header_value(value, schema, Draft4Validator, explode=explode) == expected


def test_response_schema_conformance_reports_all_errors(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "name"],
                    }
                )
            }
        },
    )
    case = operation.Case()
    response = Response.from_requests(
        response_factory.requests(content=b'{"id": "not-an-int", "name": 42}'),
        True,
    )
    with pytest.raises(FailureGroup) as exc_info:
        response_schema_conformance(check_context(), response, case)
    failures = exc_info.value.exceptions
    assert len(failures) == 2
    assert all(isinstance(f, JsonSchemaError) for f in failures)
    schema_paths = {"/".join(str(s) for s in f.schema_path) for f in failures}
    assert schema_paths == {"properties/id/type", "properties/name/type"}


def test_response_schema_conformance_deduplicates_same_schema_path(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                )
            }
        },
    )
    case = operation.Case()
    # All three items fail at `items/type`, so deduplication leaves one error.
    response = Response.from_requests(
        response_factory.requests(content=b"[1, 2, 3]"),
        True,
    )
    with pytest.raises(JsonSchemaError) as exc_info:
        response_schema_conformance(check_context(), response, case)
    assert exc_info.value.schema_path == ["items", "type"]


def test_header_conformance_reports_multiple_errors_from_one_header(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {"X-Rate-Limit": {"schema": {"type": "integer", "minimum": 100, "maximum": 50}}},
                }
            }
        },
    )
    case = operation.Case()
    # 75 violates both `minimum: 100` and `maximum: 50`.
    response = Response.from_requests(
        response_factory.requests(headers={"X-Rate-Limit": "75"}),
        True,
    )
    with pytest.raises(FailureGroup) as exc_info:
        response_headers_conformance(check_context(), response, case)
    failures = exc_info.value.exceptions
    assert len(failures) == 2
    assert all(isinstance(f, JsonSchemaError) for f in failures)
    schema_paths = {"/".join(str(s) for s in f.schema_path) for f in failures}
    assert schema_paths == {"minimum", "maximum"}


def test_validate_response_keeps_header_and_body_violations_at_the_same_schema_path(ctx, response_factory):
    limit = {"type": "object", "properties": {"limit": {"type": "integer", "maximum": 10}}}
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {"X-Limit": {"schema": limit, "explode": True}},
                    "content": {"application/json": {"schema": limit}},
                }
            }
        },
    )
    response = response_factory.core(headers={"x-limit": ["limit=50"]}, content=b'{"limit": 50}')

    with pytest.raises(FailureGroup) as exc:
        operation.Case().validate_response(response, checks=[response_headers_conformance, response_schema_conformance])

    assert [(failure.title, failure.validation_message) for failure in exc.value.exceptions] == [
        ("Response header does not conform to the schema", "50 is greater than the maximum of 10"),
        ("Response violates schema", "50 is greater than the maximum of 10"),
    ]


def test_header_conformance_names_negated_reference(ctx, response_factory):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {"X-Tag": {"schema": {"not": {"$ref": "#/components/schemas/Tag"}}}},
                }
            }
        },
        components={"schemas": {"Tag": {"type": "string"}}},
    )
    response = Response.from_requests(response_factory.requests(headers={"X-Tag": "x"}), True)
    with pytest.raises(JsonSchemaError) as exc:
        response_headers_conformance(check_context(), response, operation.Case())
    assert exc.value.validation_message == '{"$ref":"#/components/schemas/Tag"} is not allowed for "x"'


def test_use_after_free_no_false_positive_on_idempotent_delete(ctx, response_factory):
    # RFC 7231 section 4.3.5: a repeated DELETE may return 200/204 instead of 404.
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/users/{userId}": {
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"204": {"description": "No Content"}, "404": {"description": "Not Found"}},
                }
            },
        }
    )
    post_operation = schema["/users"]["POST"]
    delete_operation = schema["/users/{userId}"]["DELETE"]

    parent = post_operation.Case(method="POST", body={}, media_type="application/json")
    first_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 1})
    second_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 1})

    check_ctx, second_response = _record_steps(
        response_factory, (parent, None, 201), (first_delete, parent, 204), (second_delete, parent, 200)
    )

    assert use_after_free(check_ctx, second_response, second_delete) is None


def test_use_after_free_failure_references_prior_delete(ctx, response_factory):
    schema = ctx.openapi.load_schema(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/users/{userId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not Found"}},
                },
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"204": {"description": "No Content"}, "404": {"description": "Not Found"}},
                },
            },
        }
    )
    post_operation = schema["/users"]["POST"]
    get_operation = schema["/users/{userId}"]["GET"]
    delete_operation = schema["/users/{userId}"]["DELETE"]

    parent = post_operation.Case(method="POST", body={}, media_type="application/json")
    sibling_delete = delete_operation.Case(method="DELETE", path_parameters={"userId": 1})
    current_get = get_operation.Case(method="GET", path_parameters={"userId": 1})

    check_ctx, get_response = _record_steps(
        response_factory, (parent, None, 201), (sibling_delete, parent, 204), (current_get, parent, 200)
    )

    with pytest.raises(UseAfterFree) as exc_info:
        use_after_free(check_ctx, get_response, current_get)

    assert exc_info.value.deleted_case_id == sibling_delete.id


def test_use_after_free_no_false_positive_on_collection_delete(ctx, response_factory):
    # DELETE on a bare collection frees no specific resource, so a later 200 GET is a list read.
    schema = ctx.openapi.load_schema(
        {
            "/locations": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
                    "responses": {"201": {"description": "Created"}},
                },
                "get": {},
                "delete": {"responses": {"200": {"description": "OK"}, "204": {"description": "No Content"}}},
            },
        }
    )
    post_operation = schema["/locations"]["POST"]
    get_operation = schema["/locations"]["GET"]
    delete_operation = schema["/locations"]["DELETE"]

    parent = post_operation.Case(method="POST", body={}, media_type="application/json")
    collection_delete = delete_operation.Case(method="DELETE")
    current_get = get_operation.Case(method="GET")

    check_ctx, get_response = _record_steps(
        response_factory, (parent, None, 201), (collection_delete, parent, 204), (current_get, parent, 200)
    )

    assert use_after_free(check_ctx, get_response, current_get) is None


@pytest.mark.parametrize(("deleted_case_id", "expected"), [(None, ()), ("abc", ("abc",))], ids=["unknown", "known"])
def test_use_after_free_related_case_ids(deleted_case_id, expected):
    failure = UseAfterFree(
        operation="GET /users/{id}",
        message="Used after delete",
        free="DELETE /users/{id}",
        usage="GET /users/{id}",
        deleted_case_id=deleted_case_id,
    )

    assert failure.related_case_ids() == expected


_RESPONSES_WITH_UNRESOLVABLE_404 = {
    "200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}},
    "404": {
        "description": "Not Found",
        "content": {"*/*": {"schema": {"$ref": "#/components/schemas/Missing"}}},
    },
}


@pytest.mark.parametrize(
    ("status_code", "content", "raises"),
    [(404, b'{"detail": "nope"}', False), (200, b"[]", True)],
    ids=["unresolvable-is-skipped", "sibling-still-validates"],
)
def test_response_schema_conformance_with_unresolvable_reference(ctx, response_factory, status_code, content, raises):
    operation = ctx.openapi.load_operation("GET /data", {"responses": _RESPONSES_WITH_UNRESOLVABLE_404})
    case = operation.Case()
    response = Response.from_requests(response_factory.requests(status_code=status_code, content=content), True)

    if raises:
        with pytest.raises(JsonSchemaError):
            response_schema_conformance(check_context(), response, case)
    else:
        assert response_schema_conformance(check_context(), response, case) is None


@pytest.mark.parametrize(
    "schema",
    [{"enum": ["\ud800", "a"]}, {"enum": [datetime.date(2024, 1, 1), "a"]}, {"enum": [b"a", "a"]}, {"type": "date"}],
    ids=["lone-surrogate", "date", "bytes", "unknown-type"],
)
def test_response_headers_conformance_with_invalid_schema(ctx, response_factory, schema):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {"responses": {"200": {"description": "OK", "headers": {"X-Day": {"schema": schema}}}}},
    )
    with pytest.raises(InvalidSchema, match="Invalid Schema Object in `X-Day` response header definition") as exc:
        response_headers_conformance(check_context(), response_factory.core(headers={"X-Day": ["a"]}), operation.Case())
    assert exc.value.label == "GET /data"


@pytest.mark.parametrize(("value", "is_valid"), [("42", True), ("not-an-integer", False)])
def test_response_headers_conformance_skips_unresolvable_reference(ctx, response_factory, value, is_valid):
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {
                "200": {
                    "description": "OK",
                    "headers": {
                        "X-Total": {"schema": {"$ref": "#/components/schemas/Missing"}},
                        "X-Limit": {"schema": {"type": "integer"}},
                    },
                }
            }
        },
    )
    case = operation.Case()
    response = Response.from_requests(
        response_factory.requests(headers={"X-Total": "anything", "X-Limit": value}), True
    )

    if is_valid:
        assert response_headers_conformance(check_context(), response, case) is None
    else:
        with pytest.raises(AssertionError, match="Response header does not conform to the schema"):
            response_headers_conformance(check_context(), response, case)


def test_missing_headers_identity_ignores_message():
    # The same missing headers are one finding however the message is worded.
    assert MissingHeaders(
        operation="GET /users", missing_headers=["X-Rate-Limit"], message="one wording"
    ) == MissingHeaders(operation="GET /users", missing_headers=["X-Rate-Limit"], message="another wording")


def test_malformed_media_type_identity_ignores_message():
    assert MalformedMediaType(
        operation="GET /users", actual="application.json", defined="application/json", message="one wording"
    ) == MalformedMediaType(
        operation="GET /users", actual="application.json", defined="application/json", message="another wording"
    )


def test_discriminator_mismatch_identity_ignores_value():
    assert DiscriminatorMismatch(operation="GET /pets", message="`kind` is 'bird'") == DiscriminatorMismatch(
        operation="GET /pets", message="`kind` is 'fish'"
    )
