import datetime
import json
import re
import string
import uuid
from dataclasses import dataclass
from unittest.mock import ANY
from urllib.parse import unquote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import jsonschema_rs
import pytest
from flask import Flask, Response, jsonify, request
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument
from hypothesis.statistics import collector
from requests import Request

import schemathesis
from schemathesis import GenerationMode
from schemathesis.checks import not_a_server_error
from schemathesis.config import SanitizationConfig, SchemathesisConfig
from schemathesis.core import NOT_SET
from schemathesis.core.deserialization import parse_json_sequence
from schemathesis.core.error_feedback.store import (
    ErrorFeedbackStore,
    Observation,
    ObservationKind,
    SizeBoundPayload,
)
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.failures import AcceptedNegativeData, AcceptServerError, ContentTypeServerError, FailureGroup
from schemathesis.core.file_samples import FILE_SAMPLES, file_extension
from schemathesis.core.parameters import LOCATION_TO_CONTAINER, ParameterLocation
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.drivers import build_coverage_generator
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.meta import (
    MEDIA_TYPE_PROBES,
    REQUEST_SHAPE_PROBES,
    ComponentInfo,
    CoverageScenario,
    TestPhase,
)
from schemathesis.generation.overrides import Override
from schemathesis.openapi.checks import RejectedPositiveData
from schemathesis.specs.openapi.checks import negative_data_rejection, positive_data_acceptance
from schemathesis.specs.openapi.coverage._schema import OVERSIZED_STRING_LENGTH
from schemathesis.specs.openapi.coverage._wire import quote_path_parameter
from schemathesis.transport.prepare import prepare_request
from schemathesis.transport.requests import REQUESTS_TRANSPORT
from schemathesis.transport.serialization import Binary
from test.specs.openapi.coverage.helpers import (
    ALL_MODES,
    DEFAULT_RESPONSES,
    assert_bodies,
    assert_coverage,
    assert_negative_coverage,
    assert_positive_coverage,
    body_mode,
    body_operation,
    body_validator,
    build_operation,
    build_schema,
    collect_cases,
    collect_coverage_cases,
    generate_hooked_cases,
    iter_cases,
    optimized_body_schema,
    run_negative_test,
    run_positive_test,
    run_test,
    scenario_cases,
)
from test.utils import assert_requests_call, check_context, lone_surrogate_operation

OVERSIZED = "a" * OVERSIZED_STRING_LENGTH


class AnyNumber:
    def __eq__(self, value: object, /) -> bool:
        return not isinstance(value, bool) and isinstance(value, ((int, float)))


@dataclass
class Pattern:
    _pattern: str

    def __eq__(self, value: object, /) -> bool:
        return bool(isinstance(value, str) and re.match(self._pattern, value))


POSITIVE_CASES = [
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "0000"}, "body": {"j-prop": 0}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "9223372036854775808", "q2": "000"}, "body": {"j-prop": 0}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "6", "q2": "000"}, "body": {"j-prop": 0}},
    {"headers": {"h1": "5", "h2": "00"}, "query": {"q1": "5", "q2": "000"}, "body": {"j-prop": 0}},
    {"headers": {"h1": "4", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"j-prop": 0}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"x-prop": OVERSIZED}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"x-prop": Pattern(".+")}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"x-prop": Pattern(".+")}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"j-prop": 2**63}},
    {"headers": {"h1": "5", "h2": "000"}, "query": {"q1": "5", "q2": "000"}, "body": {"j-prop": 0}},
]
MIXED_CASES = [
    # Missing required body
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}},
    {"query": {"q1": "5"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": ["000", "000"]}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": ["5", "5"], "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "00"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "0"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "0000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "4", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": ["null", "null"], "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "AAA", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "null", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "true", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "0.5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "9223372036854775808", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "6", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "0000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "null,null"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "null"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "true"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "00"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "6", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "{}", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "null,null", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "AAA", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "null", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "true", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "0.5", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "4", "h2": "000"}, "body": {"j-prop": 0}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": [None, None]},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": True},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": 0.5},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": 0},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"x-prop": OVERSIZED}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"x-prop": "00"}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"x-prop": "0"}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": {}}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": [None, None]}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": "AAA"}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": None}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": False}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": AnyNumber()}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": [None, None]},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": "AAA"},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": False},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": 0},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 2**63}},
    {"query": {"q1": "5", "q2": "000"}, "headers": {"h1": "5", "h2": "000"}, "body": {"j-prop": 0}},
]


@pytest.mark.parametrize(
    ("methods", "expected"),
    [
        (
            [GenerationMode.POSITIVE],
            POSITIVE_CASES,
        ),
        (
            [GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
            MIXED_CASES,
        ),
    ],
)
def test_phase(ctx, methods, expected):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "q1", {"type": "integer", "minimum": 5}),
            ctx.openapi.parameter("query", "q2", {"type": "string", "minLength": 3}),
            ctx.openapi.parameter("header", "h1", {"type": "integer", "maximum": 5}),
            ctx.openapi.parameter("header", "h2", {"type": "string", "maxLength": 3}),
        ],
        {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"j-prop": {"type": "integer"}},
                        "required": ["j-prop"],
                    },
                },
                "application/xml": {
                    "schema": {
                        "type": "object",
                        "properties": {"x-prop": {"type": "string"}},
                        "required": ["x-prop"],
                    },
                },
            },
        },
    )
    assert_coverage(schema, methods, expected)


def test_phase_no_body(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "q1", {"type": "integer", "minimum": 5}),
        ],
    )
    assert_positive_coverage(
        schema, [{"query": {"q1": "9223372036854775808"}}, {"query": {"q1": "6"}}, {"query": {"q1": "5"}}]
    )


def test_with_example(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "q1", {"type": "string", "example": "secret"}),
        ],
    )
    assert_positive_coverage(schema, [{"query": {"q1": "secret"}}])


EXPECTED_EXAMPLES = [
    {"query": {"q1": "A1", "q2": "9223372036854775808"}},
    {"query": {"q1": "A1", "q2": "20"}},
    {"query": {"q1": "B2", "q2": "10"}},
    {"query": {"q1": "A1", "q2": "10"}},
]


def test_with_examples_openapi_3(ctx):
    schema = build_schema(
        ctx,
        [
            {
                "name": "q1",
                "in": "query",
                "schema": {"type": "string"},
                "required": True,
                "examples": {
                    "first": {"value": "A1"},
                    "second": {"value": "B2"},
                },
            },
            {
                "name": "q2",
                "in": "query",
                "schema": {"type": "integer"},
                "required": True,
                "examples": {
                    "first": {"value": 10},
                    "second": {"value": 20},
                },
            },
        ],
    )
    assert_positive_coverage(schema, EXPECTED_EXAMPLES)


REFERENCED_EXAMPLES = {"first": {"$ref": "#/components/examples/Special"}, "second": {"value": "inline"}}


def test_with_referenced_examples(ctx):
    kwargs = {
        "parameters": [
            {
                "name": "q1",
                "in": "query",
                "schema": {"type": "string"},
                "required": True,
                "examples": REFERENCED_EXAMPLES,
            }
        ]
    }
    schema = build_schema(
        ctx, **kwargs, version="3.0.2", components={"examples": {"Special": {"value": "special-ref"}}}
    )
    assert_positive_coverage(schema, [{"query": {"q1": "inline"}}, {"query": {"q1": "special-ref"}}])


def test_with_optional_parameters(ctx):
    schema = build_schema(
        ctx,
        [
            {"name": "q1", "in": "query", "schema": {"type": "string"}, "required": True, "example": "A1"},
            {"name": "q2", "in": "query", "schema": {"type": "integer"}, "required": False, "example": 10},
            {"name": "q3", "in": "query", "schema": {"type": "integer"}, "required": False, "example": 15},
            {"name": "q4", "in": "query", "schema": {"type": "integer"}, "required": False, "example": 20},
        ],
    )
    assert_positive_coverage(
        schema,
        [
            {
                "query": {
                    "q1": "A1",
                    "q2": "10",
                    "q3": "15",
                },
            },
            {
                "query": {
                    "q1": "A1",
                    "q4": "20",
                },
            },
            {
                "query": {
                    "q1": "A1",
                    "q3": "15",
                },
            },
            {
                "query": {
                    "q1": "A1",
                    "q2": "10",
                },
            },
            {
                "query": {
                    "q1": "A1",
                },
            },
            {"query": {"q1": "A1", "q2": "10", "q3": "15", "q4": "9223372036854775808"}},
            {"query": {"q1": "A1", "q2": "10", "q3": "9223372036854775808", "q4": "20"}},
            {"query": {"q1": "A1", "q2": "9223372036854775808", "q3": "15", "q4": "20"}},
            {
                "query": {
                    "q1": "A1",
                    "q2": "10",
                    "q3": "15",
                    "q4": "20",
                },
            },
        ],
    )


def test_optional_parameter_without_a_positive_value_stays_out_of_positive_cases(ctx):
    parameters = [
        ctx.openapi.parameter("query", "key", {"type": "integer", "minimum": 5, "maximum": 1}, required=None),
        ctx.openapi.parameter("query", "page", {"type": "boolean"}, required=None),
    ]
    operation = build_operation(ctx, parameters, body={"type": "boolean"})
    assert {
        case.meta.generation.mode
        for case in iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
        if "key" in (case.query or {})
    } == {GenerationMode.NEGATIVE}


def test_examples_do_not_leak_into_parameter_or_top_level_body_schemas(ctx):
    operation = ctx.openapi.load_operation(
        "POST /foo/{id}",
        {
            "parameters": [
                {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}, "example": 5},
                ctx.openapi.parameter("query", "q", {"type": "string"}, required=None),
            ],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object"}, "example": {"a": 3}}},
            },
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {"application/json": {"schema": {"type": "object"}, "example": {"q": "seen"}}},
                }
            },
        },
    )
    assert [
        (case.path_parameters, case.query, case.body) for case in iter_cases(operation, GenerationMode.POSITIVE)
    ] == [
        ({"id": "5"}, {"q": "seen"}, {"a": 3}),
        ({"id": "9223372036854775808"}, {"q": "seen"}, {"a": 3}),
    ]
    assert [parameter.unoptimized_schema for parameter in operation.iter_parameters()] == [
        {"type": "integer"},
        {"type": "string"},
    ]
    assert [body.unoptimized_schema for body in operation.body] == [{"type": "object"}]


def test_negative_json_sequence_bodies_read_as_invalid_streams(ctx):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {"application/jsonl": {"itemSchema": {"type": "integer"}}}},
        },
        version="3.2.0",
    )
    validator = jsonschema_rs.validator_for({"type": "array", "items": {"type": "integer"}})
    streams = [
        parse_json_sequence(REQUESTS_TRANSPORT.serialize_case(case)["data"], case.media_type)
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.body is not NOT_SET
    ]
    assert streams
    assert [stream for stream in streams if validator.is_valid(stream)] == []


RECORD = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ({"application/jsonl": {"itemSchema": RECORD}}, []),
        ({"application/jsonl": {"itemSchema": {"enum": [b"\x00", 1]}}}, ["Missing request body"]),
    ],
    ids=["jsonl", "yaml-binary-schema"],
)
def test_missing_json_sequence_body_is_the_empty_stream(ctx, content, expected):
    # An empty sequence serializes to no content, so a missing body is a valid request when the schema allows it.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {"requestBody": {"required": True, "content": content}},
        version="3.2.0",
    )
    assert [
        case.meta.phase.data.description
        for case in scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.MISSING_PARAMETER)
    ] == expected


def test_positive_form_fields_are_never_null(ctx):
    # A form field has no text form for null: the text "null" is a string.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"a": {"anyOf": [{"type": "integer", "enum": [1]}, {"type": "null"}]}}},
        media_type="application/x-www-form-urlencoded",
        version="3.1.0",
    )
    assert [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)] == [{"a": 1}]


def test_positive_path_parameters_are_never_null(ctx):
    # A path segment has no text form for null: the text "null" is a string.
    operation = ctx.openapi.load_operation(
        "GET /items/{a}",
        {
            "parameters": [
                ctx.openapi.parameter("path", "a", {"anyOf": [{"type": "integer", "enum": [1]}, {"type": "null"}]})
            ],
        },
        version="3.1.0",
    )
    assert {case.path_parameters["a"] for case in iter_cases(operation, GenerationMode.POSITIVE)} == {"1"}


def test_with_example_openapi_3(ctx):
    schema = build_schema(
        ctx,
        [
            {"name": "q1", "in": "query", "schema": {"type": "string"}, "required": True, "example": "A1"},
            {"name": "q2", "in": "query", "schema": {"type": "integer"}, "required": True, "example": 10},
        ],
    )
    assert_positive_coverage(
        schema,
        [
            {"query": {"q1": "A1", "q2": "9223372036854775808"}},
            {
                "query": {
                    "q1": "A1",
                    "q2": "10",
                },
            },
        ],
    )


def test_with_response_example_openapi_3(ctx):
    schema = build_schema(
        ctx,
        parameters=[ctx.openapi.parameter("path", "itemId", {"type": "string"})],
        responses={
            "200": {
                "description": "",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Item"},
                        "examples": {
                            "Example1": {"value": {"id": "123456"}},
                            "Example2": {"value": {"itemId": "456789"}},
                        },
                    }
                },
            }
        },
        path="/items/{itemId}/",
        method="get",
        components={"schemas": {"Item": {"properties": {"id": {"type": "string"}}}}},
    )
    assert_positive_coverage(
        schema,
        [
            {
                "path_parameters": {
                    "itemId": "456789",
                },
            },
            {
                "path_parameters": {
                    "itemId": "123456",
                },
            },
        ],
        path=("/items/{itemId}/", "get"),
    )


@pytest.mark.parametrize(
    ["first", "second"],
    [
        (
            {
                "first": {"value": "A1"},
                "second": {"value": "B2"},
            },
            {
                "first": {"value": 10},
                "second": {"value": 20},
            },
        ),
        (
            ["A1", "B2"],
            [10, 20],
        ),
    ],
)
def test_with_examples_openapi_2(ctx, first, second):
    schema = build_schema(
        ctx,
        [
            {
                "name": "q1",
                "in": "query",
                "type": "string",
                "required": True,
                "x-examples": first,
            },
            {
                "name": "q2",
                "in": "query",
                "type": "integer",
                "required": True,
                "x-examples": second,
            },
        ],
        version="2.0",
    )
    assert_positive_coverage(schema, EXPECTED_EXAMPLES)


def test_property_example_wrong_type_is_not_used(ctx):
    # Schema where 'tags' declares type=string but its example is an array.
    # The coverage phase must not use the invalid example as a const; it should
    # fall back to generating a valid string so that every positive case passes
    # schema validation.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "tags": {"type": "string", "example": ["tag1", "tag2"]},
            },
            "required": ["name"],
        },
        positive=True,
    )


def test_non_numeric_default_of_integer_is_not_sent(ctx):
    parameters = [ctx.openapi.parameter("query", "q", {"type": "integer", "default": b"y"}, required=None)]
    operation = build_operation(ctx, parameters)
    cases = collect_cases(operation, GenerationMode.POSITIVE)
    assert cases
    assert all(case.query.get("q") != b"y" for case in cases)


BINARY_KEYWORDS_SCHEMA = """
openapi: 3.0.2
info: {title: t, version: "1"}
paths:
  /query:
    get:
      parameters:
        - {name: day, in: query, required: true, schema: {type: string, format: date, default: !!binary enp6}}
      responses: {"200": {description: OK}}
  /header:
    get:
      parameters:
        - {name: X-Count, in: header, required: true, schema: {type: integer, default: !!binary eA==}}
      responses: {"200": {description: OK}}
  /form:
    post:
      requestBody:
        required: true
        content:
          application/x-www-form-urlencoded:
            schema:
              type: object
              required: [value]
              properties: {value: {type: string, default: !!binary enp6}}
      responses: {"200": {description: OK}}
  /json:
    post:
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [value]
              properties: {value: {type: string, example: !!binary enp6, enum: [!!binary enp6, valid]}}
      responses: {"200": {description: OK}}
"""


def test_yaml_binary_keyword_values_do_not_break_coverage(ctx, tmp_path, app_runner):
    path = tmp_path / "openapi.yaml"
    path.write_text(BINARY_KEYWORDS_SCHEMA)
    app = Flask(__name__)
    app.add_url_rule("/<path:anything>", "any", lambda anything: ("", 200), methods=["GET", "POST"])
    schema = schemathesis.openapi.from_path(path)
    schema.config.update(base_url=app_runner.openapi_url(app, path=""))
    schema.config.checks.update(included_check_names=["not_a_server_error"])
    schema.config.phases.update(phases=["coverage"])
    errors = [
        event.value
        for event in schemathesis.engine.from_schema(schema).execute()
        if isinstance(event, schemathesis.engine.events.NonFatalError)
    ]
    assert errors == []


@pytest.mark.parametrize("mode", list(GenerationMode))
@pytest.mark.parametrize(
    "annotation",
    [
        {"description": "Smile \ud83d"},
        {"x-notes": [{"Smile \ud83d": 1}]},
    ],
    ids=["description", "extension"],
)
def test_lone_surrogate_in_annotation_keeps_every_case(ctx, annotation, mode):
    # `json.loads` reads an emoji cut in half as a lone surrogate, which the validator can not read.
    def values(extra):
        text = {"type": "string", "minLength": 2, **extra}
        cases = []
        for value_schema in (text, {"anyOf": [text, {"type": "integer"}]}):
            cases.extend(iter_cases(lone_surrogate_operation(ctx, "query", value_schema), mode))
        return [case.query for case in cases]

    assert values(annotation) == values({})


@pytest.mark.parametrize("mode", list(GenerationMode))
@pytest.mark.parametrize("location", ["query", "body"])
@pytest.mark.parametrize(
    "value_schema",
    [
        {"type": "string", "enum": ["\ud800", "a"]},
        {"anyOf": [{"type": "string", "enum": ["\ud800"]}, {"type": "integer"}]},
    ],
    ids=["enum", "enum-in-any-of"],
)
def test_lone_surrogate_in_constraint_is_reported(ctx, value_schema, location, mode):
    operation = lone_surrogate_operation(ctx, location, value_schema)
    with pytest.raises(InvalidSchema, match="surrogates not allowed") as exc:
        iter_cases(operation, mode)
    assert (exc.value.path, exc.value.method) == ("/foo", "post")


NON_JSON_DATE = datetime.date(2020, 1, 1)


@pytest.mark.parametrize(
    "version",
    ["2.0", "3.0.2"],
)
@pytest.mark.parametrize("location", ["query", "body"])
@pytest.mark.parametrize(
    ("value_schema", "expected"),
    [
        ({"type": "string", "default": NON_JSON_DATE}, "date"),
        ({"type": "string", "example": NON_JSON_DATE}, "date"),
        ({"type": "string", "enum": [b"a", NON_JSON_DATE]}, "date"),
    ],
    ids=["default", "example", "enum-with-bytes"],
)
def test_non_json_value_in_schema_is_reported(ctx, value_schema, expected, location, version):
    # A schema built in Python can hold values that JSON has no form for.
    if location == "query":
        definition = value_schema if version == "2.0" else {"schema": value_schema}
        operation = build_operation(ctx, [{"name": "value", "in": "query", **definition}], version=version)
    else:
        body = {"type": "object", "properties": {"value": value_schema}, "required": ["value"]}
        operation = body_operation(ctx, body, version=version)
    with pytest.raises(InvalidSchema, match=f"Unsupported type: '{expected}'") as exc:
        iter_cases(operation, *ALL_MODES)
    assert (exc.value.path, exc.value.method) == ("/foo", "post")


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_non_json_value_in_negated_branch_is_reported(ctx, keyword):
    branches = [{"type": "string", "default": NON_JSON_DATE}, {"type": "integer"}]
    operation = body_operation(ctx, {keyword: branches})
    with pytest.raises(InvalidSchema, match="Unsupported type: 'date'"):
        iter_cases(operation, GenerationMode.NEGATIVE)


def test_binary_array_near_max_items_does_not_break_coverage(ctx, app_runner):
    raw_schema = build_schema(
        ctx, body={"type": "array", "maxItems": 500, "items": {"type": "string", "format": "binary"}}
    )
    app = ctx.openapi.make_permissive_flask_app(raw_schema)
    schema = ctx.openapi.from_full_schema(raw_schema)
    schema.config.update(base_url=app_runner.openapi_url(app, path=""))
    schema.config.checks.update(included_check_names=["not_a_server_error"])
    schema.config.phases.update(phases=["coverage"])
    cases = []

    @schemathesis.hook
    def before_call(context, case, **kwargs):
        cases.append(case)

    errors = [
        event.value
        for event in schemathesis.engine.from_schema(schema).execute()
        if isinstance(event, schemathesis.engine.events.NonFatalError)
    ]
    assert errors == []
    assert cases


@pytest.mark.parametrize(
    "body",
    [
        {"type": "array", "contains": {"type": "integer"}, "minContains": 5},
        {
            "type": "array",
            "items": {"type": ["integer", "string"]},
            "minItems": 6,
            "maxItems": 6,
            "contains": {"type": "integer"},
            "minContains": 4,
        },
        {"type": "array", "minItems": 5, "maxItems": 5, "contains": {"type": "integer"}, "maxContains": 2},
        {
            "type": "array",
            "items": {"enum": [1, 2, "a", "b"]},
            "minItems": 4,
            "maxItems": 4,
            "contains": {"type": "integer"},
            "maxContains": 1,
        },
        {
            "type": "array",
            "items": {"type": "null"},
            "contains": {"type": "null"},
            "minContains": 0,
            "maxContains": 0,
        },
        {"type": "array", "contains": {"type": "integer"}, "allOf": [{"minContains": 0}]},
        {
            "type": "array",
            "contains": {"type": "integer"},
            "allOf": [{"contains": {"type": "integer"}, "minContains": 0}],
        },
        {
            "type": "object",
            "properties": {
                "a": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 2,
                    "maxItems": 6,
                    "not": {"contains": {"type": "integer"}, "minContains": 2, "maxContains": 5},
                }
            },
            "required": ["a"],
        },
    ],
    ids=[
        "no-min-items",
        "at-max-items",
        "max-contains-no-items",
        "enum-items",
        "zero-max-contains",
        "all-of-min-contains-without-contains",
        "all-of-contains-with-other-bounds",
        "forbidden-match-count",
    ],
)
def test_positive_arrays_honor_contains(ctx, body):
    # A positive array must keep its `contains` match count within `minContains`/`maxContains`.
    collect_coverage_cases(ctx, body, positive=True, version="3.1.0")


CONTAINS_WITH_REFERENCE = {
    "type": "object",
    "properties": {"a": {"type": "null"}},
    "additionalProperties": {"$ref": "#/components/schemas/Item"},
    "patternProperties": {"^a": {"type": "null"}},
}


def test_positive_arrays_honor_contains_with_references(ctx):
    operation = body_operation(
        ctx,
        {"type": "array", "prefixItems": [{"type": "null"}, {}], "contains": CONTAINS_WITH_REFERENCE, "maxContains": 1},
        version="3.1.0",
        components={"schemas": {"Item": {"type": "null"}}},
    )
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True)


def test_positive_arrays_reach_max_items_for_patterned_strings_with_min_length(ctx):
    # Strings the pattern lets be empty must still fill every slot of a 50-item array.
    body = {
        "type": "array",
        "minItems": 1,
        "maxItems": 50,
        "items": {"type": "string", "pattern": "^(?!aws:)[a-z]*$", "minLength": 1, "maxLength": 128},
    }

    assert {len(case.body) for case in collect_coverage_cases(ctx, body, positive=True)} >= {49, 50}


@pytest.mark.parametrize(
    "pattern",
    ["^\\p{Lu}+$", "^[^\\p{L}]+$", "^[\\p{L}\\p{Zs}]+$", "^\\p{Hiragana}+\\P{L}$"],
    ids=["property", "negated-class", "class", "excluded-elsewhere"],
)
def test_unicode_property_pattern_length_boundaries(ctx, pattern):
    body = {"type": "string", "pattern": pattern, "minLength": 3, "maxLength": 10}

    assert {len(case.body) for case in collect_coverage_cases(ctx, body, positive=True)} >= {3, 4, 9, 10}
    scenarios = {case.meta.phase.data.scenario for case in collect_coverage_cases(ctx, body)}
    assert scenarios >= {
        CoverageScenario.INVALID_PATTERN,
        CoverageScenario.STRING_BELOW_MIN_LENGTH,
        CoverageScenario.STRING_ABOVE_MAX_LENGTH,
    }


def test_positive_oversized_strings_only_for_unbounded_body_strings(ctx):
    body = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "code": {"type": "string", "maxLength": 5},
            "id": {"type": "string", "format": "uuid"},
            "slug": {"type": "string", "pattern": "^[a-z]+$"},
            "kind": {"type": "string", "enum": ["a", "b"]},
        },
    }

    oversized = {
        key
        for case in collect_coverage_cases(ctx, body, positive=True)
        if isinstance(case.body, dict)
        for key, value in case.body.items()
        if isinstance(value, str) and len(value) > 65535
    }

    assert oversized == {"name"}


def test_negative_strings_just_outside_length_bounds_match_lookahead_patterns(ctx):
    pattern = r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?!.*[@'\\\"/])[a-zA-Z0-9\S]*$"
    # Password rules: random strings of the boundary length almost never hold every required character class.
    body = {"type": "string", "pattern": pattern, "minLength": 8, "maxLength": 32}

    lengths = {
        len(case.body)
        for case in collect_coverage_cases(ctx, body)
        if isinstance(case.body, str) and re.search(pattern, case.body)
    }

    assert {7, 33} <= lengths


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"^(?=.*\d).*$", {8, 9, 31, 32}),
        (r"^(?=.*[A-Z])(?=.*[a-z])(?=.*\d).{8,}$", {8, 9, 31, 32}),
        (r"^(?=[a-z]*\d)[a-z\d]*$", {8, 9, 31, 32}),
        (r"^(?=.*\d)[a-z\d]*[a-z]$", {8, 9, 31, 32}),
        # Pairs of characters have no match of an odd length.
        (r"^(?=.*\d)(?:[a-z\d][a-z\d])+$", {8, 32}),
    ],
    ids=["any-character", "password", "class-prefix", "trailing-class", "group"],
)
def test_positive_strings_reach_length_bounds_of_lookahead_patterns(ctx, pattern, expected):
    body = {"type": "string", "pattern": pattern, "minLength": 8, "maxLength": 32}

    values = [case.body for case in collect_coverage_cases(ctx, body, positive=True)]

    assert [value for value in values if not re.search(pattern, value)] == []
    assert {len(value) for value in values} == expected


def test_positive_arrays_keep_sibling_items_beside_prefix_items(ctx):
    body = {
        "allOf": [
            {"type": "array", "items": {"type": "integer", "minimum": 5}},
            {"type": "array", "prefixItems": [{"type": "integer"}], "minItems": 1},
        ]
    }
    # An `items` branch still checks the positions a sibling branch's `prefixItems` lists.
    assert collect_coverage_cases(ctx, body, positive=True, version="3.1.0")


def test_positive_arrays_cover_disjoint_contains_branches(ctx):
    body = {
        "allOf": [
            {"type": "array", "contains": {"type": "integer"}},
            {"type": "array", "contains": {"type": "string"}},
        ]
    }
    # Two `contains` each want their own matching item, not one item matching both.
    operation = body_operation(ctx, body, version="3.1.0")
    validator = jsonschema_rs.Draft202012Validator(body)

    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE) if case.body is not NOT_SET]

    assert bodies, "No positive bodies generated"
    assert [value for value in bodies if not validator.is_valid(value)] == []


def test_positive_objects_honor_dependencies(ctx):
    body = {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        "required": ["a"],
        "dependentRequired": {"a": ["b"]},
    }
    # A present property that triggers a dependency must not be emitted without its dependents.
    collect_coverage_cases(ctx, body, positive=True, version="3.1.0")


def test_positive_objects_honor_dependencies_behind_references(ctx):
    # The dependent object comes through a reference and holds a referenced property itself.
    schemas = {
        "Change": {
            "type": "object",
            "required": ["attributes"],
            "properties": {"attributes": {"$ref": "#/components/schemas/Attributes"}},
        },
        "Attributes": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "translations": {"type": "object"},
                "kind": {"$ref": "#/components/schemas/Kind"},
            },
            "dependentRequired": {"translations": ["name"]},
        },
        "Kind": {"enum": ["a", "b"]},
    }
    body = {"$ref": "#/components/schemas/Change"}
    operation = body_operation(ctx, body, version="3.1.0", components={"schemas": schemas})
    validator = jsonschema_rs.Draft202012Validator({**body, "components": {"schemas": schemas}})

    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE) if case.body is not NOT_SET]

    assert bodies, "No positive bodies generated"
    assert [value for value in bodies if not validator.is_valid(value)] == []


def test_positive_bodies_through_alias_components(ctx):
    target = {"properties": {"x": {"type": "integer"}}, "required": ["x"], "additionalProperties": False}

    # A component that only points at another one generates exactly what the target generates.
    def positive_bodies(name, schemas):
        body = {
            "type": "object",
            "properties": {
                "p": {"$ref": f"#/components/schemas/{name}"},
                "q": {"anyOf": [{"$ref": f"#/components/schemas/{name}"}, {"type": "boolean"}]},
            },
            "required": ["p"],
        }
        operation = body_operation(ctx, body, version="3.1.0", components={"schemas": schemas})
        return {
            json.dumps(case.body, sort_keys=True)
            for case in collect_cases(operation, GenerationMode.POSITIVE)
            if case.body is not NOT_SET
        }

    assert positive_bodies("Alias", {"Target": target, "Alias": {"$ref": "#/components/schemas/Target"}}) == (
        positive_bodies("Target", {"Target": target})
    )


def test_positive_bodies_through_cyclic_alias_components(ctx):
    schemas = {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}}
    body = {"type": "object", "properties": {"p": {"$ref": "#/components/schemas/A"}}, "required": ["p"]}
    operation = body_operation(ctx, body, version="3.1.0", components={"schemas": schemas})

    assert [case.body for case in collect_cases(operation, GenerationMode.POSITIVE)] == [{"p": None}]


def test_positive_nullable_enum_omits_null(ctx):
    # A nullable type paired with an `enum` that lacks null still forbids null.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "properties": {"status": {"type": ["string", "null"], "enum": ["active", "archived"]}},
            "required": ["status"],
        },
        positive=True,
        version="3.1.0",
    )


def test_coverage_negative_nullable_property_does_not_use_null_for_incorrect_type(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["note"],
            "properties": {"note": {"type": "string", "nullable": True}},
        },
        path="/items",
    )

    cases = scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.INCORRECT_TYPE)
    mutated_values = [case.body["note"] for case in cases if isinstance(case.body, dict) and "note" in case.body]

    assert mutated_values, "Expected incorrect_type cases for the nullable property"
    assert None not in mutated_values
    assert any(not isinstance(value, str) for value in mutated_values)
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, cases=cases)


def test_mixed_type_keyword(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "query",
                "key",
                {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["a", "b"],
                        "additionalProperties": False,
                    },
                },
                required=False,
            ),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            {
                "query": {"key": [["null", "null"]]},
            },
            {
                "query": {"key": "AAA"},
            },
            {
                "query": {"key": "null"},
            },
            {
                "query": {"key": "true"},
            },
            {
                "query": {"key": "0.5"},
            },
            {
                "query": {"key": "0"},
            },
        ],
    )


def test_negative_type_violations_for_enum_property_under_allof(ctx):
    # `allOf` canonicalisation drops `type` from `{type, enum}` properties; the engine must
    # still emit type-violation negatives for those properties in mixed-mode coverage.
    schema = build_schema(
        ctx,
        body={
            "allOf": [
                {"type": "object"},
                {
                    "type": "object",
                    "required": ["color"],
                    "properties": {
                        "color": {"type": "string", "enum": ["red", "blue"]},
                    },
                },
            ],
        },
    )
    assert_coverage(
        schema,
        [GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
        [
            # Missing required body
            {},
            {"body": [None, None]},
            {"body": "AAA"},
            {},
            {"body": False},
            {"body": 0},
            {"body": {}},
            {"body": {"color": "AAA"}},
            {"body": {"color": {}}},
            {"body": {"color": [None, None]}},
            {"body": {"color": None}},
            {"body": {"color": False}},
            {"body": {"color": 0}},
            {"body": {"color": "blue"}},
            {"body": {"color": "red"}},
        ],
    )


def test_negative_per_property_emitted_when_inflated_template_unsatisfiable(ctx):
    # One unsatisfiable optional property must not silence per-property negatives on the others.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "format": {"enum": ["json", "xml"], "type": "string"},
                "unsat": {"type": "integer", "minimum": 10, "maximum": 5},
            },
        },
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
    enum_invalid = [
        c.body
        for c in cases
        if isinstance(c.body, dict)
        and "format" in c.body
        and c.body["format"] not in ("json", "xml")
        and c.meta.generation.mode == GenerationMode.NEGATIVE
    ]
    assert enum_invalid, (
        f"Expected a negative case with an invalid 'format' enum value; got bodies: {[c.body for c in cases]}"
    )


def test_positive_oneof_number_branch_covered_when_example_pins_string(ctx):
    # Spec example "5xx" satisfies the string branch but not the number branch; without a
    # baseline fallback the number branch yields no positive case and `/oneOf/0/type` ends
    # up as `needs_valid` even though the schema is satisfiable.
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "query",
                "statusCode",
                {
                    "examples": ["5xx"],
                    "oneOf": [{"type": "number"}, {"type": "string"}],
                },
                required=False,
            ),
        ],
    )
    assert_coverage(
        schema,
        [GenerationMode.POSITIVE],
        [
            {"query": {"statusCode": "5xx"}},
            {"query": {"statusCode": "9223372036854775808"}},
            {"query": {"statusCode": "0"}},
        ],
    )


def test_positive_oneof_query_array_and_string_both_reach_valid(ctx):
    # Without a non-empty bare string the wire form `?domain=` matches the array branch too,
    # so the string branch never reaches `valid` in tools that match by serialized form.
    operation = build_operation(
        ctx,
        [
            ctx.openapi.parameter(
                "query",
                "domain",
                {
                    "oneOf": [
                        {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                        {"type": "string"},
                    ],
                },
                required=False,
            ),
        ],
        method="get",
    )
    values = [
        case.query.get("domain")
        for case in collect_cases(operation, GenerationMode.POSITIVE, generate_duplicate_query_parameters=False)
        if case.meta.phase.data.scenario != CoverageScenario.UNSPECIFIED_HTTP_METHOD
    ]

    has_non_empty_bare_string = any(isinstance(v, str) and v for v in values)
    has_array = any(isinstance(v, list) for v in values)
    assert has_non_empty_bare_string and has_array, (
        f"Each oneOf branch must yield at least one positive case; got {values!r}"
    )


def test_no_redundant_type_violations_for_enum_string_property_in_multipart(ctx):
    # Multipart stringifies every value, so non-strings for a string-typed property
    # collapse into the enum negation already emitted.
    schema = build_schema(
        ctx,
        body={
            "type": "object",
            "required": ["color"],
            "properties": {
                "color": {"type": "string", "enum": ["red", "blue"]},
            },
        },
        media_type="multipart/form-data",
    )
    assert_coverage(
        schema,
        [GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
        [
            # Missing required body
            {},
            {"body": {"color": "AAA"}},
            {"body": {}},
            {"body": {"color": "blue"}},
            {"body": {"color": "red"}},
        ],
    )


def test_below_min_items_negative_emitted_when_array_schema_has_examples(ctx):
    # Array schemas with `minItems > 0` and a sibling `examples` (or `example`/`default`)
    # must still emit an empty-array negative — generation used to short-circuit on the
    # spec-declared example and skip the constraint-violating shape.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/Item"},
                    "minItems": 1,
                    "maxItems": 50,
                    "examples": [[{"id": "a"}]],
                },
            },
        },
        components={
            "schemas": {
                "Item": {"type": "object", "properties": {"id": {"type": "string"}}},
            },
        },
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    empty_array = [c for c in cases if isinstance(c.body, dict) and c.body.get("items") == []]
    assert empty_array and all(
        c.meta.phase.data.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS for c in empty_array
    ), [c.body for c in cases]


def test_negative_patterns(ctx):
    schema = build_schema(
        ctx,
        body={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 10,
                    "pattern": "^[a-zA-Z0-9-_]+$",
                },
            },
            "required": ["name"],
        },
    )
    assert_negative_coverage(
        schema,
        [
            # Missing required body
            {},
            {
                "body": {},
            },
            {
                "body": {
                    # Arbitrary text that does not match the pattern, drawn within the length bounds.
                    "name": Pattern("(?s)^.{3,10}$"),
                },
            },
            {
                "body": {
                    "name": "00000000000",
                },
            },
            {
                "body": {
                    "name": "00",
                },
            },
            {
                "body": {
                    "name": {},
                },
            },
            {
                "body": {
                    "name": [None, None],
                },
            },
            {
                "body": {
                    "name": None,
                },
            },
            {
                "body": {
                    "name": False,
                },
            },
            {
                "body": {
                    "name": 0,
                },
            },
            {
                "body": [None, None],
            },
            {
                "body": "AAA",
            },
            {},
            {
                "body": False,
            },
            {
                "body": 0,
            },
        ],
    )


def test_strings_stay_within_configured_codec(ctx):
    patterned = {"type": "string", "minLength": 3, "pattern": "^[^a]+$"}
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "parameters": [ctx.openapi.parameter("query", "q", patterned)],
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"n": patterned}, "required": ["n"]}
            ),
            "responses": DEFAULT_RESPONSES,
        },
        config=SchemathesisConfig.from_dict({"generation": {"codec": "ascii"}}),
    )
    for case in iter_cases(operation, *ALL_MODES):
        sent = json.dumps([case.query, case.body], ensure_ascii=False, default=str)
        assert sent.isascii(), f"{case.meta.phase.data.description}: {sent!r}"


def test_header_and_cookie_values_avoid_excluded_characters(ctx):
    parameters = [
        ctx.openapi.parameter(location, f"X-{name}", schema)
        for location in ("header", "cookie")
        for name, schema in (
            ("Sized", {"type": "string", "minLength": 3}),
            ("Patterned", {"type": "string", "minLength": 3, "pattern": "^[0-9a-z]+$"}),
        )
    ]
    operation = ctx.openapi.load_operation(
        "GET /foo",
        {"parameters": parameters, "responses": DEFAULT_RESPONSES},
        config=SchemathesisConfig.from_dict({"generation": {"exclude-header-characters": "a0"}}),
    )
    for case in iter_cases(operation, *ALL_MODES):
        # Type mutations send fixed non-string literals such as `0`.
        if case.meta.phase.data.scenario == CoverageScenario.INCORRECT_TYPE:
            continue
        for container in (case.headers, case.cookies):
            for name, value in (container or {}).items():
                assert not set(str(value)) & {"a", "0"}, f"{case.meta.phase.data.description}: {name}={value!r}"


def test_invalid_format_header_avoids_excluded_characters_after_body(ctx):
    schema = {"type": "string", "format": "date", "minLength": 3}
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "parameters": [ctx.openapi.parameter("header", "X-Date", schema)],
            "requestBody": ctx.openapi.request_body(schema),
            "responses": DEFAULT_RESPONSES,
        },
        config=SchemathesisConfig.from_dict({"generation": {"exclude-header-characters": "0"}}),
    )
    headers = [
        case.headers["X-Date"]
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario == CoverageScenario.INVALID_FORMAT
        and case.meta.phase.data.parameter_location == ParameterLocation.HEADER
    ]
    assert len(headers) == 1
    assert "0" not in headers[0], headers


@pytest.mark.parametrize(
    ("schema", "excluded", "kept"),
    [({"enum": ["a,b", "c"]}, ",", "c"), ({"type": "integer", "enum": [0, 7]}, "0", "7")],
    ids=["separator", "digit"],
)
def test_header_values_avoid_excluded_characters(ctx, schema, excluded, kept):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "parameters": [ctx.openapi.parameter("header", "X-Tag", schema, required=True)],
            "requestBody": ctx.openapi.request_body({"type": "integer"}),
            "responses": DEFAULT_RESPONSES,
        },
        config=SchemathesisConfig.from_dict({"generation": {"exclude-header-characters": excluded}}),
    )
    headers = [
        case.headers["X-Tag"] for case in iter_cases(operation, *GenerationMode) if "X-Tag" in (case.headers or {})
    ]
    assert kept in headers
    assert [value for value in headers if excluded in value] == []


def test_header_without_sendable_enum_values_is_covered_by_its_only_negative(ctx):
    operation = ctx.openapi.load_operation(
        "GET /foo",
        {
            "parameters": [ctx.openapi.parameter("header", "X-Tag", {"type": "string", "enum": ["a"]})],
            "responses": DEFAULT_RESPONSES,
        },
        config=SchemathesisConfig.from_dict(
            {"generation": {"exclude-header-characters": string.ascii_letters + string.digits}}
        ),
    )
    assert [
        (case.meta.phase.data.scenario, case.meta.phase.data.parameter, case.headers)
        for case in iter_cases(operation, *ALL_MODES)
        if case.headers
    ] == [(CoverageScenario.INCORRECT_TYPE, "X-Tag", {"X-Tag": "{}"})]


def test_query_parameters_always_negative():
    # See GH-2900
    schema = {
        "openapi": "3.0.3",
        "paths": {
            "/password": {
                "get": {
                    "parameters": [
                        {
                            "name": "charset",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 256,
                                "pattern": "^[!\"#$%&'()*+,\\-./0-9:;<=>?@A-Z\\[\\\\\\]^_`a-z{|}~]+$",
                            },
                            "example": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
                        },
                        {
                            "name": "length",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer", "minimum": 1, "maximum": 4096, "default": 32},
                            "example": 16,
                        },
                        {
                            "name": "quantity",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 10},
                            "example": 2,
                        },
                    ],
                    "responses": {"default": {"description": "OK"}},
                }
            }
        },
    }

    assert_coverage(schema, [GenerationMode.NEGATIVE], ANY, ("/password", "get"))


def test_array_in_header_path_query(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("header", "X-API-Key-1", {"type": "number"}),
            ctx.openapi.parameter("query", "key", {"type": "number"}),
            ctx.openapi.parameter("path", "bar", {"type": "number"}),
        ],
        path="/foo/{bar}",
    )
    assert_negative_coverage(
        schema,
        [
            {"path_parameters": {"bar": "0"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": ["0", "0"]}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": ""}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": ["null", "null"]}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "AAA"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "null"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "true"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "{}"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "null,null"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "AAA"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "null"}},
            {"path_parameters": {"bar": "0"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "true"}},
            {"path_parameters": {"bar": "%20"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "null%2Cnull"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "AAA"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "null"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "0"}},
            {"path_parameters": {"bar": "true"}, "query": {"key": "0"}, "headers": {"X-API-Key-1": "0"}},
        ],
        path=("/foo/{bar}", "post"),
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_underspecified_path_parameters(ctx, cli, app_runner, snapshot_cli):
    # There should be no "Path parameter 'organization_id' is not defined"
    paths = {
        "/organizations/{organization_id}/": {
            "get": {
                "parameters": [ctx.openapi.parameter("path", "organization_id", {})],
                "responses": {"200": {"description": "Successful Response"}},
            }
        }
    }
    full_schema = ctx.openapi.build_schema(paths)
    app = ctx.openapi.make_permissive_flask_app(full_schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths)
    assert (
        cli.run(
            str(schema_path),
            f"--url={base_url}/api",
            "--phases=coverage",
        )
        == snapshot_cli
    )


def test_path_parameters_arent_missing(ctx, cli):
    # When `--mode=negative`, still generate path parameters if they can't be negated
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/organizations/{organization_id}/": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("path", "organization_id", {"type": "string"}),
                        ctx.openapi.parameter("query", "q", {"type": "integer", "minimum": 10}),
                    ],
                    "responses": {"200": {"description": "Successful Response"}},
                }
            }
        }
    )
    result = cli.run(
        str(schema_path),
        f"--url={api.base_url}/api",
        "--checks=not_a_server_error",
        "--phases=coverage",
        "--mode=negative",
    )
    assert result.exit_code == 0, result.stdout
    assert {request.path for request in api.requests} == {"/api/organizations/0/"}


@pytest.mark.filterwarnings("error")
def test_path_parameters_without_schema(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/{param}": {
                "put": {
                    "parameters": [
                        {
                            "name": "param",
                            "in": "path",
                            "x-custom": 0,
                        }
                    ],
                }
            }
        },
        version="2.0",
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--checks=not_a_server_error",
            "--phases=coverage",
            "--mode=negative",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2 m above gnd", "2%20m%20above%20gnd"),
        (".", "%2E"),
        ("..", "%2E%2E"),
    ],
)
def test_quote_path_parameter_space(value, expected):
    # GH-4252: coverage-phase path values must percent-encode spaces, not form-encode them
    assert quote_path_parameter(value) == expected


def test_parameters_only_negative_value_reaches_the_operations_own_method(ctx):
    # A parameter with exactly one negative value still gets a case of its own under the operation's method.
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "id", {"type": "string", "minLength": 1, "maxLength": 255}),
        ],
        path="/foo/{id}",
    )
    assert_negative_coverage(
        schema,
        [{"path_parameters": {"id": Pattern("0{256}$")}}],
        path=("/foo/{id}", "post"),
    )


def test_required_header(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("header", "X-API-Key-1", {"type": "string", "maxLength": 5}),
            ctx.openapi.parameter("header", "X-API-Key-2", {"type": "string", "maxLength": 5}),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            {"headers": {"X-API-Key-1": "00000"}},
            {"headers": {"X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "000000"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "null,null"}},
            {"headers": {"X-API-Key-1": "000000", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "null,null", "X-API-Key-2": "00000"}},
        ],
    )


def test_required_and_optional_headers(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("header", "X-API-Key-1", {"type": "string", "pattern": "^[0-9]{5}$"}),
            ctx.openapi.parameter("header", "X-API-Key-2", {"type": "string", "pattern": "^[0-9]{5}$"}, required=None),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            {"headers": {"X-API-Key-1": "00000", "x-schemathesis-unknown-property": "42"}},
            {"headers": {"X-API-Key-1": ""}},
            {"headers": {"X-API-Key-1": "{}"}},
            {"headers": {"X-API-Key-1": "null,null"}},
            {"headers": {"X-API-Key-1": "null"}},
            {"headers": {"X-API-Key-1": "true"}},
            {"headers": {"X-API-Key-1": "0.5"}},
            {"headers": {"X-API-Key-1": "0"}},
            {"headers": {"X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": ""}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "{}"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "null,null"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "null"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "true"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "0.5"}},
            {"headers": {"X-API-Key-1": "00000", "X-API-Key-2": "0"}},
            {"headers": {"X-API-Key-1": "", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "{}", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "null,null", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "null", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "true", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "0.5", "X-API-Key-2": "00000"}},
            {"headers": {"X-API-Key-1": "0", "X-API-Key-2": "00000"}},
        ],
    )


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, ["0"]),
        ({"pattern": "[0-9]{1}", "minLength": 1}, ["00", "0"]),
    ],
)
def test_path_parameter_invalid_example(ctx, extra, expected):
    schema = build_schema(
        ctx,
        [
            {
                "name": "name",
                "in": "path",
                "required": True,
                "schema": {"type": "string", **extra},
                "example": "/",
            }
        ],
    )
    assert_positive_coverage(schema, [{"path_parameters": {"name": value}} for value in expected])


def test_path_parameter_as_string(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "id", {"type": "string"}),
        ],
        path="/foo/{id}",
    )
    # Path parameter is a string and we can't generate anything positive
    assert_negative_coverage(
        schema,
        [],
        path=("/foo/{id}", "post"),
    )


def test_path_parameter(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "id", {"type": "string", "maxLength": 5}),
        ],
        path="/foo/{id}",
    )
    assert_negative_coverage(
        schema,
        [
            {"path_parameters": {"id": "000000"}},
            {"path_parameters": {"id": "null%2Cnull"}},
        ],
        path=("/foo/{id}", "post"),
    )


def test_path_parameter_as_string_non_empty(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "id", {"type": "string", "minLength": 1}),
        ],
        path="/foo/{id}",
    )
    assert_coverage(
        schema,
        list(GenerationMode),
        [
            {
                "path_parameters": {
                    "id": "00",
                },
            },
            {
                "path_parameters": {
                    "id": "0",
                },
            },
        ],
        path=("/foo/{id}", "post"),
    )


def test_path_parameter_preserves_min_length(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "path", "uid", {"type": "string", "minLength": 5, "maxLength": 64, "pattern": "^[0-9.]*$"}
            ),
        ],
        path="/foo/{uid}",
    )
    assert_positive_coverage(
        schema,
        [
            {"path_parameters": {"uid": "0" * 63}},
            {"path_parameters": {"uid": "0" * 64}},
            {"path_parameters": {"uid": "0" * 6}},
            {"path_parameters": {"uid": "0" * 5}},
        ],
        path=("/foo/{uid}", "post"),
    )


def test_incorrect_headers_with_loose_schema(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "header",
                "authorization",
                {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "Authorization"},
                required=False,
            )
        ],
    )
    assert_positive_coverage(
        schema,
        (
            [
                {"headers": {"authorization": ""}},
                {"headers": {"authorization": ANY}},
                {"headers": {"authorization": "null"}},
            ],
            [
                {"headers": {"authorization": "null"}},
                {"headers": {"authorization": ""}},
            ],
        ),
    )


def test_incorrect_headers(ctx):
    schema = build_schema(
        ctx,
        [
            {
                "name": "X-API-Key-1",
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
                "example": "тест",
            },
        ],
    )
    assert_positive_coverage(schema, [{"headers": {"X-API-Key-1": ""}}])


def test_use_default(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "Key", {"type": "string", "default": "DEFAULT-VALUE"}),
        ],
    )
    assert_positive_coverage(schema, [{"query": {"Key": "DEFAULT-VALUE"}}])


def test_optional_parameter_without_type(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "query", {"title": "Query", "type": "string"}),
            ctx.openapi.parameter(
                "query", "locking_period", {"default": 24, "title": "Locking Period"}, required=False
            ),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            # Can't really negate a parameter that can be anything, except for make it missing and injecting an unknown one
            {"query": {"query": "", "x-schemathesis-unknown-property": "42"}},
            {},
            {"query": {"query": ["", ""]}},
        ],
    )


def test_incorrect_headers_with_enum(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("header", "X-API-Key-1", {"enum": ["foo"]}),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            {},
            {"headers": {"X-API-Key-1": "{}"}},
            {"headers": {"X-API-Key-1": "null,null"}},
            {"headers": {"X-API-Key-1": "null"}},
            {"headers": {"X-API-Key-1": "true"}},
            {"headers": {"X-API-Key-1": "0.5"}},
            {"headers": {"X-API-Key-1": "0"}},
            {"headers": {"X-API-Key-1": "AAA"}},
        ],
    )


def test_incorrect_type_is_not_sent_as_enum_value_on_the_wire(ctx):
    # Booleans, nulls and arrays are sent as `true`, `null` and `null,null`, which these enums accept.
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "header", "X-Flag", {"type": "string", "enum": ["true", "false", "null", "null,null"]}
            ),
        ],
    )
    container = "headers"
    assert_negative_coverage(
        schema,
        [
            {},
            {container: {"X-Flag": "AAA"}},
            {container: {"X-Flag": "{}"}},
            {container: {"X-Flag": "0.5"}},
            {container: {"X-Flag": "0"}},
        ],
    )


def test_generate_empty_headers_too(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "header",
                "X-API-Key-1",
                {
                    "maxLength": 40,
                    "pattern": "^[\\w\\W]+$",
                    "type": "string",
                },
            ),
        ],
    )
    assert_negative_coverage(
        schema,
        [
            {},
            {"headers": {"X-API-Key-1": ""}},
            {"headers": {"X-API-Key-1": "00000000000000000000000000000000000000000"}},
        ],
    )


def test_format_value_built_for_a_min_length_above_it(ctx):
    fmt = "email"
    min_length = 200
    max_length = 254
    # Without one, every length the window allows is out of reach and the operation gets no
    # positive case at all.
    operation = build_operation(
        ctx,
        [
            ctx.openapi.parameter(
                "query", "value", {"type": "string", "format": fmt, "minLength": min_length, "maxLength": max_length}
            ),
        ],
    )
    validator = jsonschema_rs.Draft202012Validator({"type": "string", "format": fmt}, validate_formats=True)
    seen = []

    def test(case):
        seen.append(case.query["value"])

    run_positive_test(operation, test)

    assert seen
    for value in seen:
        assert min_length <= len(value) <= max_length, value
        assert validator.is_valid(value), value


def test_bounded_email_pattern_avoids_rejection_sampling(ctx):
    body = {
        "type": "object",
        "required": ["email"],
        "properties": {
            "email": {"type": "string", "format": "email", "pattern": r"^[^@]+@[^@]+\.[^@]+$", "maxLength": 254}
        },
    }
    operation = body_operation(ctx, body)
    statistics = []
    with collector.with_value(statistics.append):
        bodies = assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=iter_cases)

    assert {253, 254} <= {len(body["email"]) for body in bodies}
    assert statistics
    # Count rejected draws instead of wall time: regex-first sampling exhausts hundreds
    # before a format-based fallback reaches these satisfiable boundary lengths.
    rejected = sum(
        sample["status"] in ("invalid", "overrun")
        for stats in statistics
        for sample in stats.get("generate-phase", {}).get("test-cases", [])
    )
    assert rejected == 0


def test_string_with_format(ctx):
    operation = build_operation(
        ctx,
        [
            ctx.openapi.parameter("path", "foo_id", {"type": "string", "format": "uuid"}),
        ],
        path="/foo/{foo_id}",
    )

    def test(case):
        uuid.UUID(case.path_parameters["foo_id"], version=4)

    run_positive_test(operation, test)


@pytest.mark.parametrize(
    ("pattern", "violates_format"),
    [
        ("^[a-fA-F\\d]{8}(?:-[a-fA-F\\d]{4}){3}-[a-fA-F\\d]{12}$", False),
        ("^[0-9a-z]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", True),
    ],
    ids=["uuid-grouped", "non-hex"],
)
def test_negative_uuid_format_under_pattern(ctx, pattern, violates_format):
    # Only a pattern allowing non-UUIDs leaves room for a value that breaks the format alone.
    body = {"type": "object", "properties": {"id": {"type": "string", "format": "uuid", "pattern": pattern}}}
    uuid_validator = jsonschema_rs.validator_for({"format": "uuid"}, validate_formats=True)
    values = [
        case.body["id"]
        for case in collect_coverage_cases(ctx, body, version="3.1.0")
        if "not matching the 'uuid' format" in case.meta.phase.data.description
    ]
    assert bool(values) is violates_format
    for value in values:
        assert re.search(pattern, value)
        assert not uuid_validator.is_valid(value)


def test_query_parameters_with_nested_enum(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "query",
                "q1",
                {
                    "items": {
                        "enum": [
                            "A",
                            "B",
                            "C",
                            "D",
                            "E",
                            "F",
                        ],
                        "type": "string",
                    },
                    "type": "array",
                },
            ),
        ],
    )
    assert_positive_coverage(
        schema,
        [
            {
                "query": {
                    "q1": [
                        "F",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "E",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "D",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "C",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "B",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "A",
                        "A",
                    ],
                },
            },
            {
                "query": {
                    "q1": [
                        "A",
                    ],
                },
            },
        ],
    )


def test_query_parameters_dont_exceed_max_length(ctx):
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "query",
                "foo",
                {
                    "type": "string",
                    "pattern": "^bar\\.spam\\.[^,]+(?:,bar\\.spam\\.[^,]+)*$",
                    "minLength": 1,
                    "maxLength": 60,
                },
                required=False,
            ),
        ],
    )
    assert_positive_coverage(
        schema,
        [
            {"query": {"foo": "bar.spam.00000000000000000000000000000000000000000000000000"}},
            {"query": {"foo": "bar.spam.000000000000000000000000000000000000000000000000000"}},
            {"query": {"foo": "bar.spam.0"}},
        ],
    )


def foo_id(value):
    return {
        "path_parameters": {
            "foo_id": value,
        },
    }


def test_path_parameters_always_present(ctx):
    schema = {
        "type": "integer",
    }
    expected = [
        foo_id("%20"),
        foo_id("null%2Cnull"),
        foo_id("AAA"),
        foo_id("null"),
        foo_id("true"),
        foo_id("0.5"),
    ]
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "foo_id", schema),
        ],
        path="/foo/{foo_id}",
    )
    assert_negative_coverage(
        schema,
        expected,
        ("/foo/{foo_id}", "post"),
    )


@pytest.mark.parametrize(
    "parameter_schema",
    [{}, {"pattern": "'^[-._\\p{Tibetan}]+$'"}],
    ids=["without-constraints", "unsupported-regex-pattern"],
)
def test_path_parameters_without_negative_values(ctx, parameter_schema):
    # Nothing to negate: no constraints at all, or only an untranslatable PCRE pattern.
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("path", "foo_id", parameter_schema),
        ],
        path="/foo/{foo_id}",
    )
    assert_negative_coverage(
        schema,
        [],
        ("/foo/{foo_id}", "post"),
    )


def test_query_without_constraints_negative(ctx):
    # Every value, repeated ones included, matches an unconstrained schema, so only omitting the parameter is negative
    schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter("query", "q", {}),
        ],
    )
    assert_negative_coverage(schema, [{}])


@pytest.mark.parametrize(
    ["schema", "required", "expected"],
    [
        [
            {
                "type": "string",
                "enum": ["foo", "bar", "spam"],
                "example": "spam",
            },
            False,
            [
                "http://127.0.0.1/foo?q=foo&q=foo",
                "http://127.0.0.1/foo?q=AAA",
                "http://127.0.0.1/foo?q=null&q=null",
                "http://127.0.0.1/foo?q=null",
                "http://127.0.0.1/foo?q=true",
                "http://127.0.0.1/foo?q=0.5",
                "http://127.0.0.1/foo?q=0",
            ],
        ],
        [
            {"type": "array", "items": {"type": "string", "pattern": "^[0-9]{3,5}$"}},
            False,
            [
                "http://127.0.0.1/foo?q=",
                "http://127.0.0.1/foo?q=%5B%22null%22%2C+%22null%22%5D",
                "http://127.0.0.1/foo?q=AAA",
                "http://127.0.0.1/foo?q=null",
                "http://127.0.0.1/foo?q=true",
                "http://127.0.0.1/foo?q=0.5",
                "http://127.0.0.1/foo?q=0",
            ],
        ],
    ],
)
def test_negative_query_parameter(ctx, schema, expected, required):
    schema = schemathesis.openapi.from_dict(
        build_schema(
            ctx,
            [ctx.openapi.parameter("query", "q", schema, required=required)],
        )
    )

    urls = []
    operation = schema["/foo"]["post"]

    def test(case):
        if case.meta.phase.name != TestPhase.COVERAGE:
            return
        if case.meta.phase.data.scenario in REQUEST_SHAPE_PROBES:
            return
        kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1")
        request = Request(**kwargs).prepare()
        if not required:
            # We generate negative data - optional parameters should appear in the URL, but should be incorrect
            # Having it absent makes the case positive
            assert "?q=" in request.url
        urls.append(request.url)

    run_negative_test(operation, test, generate_duplicate_query_parameters=True)

    assert urls == expected


def test_optional_null_query_parameter_is_omitted(ctx):
    # No mainstream framework reads `?limit=null` as a JSON null; absence is how a query string says "no value".
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "limit", {"anyOf": [{"type": "integer"}, {"type": "null"}]}, required=False)
        ],
        method="get",
        version="3.1.0",
    )
    assert [case.query for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        {"limit": "0"},
        {"limit": "9223372036854775808"},
        {},
    ]


def test_required_null_query_parameter_is_sent(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "limit", {"anyOf": [{"type": "integer"}, {"type": "null"}]})],
        method="get",
        version="3.1.0",
    )
    assert [case.query for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        {"limit": "0"},
        {"limit": "9223372036854775808"},
        {"limit": "null"},
    ]


def test_optional_null_query_parameter_is_omitted_beside_negative_sibling(ctx):
    # Sending the valid null as `q2=null` would give the case a second invalid value.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "q1", {"type": "integer", "enum": [1]}),
            ctx.openapi.parameter("query", "q2", {"type": "integer", "nullable": True, "enum": [None]}, required=False),
        ],
        method="get",
    )
    assert [(case.meta.phase.data.description, case.query) for case in iter_cases(operation, *GenerationMode)] == [
        ("Default positive test case", {"q1": "1"}),
        ("Incorrect type", {"q1": "0.5"}),
        ("Incorrect type", {"q1": "true"}),
        ("Incorrect type", {"q1": "null"}),
        ("Incorrect type", {"q1": "AAA"}),
        ("Incorrect type", {"q1": ["null", "null"]}),
        ("Incorrect type", {"q1": ""}),
        ("Invalid enum value", {"q1": "-58800"}),
        ("Incorrect type", {"q1": "1", "q2": "0.5"}),
        ("Incorrect type", {"q1": "1", "q2": "true"}),
        ("Incorrect type", {"q1": "1", "q2": "AAA"}),
        ("Invalid enum value", {"q1": "1", "q2": "-58800"}),
        ("Incorrect type", {"q1": "1", "q2": "0"}),
        ("Missing `q1` at query", {}),
        ("Object with unexpected properties", {"q1": "1", "x-schemathesis-unknown-property": "42"}),
    ]


@pytest.mark.parametrize(
    "media_type",
    ["application/json", "application/json; charset=utf-8"],
)
@pytest.mark.parametrize("location", ["header", "query"])
def test_json_content_parameter_keeps_nested_types(ctx, location, media_type):
    schema = {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "boolean"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    }
    operation = build_operation(
        ctx,
        parameters=[{"name": "X-F", "in": location, "required": True, "content": {media_type: {"schema": schema}}}],
        method="get",
    )
    container = LOCATION_TO_CONTAINER[location]
    assert [getattr(case, container) for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        {"X-F": '{"a": 0, "b": false}'},
        {"X-F": '{"a": 9223372036854775808, "b": false}'},
        {"X-F": '{"a": 0, "b": true}'},
    ]
    negatives = [
        json.loads(getattr(case, container)["X-F"])
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if getattr(case, container)
    ]
    assert negatives == [
        0,
        False,
        None,
        "AAA",
        [None, None],
        {"a": AnyNumber(), "b": False},
        {"a": False, "b": False},
        {"a": None, "b": False},
        {"a": "AAA", "b": False},
        {"a": [None, None], "b": False},
        {"a": {}, "b": False},
        {"a": 0, "b": 0},
        {"a": 0, "b": None},
        {"a": 0, "b": "AAA"},
        {"a": 0, "b": [None, None]},
        {"a": 0, "b": {}},
        {"b": False},
        {"a": 0},
        {"a": 0, "b": False, "x-schemathesis-unknown-property": 42},
    ]


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_negative_data_rejection(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    raw_schema = build_schema(
        ctx,
        [
            ctx.openapi.parameter(
                "query", "page_num", {"type": "integer", "minimum": 1, "maximum": 999, "default": 1}, required=False
            )
        ],
        path="/success",
        method="get",
    )
    schema_path = ctx.openapi.write_schema(raw_schema["paths"])
    assert (
        cli.run(
            str(schema_path),
            "-c",
            "negative_data_rejection",
            f"--url={api.base_url}/api",
            "--mode=all",
            "--max-examples=10",
            "--phases=coverage",
        )
        == snapshot_cli
    )


def test_request_body_is_required(ctx):
    inner = {
        "additionalProperties": False,
        "required": ["key"],
        "type": "object",
    }
    operation = body_operation(
        ctx,
        {
            "properties": {"data": inner},
            "type": "object",
        },
        parameters=[
            ctx.openapi.parameter("query", "strict", {}, required=None),
        ],
        path="/items",
    )

    def test(case):
        # Body is `required`, hence should never be unset for positive tests
        assert case.body is not NOT_SET, case.meta.phase.data.description

    run_positive_test(operation, test)


def test_request_body_without_validation_keywords(ctx):
    operation = body_operation(ctx, {"x-something": True}, path="/items")

    def test(case):
        assert case.body is not NOT_SET, case.meta.phase.data.description

    run_positive_test(operation, test)


def _get_and_post_paths(ctx):
    return {
        "/foo": {
            "post": {
                "parameters": [ctx.openapi.parameter("query", "key", {"type": "integer"}, required=None)],
                "responses": {"200": {"description": "OK"}},
            },
            "get": {
                "responses": {"200": {"description": "OK"}},
            },
        }
    }


def _unspecified_methods(operation, **kwargs):
    methods = set()

    def test(case):
        if case.meta.phase.name != TestPhase.COVERAGE:
            return
        if case.meta.phase.data.scenario != CoverageScenario.UNSPECIFIED_HTTP_METHOD:
            return
        methods.add(case.method)
        assert f"-X {case.method}" in case.as_curl_command()

    run_negative_test(operation, test, **kwargs)
    return methods


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_unspecified_http_methods(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    raw_schema = _get_and_post_paths(ctx)
    operation = ctx.openapi.load_schema(raw_schema)["/foo"]["post"]

    assert _unspecified_methods(operation) == {"PATCH", "TRACE", "DELETE", "OPTIONS", "PUT", "QUERY"}
    assert _unspecified_methods(operation, unexpected_methods={"DELETE", "PUT"}) == {"DELETE", "PUT"}

    schema_path = ctx.openapi.write_schema(raw_schema)
    module = ctx.write_pymodule(
        """
import schemathesis

@schemathesis.check
def failed(ctx, response, case):
    if case.meta and getattr(case.meta.phase.data, "description", "") == "Unspecified HTTP method: DELETE":
        raise AssertionError(f"Should be {case.meta.phase.data.description}")
"""
    )
    assert (
        cli.run(
            str(schema_path),
            "-c",
            "failed,unsupported_method",
            "--include-method=POST",
            f"--url={api.base_url}/api",
            "--mode=negative",
            "--max-examples=10",
            "--continue-on-failure",
            hooks=module,
        )
        == snapshot_cli
    )


def test_content_type_probes(ctx):
    bodyless_operation = build_operation(ctx, path="/bodyless", method="get")
    assert [
        case.headers
        for case in scenario_cases(
            collect_cases(bodyless_operation, GenerationMode.NEGATIVE), CoverageScenario.MALFORMED_CONTENT_TYPE
        )
    ] == [{"Content-Type": ";"}, {"Content-Type": "multipart/form-data"}]
    assert [
        case.headers
        for case in scenario_cases(
            collect_cases(bodyless_operation, GenerationMode.NEGATIVE), CoverageScenario.MALFORMED_ACCEPT
        )
    ] == [{"Accept": ";"}]

    operation = body_operation(
        ctx,
        {"type": "object"},
        parameters=[ctx.openapi.parameter("header", "X-Key", {"type": "string", "enum": ["k"]})],
    )
    probes = [
        case
        for case in operation.schema.iter_coverage_cases(
            operation, generation_modes=ALL_MODES, generation_config=operation.schema.config.generation
        )
        if case.meta.phase.data.scenario in MEDIA_TYPE_PROBES
    ]
    assert [
        (
            data.scenario,
            data.description,
            data.location,
            data.parameter,
            data.parameter_location,
            dict(case.headers),
            case.meta.raw_containers,
            case.body,
            case.media_type,
        )
        for case in probes
        for data in [case.meta.phase.data]
    ] == [
        (
            CoverageScenario.MALFORMED_CONTENT_TYPE,
            "Malformed Content-Type: multipart/form-data without boundary",
            "/",
            "Content-Type",
            ParameterLocation.HEADER,
            {"X-Key": "k", "Content-Type": "multipart/form-data"},
            {ParameterLocation.HEADER: {"X-Key": "k", "Content-Type": "multipart/form-data"}},
            {},
            "application/json",
        ),
        (
            CoverageScenario.MALFORMED_CONTENT_TYPE,
            "Malformed Content-Type: ;",
            "/",
            "Content-Type",
            ParameterLocation.HEADER,
            {"X-Key": "k", "Content-Type": ";"},
            {ParameterLocation.HEADER: {"X-Key": "k", "Content-Type": ";"}},
            {},
            "application/json",
        ),
        (
            CoverageScenario.UNSUPPORTED_CONTENT_TYPE,
            "Unsupported Content-Type: text/plain",
            "/",
            "Content-Type",
            ParameterLocation.HEADER,
            {"X-Key": "k", "Content-Type": "text/plain"},
            {ParameterLocation.HEADER: {"X-Key": "k", "Content-Type": "text/plain"}},
            {},
            "application/json",
        ),
        (
            CoverageScenario.MALFORMED_ACCEPT,
            "Malformed Accept: ;",
            "/",
            "Accept",
            ParameterLocation.HEADER,
            {"X-Key": "k", "Accept": ";"},
            {ParameterLocation.HEADER: {"X-Key": "k", "Accept": ";"}},
            {},
            "application/json",
        ),
        (
            CoverageScenario.UNSATISFIABLE_ACCEPT,
            "Unsatisfiable Accept: application/xml",
            "/",
            "Accept",
            ParameterLocation.HEADER,
            {"X-Key": "k", "Accept": "application/xml"},
            {ParameterLocation.HEADER: {"X-Key": "k", "Accept": "application/xml"}},
            {},
            "application/json",
        ),
    ]


def test_negative_locations_after_a_walk_stops_early(ctx):
    body = {
        "type": "array",
        "maxItems": 16,
        "items": {
            "type": "object",
            "properties": {"b": {"type": "string"}, "d": {"type": "integer"}},
            "required": ["b"],
        },
    }
    expected = {
        None,
        "/type",
        "/maxItems",
        "/items/type",
        "/items/properties/b/type",
        "/items/properties/d/type",
        "/items/required",
    }
    # Without reference counting, a walk stopped after a few values stays open until garbage collection.
    operation = body_operation(ctx, body)
    assert {case.meta.phase.data.location for case in iter_cases(operation, GenerationMode.NEGATIVE)} == expected


def test_negative_only_cases_keep_other_locations_valid(ctx):
    # Negative-only runs seed the template with valid values, so only the targeted location is negative.
    parameters = [
        ctx.openapi.parameter("query", "q", {"type": "integer", "enum": [1]}),
        ctx.openapi.parameter("header", "X-Key", {"type": "string", "enum": ["k"]}),
    ]
    body = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    operation = build_operation(ctx, parameters, body=body)
    positive = GenerationMode.POSITIVE
    negative = GenerationMode.NEGATIVE
    assert [
        (case.meta.phase.data.description, case.query, dict(case.headers), case.meta.components)
        for case in scenario_cases(iter_cases(operation, negative), CoverageScenario.MISSING_PARAMETER)
    ] == [
        (
            "Missing `X-Key` at header",
            {"q": "1"},
            {},
            {
                ParameterLocation.HEADER: ComponentInfo(mode=negative),
                ParameterLocation.QUERY: ComponentInfo(mode=positive),
                ParameterLocation.BODY: ComponentInfo(mode=positive),
            },
        ),
        (
            "Missing `q` at query",
            {},
            {"X-Key": "k"},
            {
                ParameterLocation.HEADER: ComponentInfo(mode=positive),
                ParameterLocation.QUERY: ComponentInfo(mode=negative),
                ParameterLocation.BODY: ComponentInfo(mode=positive),
            },
        ),
        (
            "Missing request body",
            {"q": "1"},
            {"X-Key": "k"},
            {
                ParameterLocation.HEADER: ComponentInfo(mode=positive),
                ParameterLocation.QUERY: ComponentInfo(mode=positive),
                ParameterLocation.BODY: ComponentInfo(mode=negative),
            },
        ),
    ]


def test_unsupported_content_type_uses_xml_when_text_is_declared(ctx):
    operation = body_operation(ctx, {"type": "object"}, media_type="text/plain")

    assert [
        case.headers
        for case in scenario_cases(
            collect_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.UNSUPPORTED_CONTENT_TYPE
        )
    ] == [{"Content-Type": "application/xml"}]


@pytest.mark.parametrize(
    ("produces", "accept"),
    [("application/json", "application/xml"), ("application/xml", "text/csv")],
    ids=["json", "xml"],
)
def test_unsatisfiable_accept_names_a_type_the_operation_does_not_produce(ctx, produces, accept):
    operation = ctx.openapi.load_operation(
        "GET /items", {"responses": {"200": {"description": "OK", "content": {produces: {"schema": {}}}}}}
    )

    assert [
        (case.meta.phase.data.description, dict(case.headers))
        for case in scenario_cases(
            collect_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.UNSATISFIABLE_ACCEPT
        )
    ] == [(f"Unsatisfiable Accept: {accept}", {"Accept": accept})]


def test_media_type_probes_report_server_errors(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}, "/negotiated": {"get": {}}})

    @app.route("/items")
    def items():
        content_type = request.headers.get("Content-Type", "")
        if content_type.startswith("multipart/form-data") and "boundary=" not in content_type:
            return "", 500
        return "", 200

    @app.route("/negotiated")
    def negotiated():
        if "/" not in request.headers.get("Accept", "*/*"):
            return "", 500
        return "", 200

    assert cli.run_openapi_app(app, "--phases=coverage", "--mode=negative", "--max-examples=1") == snapshot_cli


def test_content_type_probe_does_not_hide_plain_server_error(ctx, cli):
    # The probe's odd header must not become the only reproducer of a server error every request triggers.
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})

    @app.route("/items")
    def items():
        return "", 500

    result = cli.run_openapi_app(
        app, "--phases=coverage,fuzzing", "--max-examples=1", "--checks=not_a_server_error", "--mode=all"
    )

    findings = dict(re.findall(r"\n- ST101 (Server error[^\n]*)\n.*?\n\s+(curl [^\n]+)", result.stdout, re.DOTALL))
    assert list(findings) == ["Server error"], result.stdout
    assert "Content-Type" not in findings["Server error"]


@pytest.mark.parametrize(
    ("scenario", "header", "value", "failure", "message"),
    [
        (
            CoverageScenario.MALFORMED_CONTENT_TYPE,
            "Content-Type",
            "multipart/form-data",
            ContentTypeServerError,
            "`Content-Type: multipart/form-data` without a boundary returned 500, "
            "expected 400 Bad Request or 415 Unsupported Media Type\n\n"
            "Reject a malformed `Content-Type` before parsing the request body",
        ),
        (
            CoverageScenario.MALFORMED_CONTENT_TYPE,
            "Content-Type",
            ";",
            ContentTypeServerError,
            "Malformed `Content-Type: ;` returned 500, expected 400 Bad Request or 415 Unsupported Media Type\n\n"
            "Reject a malformed `Content-Type` before parsing the request body",
        ),
        (
            CoverageScenario.UNSUPPORTED_CONTENT_TYPE,
            "Content-Type",
            "text/plain",
            ContentTypeServerError,
            "Undeclared `Content-Type: text/plain` returned 500, expected 415 Unsupported Media Type\n\n"
            "Reject media types the operation does not accept with 415",
        ),
        (
            CoverageScenario.MALFORMED_ACCEPT,
            "Accept",
            ";",
            AcceptServerError,
            "Malformed `Accept: ;` returned 500, expected a non-5xx response such as 406 Not Acceptable\n\n"
            "Ignore an unparsable `Accept` or reject it with 400 or 406",
        ),
        (
            CoverageScenario.UNSATISFIABLE_ACCEPT,
            "Accept",
            "application/xml",
            AcceptServerError,
            "`Accept: application/xml` returned 500, expected 406 Not Acceptable\n\n"
            "Respond with 406 to `Accept` values the operation cannot satisfy, or ignore them",
        ),
    ],
    ids=["malformed-multipart", "malformed", "unsupported", "malformed-accept", "unsatisfiable-accept"],
)
def test_media_type_probe_server_error_via_wsgi(ctx, scenario, header, value, failure, message):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        if request.content_type != "application/json" or request.headers.get("Accept", "*/*") != "*/*":
            return "", 500
        return "", 200

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/items"]["POST"]
    (case,) = [
        case
        for case in scenario_cases(collect_cases(operation, GenerationMode.NEGATIVE), scenario)
        if case.headers[header] == value
    ]

    with pytest.raises(FailureGroup) as exc_info:
        case.call_and_validate(checks=[not_a_server_error])

    assert [
        (type(failure), failure.operation, failure.status_code, failure.message)
        for failure in exc_info.value.exceptions
    ] == [(failure, "POST /items", 500, message)]


def test_boolean_branch_in_draft4_component_generates_values(ctx):
    # OpenAPI 3.0 has no boolean schemas, but documents use them and validators read them as usual.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"a": {"$ref": "#/components/schemas/A"}}, "required": ["a"]},
        components={"schemas": {"A": {"oneOf": [False, {"type": "integer"}]}}},
    )

    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE) if case.body is not NOT_SET]

    assert bodies == [{"a": 0}, {"a": 2**63}]


def test_unknown_keyword_holding_combinator_name_in_draft4(ctx):
    # Unknown keywords hold arbitrary data, not schemas.
    with_unknown = body_operation(ctx, {"type": "string", "meta": {"allOf": None}})
    plain = body_operation(ctx, {"type": "string"})

    assert [case.body for case in iter_cases(with_unknown, GenerationMode.POSITIVE)] == [
        case.body for case in iter_cases(plain, GenerationMode.POSITIVE)
    ]


def test_avoid_testing_unexpected_methods(ctx):
    operation = ctx.openapi.load_schema(_get_and_post_paths(ctx))["/foo"]["post"]

    assert not _unspecified_methods(operation, unexpected_methods=set())


def test_avoid_testing_unexpected_methods_in_cli(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(_get_and_post_paths(ctx))

    assert (
        cli.run(
            str(schema_path),
            "--checks=unsupported_method",
            f"--url={api.base_url}/api",
            "--phases=coverage",
            "--mode=negative",
            config={
                "phases": {
                    "coverage": {
                        "unexpected-methods": [],
                    }
                },
            },
        )
        == snapshot_cli
    )


def test_unexpected_methods_respect_exclusion_filters(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {},
                "post": {},
            }
        }
    )

    @app.route("/items", methods=["GET", "POST"])
    def items():
        return "", 200

    cli.run_openapi_app(app, "--phases=coverage", "--max-examples=5", "--exclude-method=TRACE")

    assert {request.method for request in app.config["captured_requests"]} == {
        "GET",
        "POST",
        "PUT",
        "DELETE",
        "OPTIONS",
        "PATCH",
        "QUERY",
    }


def test_unexpected_methods_respect_disabled_operations(ctx, cli):
    # Turning an operation off must also keep its method out of the unexpected-method probes.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {},
                "post": {},
            },
            "/admin": {"delete": {}},
        }
    )

    @app.route("/items", methods=["GET", "POST"])
    def items():
        return "", 200

    @app.route("/admin", methods=["DELETE"])
    def admin():
        return "", 200

    cli.run_openapi_app(
        app,
        "--phases=coverage",
        "--max-examples=5",
        config={"operations": [{"include-method-regex": "DELETE", "enabled": False}]},
    )

    assert {request.method for request in app.config["captured_requests"]} == {
        "GET",
        "POST",
        "PUT",
        "OPTIONS",
        "PATCH",
        "TRACE",
        "QUERY",
    }


@pytest.mark.parametrize(
    ("uid_type", "probed"),
    [
        ("string", {"DELETE", "OPTIONS", "POST", "PUT", "TRACE", "QUERY"}),
        ("integer", {"DELETE", "OPTIONS", "PATCH", "POST", "PUT", "TRACE", "QUERY"}),
    ],
    ids=["segment-fits-parameter", "segment-violates-parameter"],
)
def test_unexpected_methods_skip_methods_declared_by_templated_sibling(ctx, uid_type, probed):
    schema = ctx.openapi.load_schema(
        {
            "/items/headers": {"get": {}},
            # A templated path that does not match the sent URL must not stop the search.
            "/other/{uid}": {"patch": {}},
            "/items/{uid}": {
                "parameters": [ctx.openapi.parameter("path", "uid", {"type": uid_type})],
                "get": {},
                "patch": {},
            },
        }
    )
    assert {case.method for case in _unspecified_method_cases(schema["/items/headers"]["GET"])} == probed


def test_unexpected_methods_ignore_invalid_operation_on_templated_sibling(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items/headers": {"get": {}},
            "/items/{uid}": {"patch": None, "put": {}},
        }
    )
    operation = schema["/items/headers"]["GET"]
    schema.config.phases.coverage.unexpected_methods = {"patch", "put"}
    assert [case.method for case in _unspecified_method_cases(operation)] == ["PATCH"]


def test_unexpected_methods_skip_sibling_parameter_missing_from_template(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items/headers": {"get": {}},
            "/items/{uid}": {
                "patch": {
                    "parameters": [
                        ctx.openapi.parameter("path", "other", {"type": "string"}),
                    ],
                }
            },
        }
    )
    operation = schema["/items/headers"]["GET"]
    schema.config.phases.coverage.unexpected_methods = {"patch"}
    assert [case.method for case in _unspecified_method_cases(operation)] == []


def test_body_examples_do_not_leak_into_property_schemas(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "a": {
                                            "type": "object",
                                            "properties": {"b": {"type": "integer"}},
                                            "examples": [{"b": 5}],
                                        }
                                    },
                                },
                                "example": {"a": {"b": 3}},
                            }
                        },
                    },
                }
            }
        },
        version="3.1.0",
    )
    operation = schema["/items"]["POST"]
    list(
        schema.iter_coverage_cases(
            operation, generation_modes=[GenerationMode.POSITIVE], generation_config=schema.config.generation
        )
    )
    assert operation.body[0].unoptimized_schema == {
        "type": "object",
        "properties": {
            "a": {"type": "object", "properties": {"b": {"type": "integer"}}, "examples": [{"b": 5}]},
        },
    }


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_missing_authorization(ctx, cli, snapshot_cli):
    # The reproduction code should not contain auth if it is explicitly specified
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {"/failure": {"get": {"security": [{"ApiKeyAuth": None}]}}},
        version="2.0",
        securityDefinitions={"ApiKeyAuth": {"type": "apiKey", "name": "Authorization", "in": "header"}},
    )
    assert (
        cli.run(
            str(schema_path),
            "-c",
            "not_a_server_error",
            f"--url={api.base_url}/api",
            "--header=Authorization: Bearer SECRET",
            "--phases=coverage",
            "--mode=negative",
        )
        == snapshot_cli
    )


def test_missing_authorization_is_sent_without_the_configured_credentials(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"bearer": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
    )

    @app.route("/items")
    def items():
        if request.headers.get("Authorization") != "Bearer secret":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify([]), 200

    result = cli.run_openapi_app(
        app,
        "--header=Authorization: Bearer secret",
        "--phases=coverage",
        "--checks=missing_required_header",
        "--generation-unique-inputs",
    )
    # Hashing the case for `--generation-unique-inputs` must not take the configured credentials for an edit.
    assert result.exit_code == 0, result.output


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_unnecessary_auth_warning(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.basic()
    # If a test for missing Authorization is the only thing that happen, there should be no warning for missing Authorization header
    schema_path = ctx.openapi.write_schema(
        {
            "/basic": {
                "get": {
                    "security": [{"Basic": None}],
                    "responses": {
                        "200": {
                            "description": "Ok",
                        }
                    },
                }
            }
        },
        version="2.0",
        securityDefinitions={"Basic": {"type": "basic", "name": "Authorization", "in": "header"}},
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--header=Authorization: Basic dGVzdDp0ZXN0",
            "--max-examples=5",
        )
        == snapshot_cli
    )


def _unspecified_method_cases(operation):
    return scenario_cases(collect_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.UNSPECIFIED_HTTP_METHOD)


def test_nested_parameters(ctx):
    operation = build_operation(
        ctx,
        parameters=[
            {
                "name": "range",
                "in": "query",
                "content": {
                    "application/json": {
                        "schema": {"type": "null"},
                    },
                },
            }
        ],
        path="/test",
        method="get",
    )

    assert {case.query["range"] for case in _unspecified_method_cases(operation)} == {"null"}


@pytest.mark.parametrize(
    ["operation", "components"],
    [
        (
            {
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"properties": {"p1": {"$ref": "#components/schemas/Key"}}}}
                    }
                }
            },
            {
                "schemas": {
                    "Key": {
                        "allOf": [
                            {"$ref": ""},
                        ]
                    }
                }
            },
        ),
        (
            {"parameters": [{"$ref": "#components/parameters/q"}]},
            {
                "parameters": {
                    "q": {
                        "name": "q",
                        "in": "header",
                        "content": {
                            "text/plain": {"schema": {"$ref": "#unknown"}},
                        },
                    }
                }
            },
        ),
    ],
    ids=["body-combinator", "parameter-unresolvable"],
)
def test_unresolvable_references_do_not_break_generation(ctx, operation, components):
    schema = ctx.openapi.load_schema({"/test": {"post": operation}}, components=components)
    [loaded] = schema.get_all_operations()
    # Unresolvable references surface when the operation is tested; generating coverage cases must not crash.
    iter_cases(loaded.ok(), *GenerationMode)


def test_urlencoded_array_body_is_serializable(ctx):
    # Form-urlencoded bodies declared as top-level arrays used to abort the operation when prepared.
    operation = body_operation(
        ctx,
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
            },
        },
        media_type="application/x-www-form-urlencoded",
    )
    config = SanitizationConfig(enabled=False)
    count = 0
    for case in iter_cases(operation, *GenerationMode):
        prepare_request(case, headers=None, config=config)
        count += 1
    assert count > 0


def test_urlencoded_payloads_are_valid(ctx):
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "number", "example": 1},
                        },
                        "required": ["key"],
                    },
                    "example": {"key": 1},
                }
            },
        },
    )

    def test(case):
        if case.meta.phase != TestPhase.COVERAGE:
            return
        assert_requests_call(case)

    run_test(operation, test)


@pytest.mark.parametrize(
    "schema",
    [{"type": "object"}, {"type": "string", "format": "binary"}],
    ids=["object", "binary"],
)
def test_malformed_content_type(ctx, schema):
    operation = body_operation(ctx, schema, media_type="invalid")

    def test(case):
        if case.meta.phase != TestPhase.COVERAGE:
            return
        assert_requests_call(case)

    with pytest.raises(InvalidSchema) as exc:
        run_test(operation, test)
    assert (exc.value.message, exc.value.path, exc.value.method) == (
        "Malformed media type: `invalid`\n\nLocation:\n    requestBody -> content -> invalid",
        "/foo",
        "post",
    )


def test_no_missing_header_duplication(ctx):
    schema = schemathesis.openapi.from_dict(
        build_schema(
            ctx,
            [
                ctx.openapi.parameter("header", "X-Key-1", {"type": "string"}, required=False),
                ctx.openapi.parameter("header", "X-Key-2", {"type": "string"}, required=False),
                ctx.openapi.parameter("header", "X-Key-3", {"type": "string"}),
            ],
        )
    )

    descriptions = []
    operation = schema["/foo"]["post"]

    def test(case):
        if case.meta.phase.name != TestPhase.COVERAGE:
            return
        descriptions.append(case.meta.phase.data.description)

    run_test(operation, test)

    assert "Missing required property: X-Key-3" not in descriptions
    assert "Missing `X-Key-3` at header" in descriptions


def test_security_scheme_does_not_shadow_declared_header(ctx):
    # Header names are case-insensitive, so a credential in a different case would replace the generated value.
    schema = schemathesis.openapi.from_dict(
        build_schema(
            ctx,
            [ctx.openapi.parameter("header", "x-vtex-api-appkey", {"type": "string", "minLength": 5})],
            components={"securitySchemes": {"scheme": {"type": "apiKey", "in": "header", "name": "X-VTEX-API-AppKey"}}},
            security=[{"scheme": []}],
        )
    )
    cases = collect_cases(schema["/foo"]["post"], GenerationMode.POSITIVE)
    assert [dict(case.headers) for case in cases] == [
        case.meta.raw_containers[ParameterLocation.HEADER] for case in cases
    ]


def test_binary_format_should_not_generate_empty_string_as_invalid(ctx, cli, snapshot_cli):
    raw_schema = build_schema(
        ctx,
        body={
            "type": "string",
            "format": "binary",
        },
        media_type="application/octet-stream",
        parameters=[ctx.openapi.parameter("path", "filename", {"type": "string"})],
        path="/files/{filename}",
        method="put",
    )

    app = ctx.openapi.make_flask_app_from_schema(raw_schema)

    @app.route("/files/<path:filename>", methods=["PUT"])
    def upload_file(filename):
        # No `Content-Type` means no body at all, unlike an empty payload the schema still allows.
        if not request.content_type:
            return jsonify({"message": "File is required"}), 400
        data = request.get_data()
        return jsonify({"message": "File added successfully", "size": len(data)}), 201

    assert (
        cli.run_openapi_app(
            app,
            "-c",
            "negative_data_rejection",
            "--mode=negative",
            "--max-examples=50",
            "--phases=coverage",
        )
        == snapshot_cli
    )


def test_negative_type_violation_for_const_property(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"$ref": "#/components/schemas/DoNothing"},
                            {"$ref": "#/components/schemas/CallWebhook"},
                        ]
                    },
                }
            },
            "required": ["actions"],
        },
        path="/test",
        components={
            "schemas": {
                "DoNothing": {
                    "type": "object",
                    "properties": {
                        "type": {"const": "do-nothing", "type": "string"},
                    },
                },
                "CallWebhook": {
                    "type": "object",
                    "properties": {
                        "block_document_id": {"format": "uuid", "type": "string"},
                        "type": {"const": "call-webhook", "type": "string"},
                    },
                    "required": ["block_document_id"],
                },
            }
        },
    )

    cases = collect_cases(operation, GenerationMode.NEGATIVE)

    # Should generate type violations (non-string) for the `type` property
    type_violations = [
        c
        for c in cases
        if isinstance(c.body, dict)
        and isinstance(c.body.get("actions"), list)
        and len(c.body["actions"]) == 1
        and isinstance(c.body["actions"][0], dict)
        and "type" in c.body["actions"][0]
        and not isinstance(c.body["actions"][0]["type"], str)
    ]
    assert len(type_violations) > 0, (
        f"Should generate type violations (non-string) for type property. "
        f"Got bodies: {[c.body for c in cases if isinstance(c.body, dict) and c.body.get('actions')]}"
    )


def test_additional_properties_with_schema_positive(ctx):
    operation = body_operation(ctx, {"type": "object", "additionalProperties": {"type": "string"}})
    cases = collect_cases(operation, GenerationMode.POSITIVE)

    # Should generate objects with string values
    with_string_values = [
        c for c in cases if isinstance(c.body, dict) and any(isinstance(v, str) for v in c.body.values())
    ]
    assert len(with_string_values) > 0, (
        f"Should generate objects with string values. Got bodies: {[c.body for c in cases]}"
    )


def test_additional_properties_without_type_positive(ctx):
    # Azure swagger 2.0 schemas commonly omit `type: object` on tag maps; the implicit object
    # must still get a positive case satisfying `additionalProperties` so coverage flips `valid`.
    operation = body_operation(ctx, {"properties": {"tags": {"additionalProperties": {"type": "string"}}}})
    cases = collect_cases(operation, GenerationMode.POSITIVE)

    with_string_value = [
        c
        for c in cases
        if isinstance(c.body, dict)
        and isinstance(c.body.get("tags"), dict)
        and any(isinstance(v, str) for v in c.body["tags"].values())
    ]
    assert with_string_value, (
        f"Expected a positive case with a string-valued additional property under 'tags'. "
        f"Got bodies: {[c.body for c in cases]}"
    )


def test_items_without_type_positive(ctx):
    # Swagger 2.0 schemas commonly omit `type: array` on properties having only `items`
    # (clearblade.com et al.). Without an array-typed positive case, the items sub-schema
    # never gets a valid value and referenced definitions stay uncovered.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "change": {
                    "items": {
                        "type": "object",
                        "properties": {
                            "add": {"type": "string"},
                            "remove": {"type": "string"},
                        },
                    }
                }
            },
        },
    )
    cases = collect_cases(operation, GenerationMode.POSITIVE)

    with_valid_array = [
        c
        for c in cases
        if isinstance(c.body, dict)
        and isinstance(c.body.get("change"), list)
        and c.body["change"]
        and all(
            isinstance(item, dict)
            and (isinstance(item.get("add"), str) or "add" not in item)
            and (isinstance(item.get("remove"), str) or "remove" not in item)
            for item in c.body["change"]
        )
    ]
    assert with_valid_array, (
        f"Expected a positive case with 'change' as a non-empty array of valid items. "
        f"Got bodies: {[c.body for c in cases]}"
    )


def test_additional_properties_with_schema_negative(ctx):
    operation = body_operation(ctx, {"type": "object", "additionalProperties": {"type": "string"}})
    cases = collect_cases(operation, GenerationMode.NEGATIVE)

    # Should generate objects with non-string values (type violations)
    with_invalid_values = [
        c for c in cases if isinstance(c.body, dict) and any(not isinstance(v, str) for v in c.body.values())
    ]
    assert len(with_invalid_values) > 0, (
        f"Should generate objects with non-string values. Got bodies: {[c.body for c in cases]}"
    )


def test_negative_unexpected_property_avoids_pattern_properties(ctx):
    # The injected unexpected key must not match `patternProperties`, else the negative body stays valid.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "patternProperties": {"^x-": {"type": "integer"}},
            "additionalProperties": False,
            "properties": {"x-a": {"type": "integer"}},
            "required": ["x-a"],
        },
        positive=False,
        version="3.1.0",
    )


def test_negative_additional_property_value_avoids_pattern_properties(ctx):
    # A negative additionalProperties value must land on a key the patternProperties don't validate,
    # else it is checked against the pattern schema and may stay valid.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "patternProperties": {"^x-": {"type": "integer"}},
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        positive=False,
        version="3.1.0",
    )


def test_negative_type_drops_false_negatives_against_loose_ref_target(ctx):
    # Property's schema is `$ref` + sibling `type: object`. Draft 4 ignores siblings of `$ref`,
    # so the validator only enforces the bare ref target — which has no `type`. Type-mutations
    # against the silenced sibling pass the target trivially and must not be emitted.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["thing"],
            "properties": {"thing": {"$ref": "#/definitions/Loose", "type": "object"}},
        },
        version="2.0",
        definitions={"Loose": {"properties": {"x": {"type": "string"}}, "required": ["x"]}},
    )
    assert_bodies(
        operation, GenerationMode.NEGATIVE, valid=False, validator_cls=operation.schema.adapter.jsonschema_validator_cls
    )


WRAPPER = {"type": "object", "properties": {"location": {"type": "string"}, "sku": {"type": "string"}}}


def test_negative_bodies_ignore_keywords_next_to_root_ref(ctx):
    container = {"definitions": {"Wrapper": WRAPPER}}
    body = {"$ref": "#/definitions/Wrapper", "required": ["location"]}
    operation = body_operation(ctx, body, version="2.0", **container)
    # Draft 4 ignores keywords next to `$ref`, so mutating them yields bodies the spec still accepts.
    validator = jsonschema_rs.Draft4Validator({**body, **container})
    bodies = [
        case.body
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.body is not NOT_SET and body_mode(case) == GenerationMode.NEGATIVE
    ]
    assert bodies
    assert [value for value in bodies if validator.is_valid(value)] == []


def test_negative_ref_sibling_with_binary_format_does_not_crash_validator(ctx):
    # `$ref` + sibling triggers the unmerged-validator path; the merged target produces
    # values containing Binary, which jsonschema_rs cannot validate and raises ValueError.
    operation = body_operation(
        ctx,
        {
            "$ref": "#/components/schemas/Upload",
            "required": ["file"],
        },
        path="/upload",
        components={
            "schemas": {
                "Upload": {
                    "type": "object",
                    "properties": {"file": {"type": "string", "format": "binary"}},
                },
            }
        },
    )

    assert iter_cases(operation, GenerationMode.NEGATIVE)


def test_positive_body_generated_for_object_with_metadata_and_unsatisfiable_optionals(ctx):
    # Object schema with metadata keyword (`title`) plus optional properties that are
    # unsatisfiable (`{"not": {}}` from readOnly). Empty `{}` is a valid positive body;
    # the generator must produce at least one rather than falling back on a negative body.
    operation = body_operation(
        ctx,
        {
            "title": "Resource",
            "type": "object",
            "properties": {
                "id": {"not": {}},
                "created_at": {"not": {}},
                "name": {"type": "string"},
            },
        },
        version="2.0",
    )

    positive_bodies = [
        case.body
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
        and case.meta.phase.data.scenario != CoverageScenario.MISSING_PARAMETER
    ]
    assert positive_bodies, "Expected at least one positive body case"
    assert all(isinstance(body, dict) for body in positive_bodies), (
        f"Positive bodies must be objects per `type: object`; got: {positive_bodies}"
    )


def test_positive_body_generated_when_required_excludes_forbidden_properties(ctx):
    # A `readOnly` field listed in `required` must not block positive body generation.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "allOf": [{"type": "object"}],
            "properties": {
                "id": {"type": "string", "readOnly": True},
                "name": {"type": "string"},
            },
            "required": ["id", "name"],
        },
        version="2.0",
    )
    positive_bodies = [
        case.body
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
    ]
    assert positive_bodies, "Expected at least one positive body case"
    assert all("id" not in body for body in positive_bodies), (
        f"Positive bodies must not contain forbidden `id`; got: {positive_bodies}"
    )


def test_positive_body_omits_property_forbidden_by_all_of_sibling(ctx):
    # A property with an `example` stays out of the body when another `allOf` branch marks it `readOnly`.
    operation = body_operation(
        ctx,
        {
            "allOf": [
                {"$ref": "#/components/schemas/Volume"},
                {"type": "object", "properties": {"linode_id": {"readOnly": True}}},
            ]
        },
        path="/volumes",
        method="put",
        components={
            "schemas": {
                "Volume": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "example": "my-volume"},
                        "linode_id": {"type": "integer", "nullable": True, "example": 12346},
                        "tags": {"$ref": "#/components/schemas/Tags"},
                    },
                },
                # Second component forces bundling so the `$ref` + sibling shape survives into generation.
                "Tags": {"type": "array", "items": {"type": "string"}},
            }
        },
    )
    positive_bodies = [
        case.body
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
    ]
    assert positive_bodies, "Expected at least one positive body case"
    assert [body for body in positive_bodies if "linode_id" in body] == []


def test_parameter_positive_coverage_when_body_fallback_negative(ctx):
    # An unsatisfiable body must not suppress positive coverage of unrelated parameters.
    operation = body_operation(
        ctx,
        {
            "oneOf": [
                {"type": "object", "properties": {"channel": {"type": "string"}}},
                {"type": "object", "properties": {"channel": {"type": "string"}}},
            ]
        },
        body_required=None,
        parameters=[
            ctx.openapi.parameter(
                "query", "format", {"type": "string", "enum": ["json", "jsonp", "msgpack", "html"]}, required=None
            )
        ],
        path="/push",
    )
    assert {
        case.query.get("format")
        for case in iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
        if case.query
        and (query_component := case.meta.components.get(ParameterLocation.QUERY)) is not None
        and query_component.mode == GenerationMode.POSITIVE
    } == {"json", "jsonp", "msgpack", "html"}


def test_no_invalid_body_in_positive_cases_when_the_schema_accepts_nothing(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"id": {"type": "string", "enum": ["a"], "maxLength": 0}},
            "required": ["id"],
        },
        body_required=True,
        parameters=[ctx.openapi.parameter("query", "format", {"type": "string", "enum": ["json", "jsonp"]})],
        path="/push",
    )
    positive = [
        case for case in iter_cases(operation, *ALL_MODES) if case.meta.generation.mode == GenerationMode.POSITIVE
    ]
    assert [case.query for case in positive] == []
    assert [case.body for case in positive if case.body is not NOT_SET] == []


def test_positive_parameter_cases_use_the_body_alternative_that_has_values(ctx):
    media_type = "application/xml"
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/json": {"schema": {"type": "string", "enum": ["a"], "maxLength": 0}},
                media_type: {"schema": {"type": "object", "properties": {"a": {"enum": [1]}}, "required": ["a"]}},
            },
        },
        parameters=[ctx.openapi.parameter("query", "format", {"type": "string", "enum": ["json", "jsonp"]})],
    )
    assert {
        (case.media_type, case.query["format"])
        for case in iter_cases(operation, *ALL_MODES)
        if case.meta.generation.mode == GenerationMode.POSITIVE
    } == {(media_type, "json"), (media_type, "jsonp")}


def test_parameter_mutation_cases_do_not_inherit_negative_body(ctx):
    # When positive body coverage yields nothing (the body schema combines `allOf` with
    # readOnly properties, so template inflation requires fields rewritten to `{"not": {}}`),
    # the engine previously fell back to a negative body as the template substrate.
    # Subsequent parameter-mutation cases (missing required header etc.) inherited that
    # negative body and emitted cases that mix two negatives. Verify no such case is emitted.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "allOf": [{"type": "object"}],
            "properties": {"id": {"readOnly": True, "type": "string"}},
        },
        parameters=[{"name": "X-Token", "in": "header", "required": True, "type": "string"}],
        version="2.0",
    )

    assert [
        (case.meta.phase.data.description, case.body)
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter_location != ParameterLocation.BODY
        and body_mode(case) == GenerationMode.NEGATIVE
    ] == []


def test_duplicate_items_case_leaves_the_declared_example_alone(ctx):
    # The duplicated-items value is built from the declared example, so rewriting its booleans into
    # their wire form must not reach back into the example every other case is built from.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "rules": {
                    "type": "array",
                    "uniqueItems": True,
                    "minItems": 1,
                    "example": [{"enabled": True}],
                    "items": {
                        "type": "object",
                        "properties": {"enabled": {"type": "boolean"}},
                    },
                }
            },
        },
        parameters=[ctx.openapi.parameter("header", "X-Token", {"type": "string"})],
    )
    parameter_cases = [
        case
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter_location != ParameterLocation.BODY
    ]
    assert all(body_mode(case) == GenerationMode.POSITIVE for case in parameter_cases)
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, cases=parameter_cases)


def test_unique_items_on_string_path_parameter_yields_no_negatives(ctx):
    # Arrays travel comma-joined in a path, so any array reads back as a valid string.
    operation = ctx.openapi.load_operation(
        "POST /items/{name}",
        {
            "parameters": [
                {"name": "name", "in": "path", "required": True, "type": "string", "uniqueItems": True},
                {"name": "q", "in": "query", "type": "integer"},
            ],
        },
        version="2.0",
    )
    assert [
        (case.meta.phase.data.description, case.path_parameters)
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.components[ParameterLocation.PATH].mode == GenerationMode.NEGATIVE
    ] == []


def test_positive_number_multiple_above_large_minimum(ctx):
    schema = {"type": "number", "multipleOf": 1.1, "minimum": 7e16}
    operation = body_operation(ctx, schema)
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)


# A keyword constrains only its own type, so a schema without `type` allows values of every other type too.
def test_positive_untyped_schema_with_keywords(ctx):
    operation = body_operation(ctx, {"maximum": 0})
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True)


@pytest.mark.parametrize(
    ("location", "schema", "expected"),
    [
        (ParameterLocation.PATH, {"maxLength": 2}, ["0"]),
        (ParameterLocation.QUERY, {"maxLength": 2}, []),
        (ParameterLocation.HEADER, {"enum": ["a", 1]}, ["a", "1"]),
        (ParameterLocation.BODY, {"maxLength": 2}, []),
    ],
    ids=["path", "query", "header-enum", "form-urlencoded"],
)
def test_positive_untyped_schema_with_keywords_does_not_widen_string_locations(ctx, location, schema, expected):
    path = "/items/{value}" if location == ParameterLocation.PATH else "/items"
    if location == ParameterLocation.BODY:
        operation = body_operation(
            ctx,
            {"type": "object", "properties": {"value": schema}, "required": ["value"]},
            path=path,
            media_type="application/x-www-form-urlencoded",
            version="3.1.0",
        )
    else:
        operation = build_operation(
            ctx,
            parameters=[ctx.openapi.parameter(location, "value", schema)],
            path=path,
            version="3.1.0",
        )
    container = LOCATION_TO_CONTAINER[location]
    cases = [
        case
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if location != ParameterLocation.BODY
        or case.meta.phase.data.description.startswith("Object with valid 'value' value:")
    ]

    assert [getattr(case, container).get("value", NOT_SET) for case in cases] == expected


def test_untyped_header_and_cookie_negatives_are_not_read_as_valid(ctx):
    location = ParameterLocation.HEADER
    # Without `type`, a server may read `true` or `0` as a boolean or a number, which length limits do not apply to.
    operation = build_operation(
        ctx, parameters=[ctx.openapi.parameter(location, "value", {"maxLength": 3})], method="get"
    )
    assert targeted_values(operation, GenerationMode.NEGATIVE, LOCATION_TO_CONTAINER[location], "value") == [
        None,
        "AAAA",
    ]


def test_untyped_header_and_cookie_stay_valid_strings_in_negatives_of_other_parameters(ctx):
    location = ParameterLocation.HEADER
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter(location, "value", {"pattern": "^[a-z]{2}$"}),
            ctx.openapi.parameter(location, "count", {"type": "integer"}),
            ctx.openapi.parameter(location, "flag", {"type": "boolean"}, required=False),
        ],
        method="get",
    )
    values = {
        getattr(case, LOCATION_TO_CONTAINER[location])["value"]
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter in ("count", "flag")
    }
    assert values == {"aa"}


def test_positive_number_boundary_respects_exclusive_bounds(ctx):
    # Boolean `exclusiveMinimum: true` + `exclusiveMaximum: true` combined with `minimum: 0`
    # / `maximum: 1` (legacy OpenAPI 3.0 form). The boundary generator's `+= 1` / `-= 1`
    # adjustments overshoot the other exclusive boundary; emitted values must validate.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "decayFactor": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "exclusiveMinimum": True,
                    "exclusiveMaximum": True,
                }
            },
        },
        version="2.0",
    )
    assert_bodies(
        operation, GenerationMode.POSITIVE, valid=True, validator_cls=operation.schema.adapter.jsonschema_validator_cls
    )


def coverage_phase_cases(ctx, app_runner, raw_schema, mode):
    app = ctx.openapi.make_permissive_flask_app(raw_schema)
    schema = schemathesis.openapi.from_dict(raw_schema)
    schema.config.update(base_url=app_runner.openapi_url(app, path=""))
    schema.config.phases.update(phases=["coverage"])
    schema.config.generation.update(modes=[mode])
    schema.config.checks.update(included_check_names=["not_a_server_error"])
    cases = []

    @schemathesis.hook
    def before_call(context, case, **kwargs):
        cases.append(case)

    for _ in schemathesis.engine.from_schema(schema).execute():
        pass
    return cases


def described_bodies(cases):
    return [
        (case.meta.phase.data.description, case.body)
        for case in cases
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
        and case.meta.phase.data.scenario != CoverageScenario.MISSING_PARAMETER
    ]


def test_negative_body_for_any_of_with_only_a_false_branch(ctx, app_runner):
    raw_schema = build_schema(ctx, body={"anyOf": [False]}, version="3.1.0")
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert described_bodies(cases) == [
        ("Value is not allowed", None),
        ("Value is not allowed", True),
        ("Value is not allowed", False),
        ("Value is not allowed", ""),
        ("Value is not allowed", OVERSIZED),
        ("Value is not allowed", 0),
        ("Value is not allowed", 2**63),
        ("Value is not allowed", [None, None]),
        ("Value is not allowed", {}),
    ]


def test_no_item_negatives_when_items_accept_everything(ctx, app_runner):
    raw_schema = build_schema(ctx, body={"type": "array", "items": True, "maxItems": 1}, version="3.1.0")
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert described_bodies(cases) == [
        ("Incorrect type", 0),
        ("Incorrect type", False),
        ("Incorrect type", None),
        ("Incorrect type", "AAA"),
        ("Incorrect type", {}),
        ("Array with more items than allowed by maxItems", [None, None]),
    ]


def test_negative_additional_property_values_next_to_explicit_true(ctx, app_runner):
    raw_schema = build_schema(
        ctx,
        body={
            "type": "object",
            "additionalProperties": True,
            "properties": {"o": {"type": "object", "additionalProperties": {"type": "integer"}}},
        },
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert [description for description, _ in described_bodies(cases)] == [
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "o: Incorrect type",
        "o: Incorrect type",
        "o: Incorrect type",
        "o: Incorrect type",
        "o: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
        "o -> Object with invalid additional property: Incorrect type",
    ]


def test_negative_object_baseline_independent_of_key_order(ctx):
    sibling = {"required": ["a"]}
    properties = {"properties": {"a": {"type": "integer"}}}
    produced = []
    for body in ({"type": "array", **properties, **sibling}, {"type": "array", **sibling, **properties}):
        cases = iter_cases(body_operation(ctx, body), GenerationMode.NEGATIVE)
        produced.append(sorted((case.meta.phase.data.description, repr(case.body)) for case in cases))
    assert produced[0] == produced[1]


def test_positive_multipart_value_for_binary_one_of_branch(ctx, app_runner):
    raw_schema = build_schema(
        ctx,
        body={
            "type": "object",
            "properties": {"f": {"oneOf": [{"type": "integer"}, {"type": "string", "format": "binary"}]}},
            "required": ["f"],
        },
        media_type="multipart/form-data",
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.POSITIVE)
    assert [(description, type(body["f"]).__name__) for description, body in described_bodies(cases)] == [
        ("Valid object", "int"),
        ("Object with valid 'f' value: Number beyond common integer widths", "int"),
        ("Object with valid 'f' value: Valid string", "Binary"),
    ]


def test_positive_binary_length_boundaries_are_distinct_requests(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"f": {"type": "string", "format": "binary", "minLength": 2, "maxLength": 10}},
            "required": ["f"],
        },
        media_type="multipart/form-data",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    assert [
        (case.meta.phase.data.description, len(case.body["f"].data))
        for case in cases
        if case.meta.phase.data.scenario == CoverageScenario.VALID_OBJECT
    ] == [
        ("Valid object", 2),
        ("Object with valid 'f' value: Near-boundary length string", 3),
        ("Object with valid 'f' value: Maximum length string", 10),
        ("Object with valid 'f' value: Near-boundary length string", 9),
    ]


def test_query_enum_intersection_with_binary_entry(ctx, app_runner):
    # YAML `!!binary` values load as bytes.
    raw_schema = build_schema(
        ctx,
        parameters=[ctx.openapi.parameter("query", "q", {"allOf": [{"enum": [b"a", "x"]}, {"enum": ["x", "y"]}]})],
        method="get",
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.POSITIVE)
    assert [case.query for case in cases] == [{"q": "x"}]


def test_format_negative_with_binary_keyword_values(ctx, app_runner):
    raw_schema = build_schema(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "q", {"type": "string", "format": "date", "default": b"zz"}),
            ctx.openapi.parameter("query", "r", {"type": "string", "format": "date"}),
        ],
        body={"type": "object", "required": ["a"], "properties": {"a": {"type": "string", "example": b"x"}}},
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert [
        (case.query, case.body) for case in cases if case.meta.phase.data.scenario == CoverageScenario.INVALID_FORMAT
    ] == [({"q": b"zz", "r": ""}, {"a": b"x"})]


def test_negative_min_properties_on_string_body_not_repeated(ctx, app_runner):
    raw_schema = build_schema(ctx, body={"type": "string", "minProperties": 1})
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert described_bodies(cases) == [
        ("Incorrect type", 0),
        ("Incorrect type", False),
        ("Incorrect type", None),
        ("Incorrect type", [None, None]),
        ("Incorrect type", {}),
    ]


def test_no_short_header_value_when_pattern_needs_non_latin_characters(ctx, app_runner):
    raw_schema = build_schema(
        ctx,
        parameters=[ctx.openapi.parameter("header", "X-Key", {"type": "string", "pattern": "^€+$", "minLength": 3})],
        method="get",
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.NEGATIVE)
    assert [case.meta.phase.data.description for case in cases if case.meta.phase.data.parameter == "X-Key"] == [
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "Incorrect type",
        "Value not matching the '^€+$' pattern",
        "Missing `X-Key` at header",
    ]


def test_query_binary_default_is_the_positive_value(ctx, app_runner):
    # YAML `!!binary` values load as bytes.
    raw_schema = build_schema(
        ctx,
        parameters=[ctx.openapi.parameter("query", "q", {"type": "string", "default": b"zz"})],
        method="get",
    )
    cases = coverage_phase_cases(ctx, app_runner, raw_schema, GenerationMode.POSITIVE)
    assert [case.query for case in cases] == [{"q": b"zz"}]


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": {"type": "string"}, "example": ["ok"], "default": ["Āx"]},
        {"type": "object", "properties": {"k": {"type": "string"}}, "example": {"k": "ok"}, "default": {"k": "a\nb"}},
    ],
    ids=["array-default", "object-default"],
)
def test_positive_header_containers_skip_hints_the_wire_cannot_hold(ctx, schema):
    operation = build_operation(ctx, parameters=[ctx.openapi.parameter("header", "X-Key", schema)], method="get")
    run_positive_test(operation, assert_requests_call)


def test_max_properties_negative(ctx):
    cases = collect_coverage_cases(
        ctx, {"type": "object", "maxProperties": 2, "additionalProperties": {"type": "string"}}
    )
    exceeding = [c for c in cases if isinstance(c.body, dict) and len(c.body) > 2]
    assert len(exceeding) > 0, f"Should generate objects exceeding maxProperties. Got bodies: {[c.body for c in cases]}"


def test_max_properties_with_additional_properties_false(ctx):
    cases = collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "maxProperties": 2,
            "additionalProperties": False,
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
        },
    )
    exceeding = scenario_cases(cases, CoverageScenario.OBJECT_ABOVE_MAX_PROPERTIES)
    assert len(exceeding) == 0, (
        f"Should NOT generate OBJECT_ABOVE_MAX_PROPERTIES when additionalProperties: false. Got: {exceeding}"
    )


def test_min_properties_with_required(ctx):
    cases = collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "minProperties": 2,
            "required": ["a", "b"],
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
        },
    )
    below = scenario_cases(cases, CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES)
    assert len(below) == 0, (
        f"Should NOT generate OBJECT_BELOW_MIN_PROPERTIES when required >= minProperties. Got: {below}"
    )


def test_min_properties_one_with_additional_properties(ctx):
    cases = collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "additionalProperties": {"type": "array", "items": {"type": "string"}},
            "minProperties": 1,
            "maxProperties": 2,
        },
    )
    assert any(c.body == {} for c in scenario_cases(cases, CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES)), (
        f"Should generate empty object for minProperties: 1 alongside additionalProperties. Got: {[c.body for c in cases]}"
    )


def test_anyof_with_outer_properties_yields_branch_constrained_bodies(ctx):
    # Outer property `status: string` is tightened by each anyOf branch via enum;
    # positive bodies must satisfy at least one branch's enum.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"status": {"type": "string"}},
            "anyOf": [
                {"properties": {"status": {"enum": ["succeeded"]}}},
                {"properties": {"status": {"enum": ["failed", "rejected"]}}},
            ],
        },
        path="/x",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    bad = [
        c.body
        for c in cases
        if isinstance(c.body, dict)
        and "status" in c.body
        and c.body["status"] not in ("succeeded", "failed", "rejected")
    ]
    assert not bad, f"Positive body must satisfy at least one anyOf branch's enum. Got: {bad}"


def test_request_body_example_invalid_against_schema_not_yielded(ctx):
    # Boolean `exclusiveMinimum` (Draft 4) defeats Draft-2020-12 auto-detection; the example
    # missing `riskFreeRate` must still be filtered out as a positive case.
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "portfolios": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "values": {
                                            "type": "array",
                                            "items": {
                                                "type": "number",
                                                "minimum": 0,
                                                "exclusiveMinimum": True,
                                            },
                                            "minItems": 2,
                                        },
                                    },
                                    "required": ["values"],
                                },
                                "minItems": 1,
                            },
                            "riskFreeRate": {"type": "number"},
                        },
                        "required": ["portfolios", "riskFreeRate"],
                    },
                    "examples": {
                        "missing-required": {
                            "value": {"portfolios": [{"values": [100, 95]}]},
                        },
                    },
                }
            },
        },
        path="/x",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    bad = [c.body for c in cases if isinstance(c.body, dict) and "riskFreeRate" not in c.body]
    assert not bad, f"Spec example invalid against schema must not be yielded. Got: {bad}"


def test_required_outside_allof_propagated_into_canonicalised_branches(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "schedule": {"$ref": "#/components/schemas/Wrapper"},
            },
        },
        path="/x",
        components={
            "schemas": {
                "Interval": {"type": "string", "enum": ["WEEKLY", "MONTHLY"]},
                "Base": {
                    "type": "object",
                    "additionalProperties": True,
                    "nullable": True,
                    "properties": {
                        "adjusted_start_date": {"type": "string", "format": "date", "nullable": True},
                        "end_date": {"type": "string", "format": "date", "nullable": True},
                        "start_date": {"type": "string", "format": "date"},
                        "interval": {"$ref": "#/components/schemas/Interval"},
                        "interval_execution_day": {"type": "integer"},
                    },
                },
                "Wrapper": {
                    "additionalProperties": True,
                    "allOf": [
                        {"$ref": "#/components/schemas/Base"},
                        {"type": "object"},
                    ],
                    "required": ["start_date", "interval", "interval_execution_day"],
                },
            }
        },
    )
    cases = collect_cases(operation, GenerationMode.POSITIVE)

    required = ("start_date", "interval", "interval_execution_day")
    bad = []
    for c in cases:
        if not isinstance(c.body, dict):
            continue
        sched = c.body.get("schedule")
        if isinstance(sched, dict) and not all(k in sched for k in required):
            bad.append(sched)
    assert not bad, f"Generated nested object missing outer-required properties. Got: {bad}"


def test_no_positive_body_under_unsatisfiable_allof_chain(ctx):
    # Base forbids `first`/`second` and Wrapper forbids `baseField`, so the required keys can never be present;
    # coverage may only emit schema-invalid negatives - never a relaxed body labelled positive.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"payload": {"$ref": "#/components/schemas/Wrapper"}},
            "required": ["payload"],
        },
        path="/x",
        components={
            "schemas": {
                "Base": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"baseField": {"type": "string"}},
                },
                "Wrapper": {
                    "type": "object",
                    "additionalProperties": False,
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                    "properties": {
                        "first": {"type": "string"},
                        "second": {"type": "string"},
                    },
                    "required": ["first", "second"],
                },
            }
        },
    )
    validator = body_validator(operation)
    cases = []

    def collect(case):
        if case.meta.phase.name == TestPhase.COVERAGE:
            cases.append(case)

    run_test(operation, collect)

    assert {(body_mode(case), validator.is_valid(case.body)) for case in cases} == {(GenerationMode.NEGATIVE, False)}


def test_ref_with_type_sibling_dropped_in_openapi_3_0(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "Field": {
                    "$ref": "#/components/schemas/Inner",
                    "type": "string",
                },
            },
        },
        path="/x",
        components={
            "schemas": {
                "Inner": {
                    "type": "object",
                    "properties": {"foo": {"type": "string"}},
                    "required": ["foo"],
                },
            }
        },
    )
    cases = collect_cases(operation, GenerationMode.POSITIVE)

    field_strings = [c.body for c in cases if isinstance(c.body, dict) and isinstance(c.body.get("Field"), str)]
    assert not field_strings, f"Field generated as string despite $ref to object. Got: {field_strings}"


def test_additional_property_respects_max_properties(ctx):
    cases = collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "minProperties": 1,
            "maxProperties": 1,
            "additionalProperties": {"type": "integer"},
        },
        positive=True,
    )
    exceeding = [
        c
        for c in scenario_cases(cases, CoverageScenario.OBJECT_ADDITIONAL_PROPERTY)
        if isinstance(c.body, dict) and len(c.body) > 1
    ]
    assert not exceeding, (
        f"OBJECT_ADDITIONAL_PROPERTY positive case must respect maxProperties. Got: {[c.body for c in exceeding]}"
    )


def test_min_properties_fewer_than_required(ctx):
    cases = collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "minProperties": 1,
            "required": ["a", "b", "c"],
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}, "c": {"type": "string"}},
        },
    )
    below = scenario_cases(cases, CoverageScenario.OBJECT_BELOW_MIN_PROPERTIES)
    assert len(below) == 0, (
        f"Should NOT generate OBJECT_BELOW_MIN_PROPERTIES when required > minProperties. Got: {below}"
    )


def test_missing_content_type_header(ctx):
    # Regression: "missing Content-Type header" test case should not include Content-Type in request
    operation = body_operation(
        ctx,
        {"type": "object"},
        parameters=[
            ctx.openapi.parameter("header", "Content-Type", {"type": "string"}),
        ],
    )

    missing_content_type_case = None

    def find_case(case):
        nonlocal missing_content_type_case
        if case.meta.phase.name != TestPhase.COVERAGE:
            return
        phase_data = case.meta.phase.data
        if phase_data.scenario == CoverageScenario.MISSING_PARAMETER and phase_data.parameter.lower() == "content-type":
            missing_content_type_case = case

    run_negative_test(operation, find_case)

    assert missing_content_type_case is not None, "Should generate missing Content-Type case"

    kwargs = missing_content_type_case.as_transport_kwargs(base_url="http://127.0.0.1")
    request = Request(**kwargs).prepare()
    assert "Content-Type" not in request.headers, (
        f"Missing Content-Type test should not have Content-Type header, got: {dict(request.headers)}"
    )


def test_path_template_with_dot_prefixed_placeholder(ctx):
    # RFC 6570 label expansion (`{.format}`) appears in real schemas; coverage used to abort the operation.
    operation = build_operation(
        ctx,
        path="/projects/{id}{.format}",
        method="get",
        parameters=[
            ctx.openapi.parameter("path", "id", {"type": "string"}),
            ctx.openapi.parameter("path", ".format", {"type": "string", "enum": ["json"]}),
        ],
    )
    config = SanitizationConfig(enabled=False)
    paths = set()
    for case in iter_cases(operation, *GenerationMode):
        prepared = prepare_request(case, headers=None, config=config)
        paths.add(prepared.url)
    assert paths


def parse_as_octets(value):
    raise TypeError("Octets must be bytes")


@pytest.mark.parametrize(
    ("strategy", "error", "message"),
    [
        (st.text(min_size=5, max_size=2), InvalidArgument, "Cannot have max_size=2 < min_size=5"),
        (st.text().map(parse_as_octets), TypeError, "Octets must be bytes"),
    ],
    ids=["contradictory-sizes", "failing-map"],
)
@pytest.mark.parametrize("mode", ALL_MODES, ids=[mode.value for mode in ALL_MODES])
def test_error_in_custom_format_strategy_is_reported(ctx, strategy, error, message, mode):
    schemathesis.openapi.format("octets", strategy)
    operation = body_operation(ctx, {"type": "string", "format": "octets"})
    with pytest.raises(error, match=message):
        iter_cases(operation, mode)


def test_path_parameter_with_slash_in_custom_format(ctx):
    # See GH-3527
    schemathesis.openapi.format("ipv4-network", st.sampled_from(["0.0.0.0/0"]))
    operation = build_operation(
        ctx,
        path="/blocks/{block}",
        method="get",
        parameters=[ctx.openapi.parameter("path", "block", {"type": "string", "format": "ipv4-network"})],
    )

    path_values = [case.path_parameters.get("block") for case in collect_cases(operation, GenerationMode.POSITIVE)]

    assert path_values, "No coverage cases generated"
    assert all(v == "0.0.0.0%2F0" for v in path_values), f"Unexpected values: {path_values}"


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "format": "percent-escape"}, "a%2540b"),
        ({"type": "string", "default": "a%40b"}, "a%40b"),
    ],
    ids=["generated", "default"],
)
def test_path_parameter_percent_escape(ctx, schema, expected):
    # A generated `%` is a literal character, while values the schema lists may be written percent-encoded
    schemathesis.openapi.format("percent-escape", st.just("a%40b"))
    operation = build_operation(
        ctx,
        path="/accounts/{email}",
        method="get",
        parameters=[ctx.openapi.parameter("path", "email", schema)],
    )

    path_values = {case.path_parameters.get("email") for case in collect_cases(operation, GenerationMode.POSITIVE)}

    assert path_values == {expected}


PERCENT_ESCAPE = {"type": "string", "format": "percent-escape"}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (PERCENT_ESCAPE, {"a%2540b"}),
        ({"type": "array", "items": PERCENT_ESCAPE, "minItems": 2, "maxItems": 2}, {"a%2540b,a%2540b"}),
        ({"type": "array", "items": {"enum": ["a%40b"]}, "minItems": 2, "maxItems": 2}, {"a%40b,a%40b"}),
        ({"type": "array", "items": {"type": "string"}, "example": ["a%40b", "x"]}, {"", "a%40b,x"}),
        ({"type": "object", "properties": {"k": {"type": "string"}}, "example": {"k": "a%40b"}}, {"", "k=a%40b"}),
    ],
    ids=["generated", "generated-items", "enum-items", "array-example", "object-example"],
)
def test_cookie_percent_escape(ctx, schema, expected):
    schemathesis.openapi.format("percent-escape", st.just("a%40b"))
    operation = build_operation(ctx, parameters=[{"name": "c", "in": "cookie", "required": True, "schema": schema}])

    sent = {
        case.as_transport_kwargs(base_url="http://127.0.0.1")["cookies"]["c"]
        for case in collect_cases(operation, GenerationMode.POSITIVE)
    }

    assert sent == expected


def test_path_parameter_enum_value_with_slash_is_covered(ctx):
    # An enum member containing "/" must still be tried, percent-encoded, not dropped.
    operation = build_operation(
        ctx,
        path="/metrics/{metricId}",
        method="get",
        parameters=[
            ctx.openapi.parameter("path", "metricId", {"type": "string", "enum": ["requests/count", "users/count"]})
        ],
    )

    path_values = {case.path_parameters.get("metricId") for case in collect_cases(operation, GenerationMode.POSITIVE)}

    assert "requests%2Fcount" in path_values, f"Unexpected values: {path_values}"


def test_xml_constrained_string_field_generates_violations(ctx):
    # Constrained string schemas (e.g. minLength) should produce violations in negative mode.
    cases = collect_cases(
        body_operation(
            ctx,
            {"type": "object", "properties": {"x-prop": {"type": "string", "minLength": 5}}, "required": ["x-prop"]},
            media_type="application/xml",
        ),
        GenerationMode.NEGATIVE,
    )
    violation_bodies = [
        c.body
        for c in cases
        if isinstance(c.body, dict) and isinstance(c.body.get("x-prop"), str) and len(c.body["x-prop"]) < 5
    ]
    assert violation_bodies, "Constrained XML string fields should generate constraint violations"


def test_xml_none_property_mutation_filtered_when_schema_accepts_empty_string(ctx):
    # A null goes out as an empty element, which a server ignoring `xsi:nil` reads as "", valid here.
    cases = collect_cases(
        body_operation(
            ctx,
            {"type": "object", "properties": {"x-prop": {"type": "string", "maxLength": 0}}, "required": ["x-prop"]},
            media_type="application/xml",
        ),
        GenerationMode.NEGATIVE,
    )
    null_property_mutations = [
        c for c in cases if isinstance(c.body, dict) and "x-prop" in c.body and c.body["x-prop"] is None
    ]
    assert null_property_mutations == [], (
        f"None mutation for XML string field with maxLength:0 should be filtered, got: {null_property_mutations}"
    )


@pytest.mark.parametrize(
    ("definition", "required", "value", "expected"),
    [
        ({"type": "integer"}, [], None, True),
        ({"type": "string", "minLength": 1, "maxLength": 10}, [], None, True),
        ({"type": "array", "items": {"type": "integer"}, "minItems": 1, "xml": {"wrapped": True}}, [], None, True),
        ({"type": "array", "items": {"type": "integer"}}, ["a"], None, False),
        ({"type": "integer", "xml": {"attribute": True}}, [], None, False),
        ({"allOf": [{"type": "integer", "xml": None}]}, [], None, True),
        ({"type": "integer", "nullable": True}, [], [None, None], False),
        ({"type": "string", "maxLength": 10}, [], [None, None], False),
    ],
    ids=[
        "integer",
        "non-empty-string",
        "non-empty-wrapped-array",
        "unwrapped-array",
        "optional-attribute",
        "empty-xml-in-branch",
        "repeated-nullable-integer",
        "repeated-string",
    ],
)
def test_xml_null_is_negative_only_if_its_empty_form_is_invalid(ctx, definition, required, value, expected):
    operation = body_operation(
        ctx, {"type": "object", "properties": {"a": definition}, "required": required}, media_type="application/xml"
    )
    assert ({"a": value} in [case.body for case in collect_cases(operation, GenerationMode.NEGATIVE)]) is expected


@pytest.mark.parametrize(
    ("name_schema", "lengths"),
    [
        ({"type": "string", "minLength": 2}, [2, 3, OVERSIZED_STRING_LENGTH]),
        ({"type": "string", "maxLength": 1}, [1]),
        ({"type": "string", "maxLength": 0}, [0]),
        ({"type": "string", "enum": ["", "a"]}, [0, 1]),
        ({"type": "string", "const": ""}, [0]),
    ],
    ids=["min-length-two", "max-length-one", "max-length-zero", "enum", "const"],
)
def test_xml_positive_string_lengths(ctx, name_schema, lengths):
    # The empty string is only avoided where the schema still allows a non-empty one.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"name": name_schema}, "required": ["name"]},
        media_type="application/xml",
    )
    assert [len(case.body["name"]) for case in iter_cases(operation, GenerationMode.POSITIVE)] == lengths


@pytest.mark.parametrize("mode", ALL_MODES, ids=["positive", "negative"])
@pytest.mark.parametrize(
    "items",
    [
        {"type": "string", "pattern": "^[\\x00-\\x1f]{1,2}$"},
        {"type": "string", "format": "regex"},
    ],
    ids=["pattern", "format"],
)
def test_xml_body_has_no_forbidden_characters(ctx, items, mode):
    operation = body_operation(
        ctx,
        {"type": "array", "items": items, "minItems": 10, "uniqueItems": True},
        media_type="application/xml",
        version="3.1.0",
    )
    for case in iter_cases(operation, mode):
        if isinstance(case.body, list):
            for item in case.body:
                # XML parsers reject documents with forbidden characters
                ElementTree.fromstring(f"<a>{escape(str(item))}</a>")


def test_xml_optional_ref_object_property_populated_in_positive_cases(ctx):
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Wrapper"},
        media_type="application/xml",
        components={
            "schemas": {
                "Wrapper": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Child"},
                    },
                    "required": ["id"],
                },
                "Child": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            }
        },
    )
    cases = collect_cases(operation, GenerationMode.POSITIVE)
    with_child = [
        c.body
        for c in cases
        if isinstance(c.body, dict) and isinstance(c.body.get("child"), dict) and "value" in c.body["child"]
    ]
    assert with_child, (
        f"Expected at least one positive case populating optional 'child'; got: {[c.body for c in cases]}"
    )


def test_query_method_excluded_from_unexpected_when_defined(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/search": {
                "query": {},
                "post": {},
            }
        },
        version="3.2.0",
    )
    operation = schema["/search"]["post"]

    assert "QUERY" not in {case.method for case in _unspecified_method_cases(operation)}


@pytest.mark.parametrize(
    "config",
    [{}, {"operations": [{"include-path": "/other", "request-timeout": 5}]}],
    ids=["no-config", "operations-config"],
)
def test_unexpected_methods_respect_schema_exclude(ctx, config):
    schema = ctx.openapi.load_schema({"/items": {"get": {}}}, config=SchemathesisConfig.from_dict(config))
    operation = schema.exclude(method="TRACE")["/items"]["get"]

    methods = {case.method for case in _unspecified_method_cases(operation)}
    assert "DELETE" in methods and "TRACE" not in methods


def test_hostname_format_generation_and_validation_consistent(ctx):
    # See GH-3567: generated values should be validated with the same draft semantics.
    body_schema = {"type": "string", "format": "hostname"}
    assert collect_coverage_cases(ctx, body_schema, positive=True)
    assert collect_coverage_cases(ctx, body_schema, positive=False)


def test_duration_format_generates_required_query_positive_cases(ctx):
    # Required query parameters should not be omitted for duration format.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "duration", {"type": "string", "format": "duration"})],
        version="3.0.2",
    )
    validator_cls = operation.schema.adapter.jsonschema_validator_cls
    validator = validator_cls({"type": "string", "format": "duration"}, validate_formats=True)
    cases = []

    def test(case):
        if case.meta.phase.name != TestPhase.COVERAGE:
            return
        value = case.query.get("duration") if case.query else None
        assert value is not None
        assert validator.is_valid(value)
        cases.append(case)

    run_positive_test(operation, test)

    assert cases


def test_positive_body_covers_nested_enum_under_an_all_of_that_cannot_be_merged(ctx):
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Payload"},
        path="/x",
        components={
            "schemas": {
                "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Payload": {
                    "type": "object",
                    "additionalProperties": {"type": "object"},
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                    "properties": {
                        "conditions": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["Succeeded", "Failed"]},
                        }
                    },
                },
            }
        },
    )
    assert {
        entry
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if isinstance(case.body, dict)
        for entry in case.body.get("conditions", [])
    } == {"Succeeded", "Failed"}


def test_positive_body_drawn_whole_when_an_inherited_property_cannot_be_merged(ctx):
    # No single pattern combines both, so `code` is drawn against them together.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Payload"},
        path="/x",
        components={
            "schemas": {
                "Base": {
                    "type": "object",
                    "properties": {"code": {"type": "string", "pattern": "^a", "minLength": 2, "maxLength": 2}},
                    "required": ["code"],
                },
                "Payload": {
                    "type": "object",
                    "maxProperties": 1,
                    "additionalProperties": {"type": "string", "pattern": "b$", "minLength": 2, "maxLength": 2},
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                },
            }
        },
    )

    assert [(case.body, case.meta.phase.data.scenario) for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        ({"code": "ab"}, CoverageScenario.DEFAULT_POSITIVE_TEST)
    ]


def test_no_positive_body_when_an_inherited_required_property_accepts_nothing(ctx):
    # `code` has to be a string and an integer at once, so no object fits.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Payload"},
        path="/x",
        components={
            "schemas": {
                "Base": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
                "Payload": {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                },
            }
        },
    )

    assert iter_cases(operation, GenerationMode.POSITIVE) == []


def test_reference_cycle_through_a_combinator_branch(ctx):
    # A branch resolved before the walk has no `$ref` for the cycle guard to count.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Block"},
        path="/x",
        components={
            "schemas": {
                "Block": {
                    "type": "object",
                    "properties": {
                        "calls": {
                            "type": "array",
                            "items": {"oneOf": [{"$ref": "#/components/schemas/Block"}]},
                        }
                    },
                }
            }
        },
    )
    assert iter_cases(operation, GenerationMode.POSITIVE)


def test_positive_body_descends_past_a_second_use_of_a_shared_base(ctx):
    # A base reused at two nesting levels must not stop the walk at a pointer it has nothing to do with.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Outer"},
        path="/x",
        components={
            "schemas": {
                "Base": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Outer": {
                    "type": "object",
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                    "properties": {"inner": {"$ref": "#/components/schemas/Middle"}},
                },
                "Middle": {
                    "type": "object",
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                    "properties": {"leaf": {"$ref": "#/components/schemas/Leaf"}},
                },
                "Leaf": {
                    "type": "object",
                    "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                },
            }
        },
    )
    assert {
        tuple(case.body["inner"]["leaf"]["tags"])
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if isinstance(case.body, dict) and "tags" in case.body.get("inner", {}).get("leaf", {})
    } == {(), ("",), (OVERSIZED,)}


def test_positive_body_descends_past_a_third_use_of_a_shared_base(ctx):
    # A base with no `$ref` of its own cannot recur, so a third nesting level leaves the walk below it intact.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "allOf": [{"$ref": "#/components/schemas/Base"}],
            "properties": {
                "inner": {
                    "type": "object",
                    "allOf": [{"$ref": "#/components/schemas/Base"}],
                    "properties": {"pools": {"type": "array", "items": {"$ref": "#/components/schemas/Base"}}},
                }
            },
        },
        path="/x",
        components={"schemas": {"Base": {"type": "object", "properties": {"id": {"type": "string"}}}}},
    )
    assert {
        json.dumps(case.body["inner"]["pools"])
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if isinstance(case.body, dict) and "pools" in case.body.get("inner", {})
    } == {"[]", '[{"id": ""}]', "[{}]", json.dumps([{"id": OVERSIZED}])}


def test_negative_only_mode_emits_required_and_optional_combinations(ctx):
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", name, {"type": "integer", "minimum": 1}, required=name == "q")
            for name in ("q", "r", "s")
        ],
        path="/items",
        method="get",
    )

    def combination_queries(*modes):
        # Combinations include the required parameter and leave out at least one optional one.
        return [
            case.query
            for case in iter_cases(operation, *modes)
            if case.meta.generation.mode == GenerationMode.NEGATIVE
            and "q" in case.query
            and not {"r", "s"} <= case.query.keys()
        ]

    assert combination_queries(GenerationMode.NEGATIVE) == combination_queries(
        GenerationMode.POSITIVE, GenerationMode.NEGATIVE
    )


def test_negative_combinations_are_invalid_under_the_declared_parameter_schema(ctx):
    # An unanchored pattern allows any string, so a length-bounded rewrite of it must not leak into negatives.
    declared = {"type": "string", "pattern": "[a-z]*", "maxLength": 8}
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "q", {"type": "integer"}),
            ctx.openapi.parameter("query", "t", declared, required=False),
            ctx.openapi.parameter("query", "u", {"type": "integer"}, required=False),
        ],
        path="/items",
        method="get",
    )
    validator = jsonschema_rs.validator_for(declared)

    assert [
        case.query
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.generation.mode == GenerationMode.NEGATIVE
        and case.meta.phase.data.parameter == "t"
        and validator.is_valid(case.query["t"])
    ] == []


def test_unsatisfiable_required_param_emits_no_positive_case(ctx):
    # An unsatisfiable required parameter leaves no valid positive request, even when mixed mode seeds the
    # template with a negative value.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "f", {"type": "number", "format": "float", "exclusiveMinimum": 10**1000})
        ],
        path="/route",
        method="get",
        version="3.1.0",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    positive = [case.query for case in cases if case.meta.generation.mode == GenerationMode.POSITIVE]
    assert positive == [], positive


def test_unsatisfiable_required_param_suppresses_positive_from_other_params(ctx):
    # A second, satisfiable parameter must not produce any positive case while a sibling required
    # parameter is unsatisfiable: the whole operation has no valid positive request.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "f", {"type": "number", "format": "float", "exclusiveMinimum": 10**1000}),
            ctx.openapi.parameter("header", "h", {"type": "integer", "minimum": 1, "maximum": 100}, required=False),
        ],
        path="/route",
        method="get",
        version="3.1.0",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    positive = [case for case in cases if case.meta.generation.mode == GenerationMode.POSITIVE]
    assert positive == [], [(case.query, case.headers) for case in positive]


def test_unsatisfiable_required_header_emits_no_positive_case(ctx):
    # An optional sibling or a request body must not revive the positive cases the unsatisfiable header rules out.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter(
                "header", "X-Required", {"type": "number", "format": "float", "exclusiveMinimum": 10**1000}
            ),
            ctx.openapi.parameter("header", "X-Optional", {"type": "string"}, required=False),
        ],
        body={"type": "object", "properties": {"a": {"type": "string"}}},
        path="/route",
        method="post",
        version="3.1.0",
    )
    cases = iter_cases(operation, *GenerationMode)
    positive = [case for case in cases if case.meta.generation.mode == GenerationMode.POSITIVE]
    assert positive == [], [(case.headers, case.body) for case in positive]


def test_missing_required_header_case_uses_invalid_template_body(ctx):
    # In NEGATIVE-only mode the template body is set from the first negative mutation
    # (e.g. `0`). MISSING_PARAMETER test cases inherit that invalid body, so a server
    # that validates body before header returns 422 and header validation is never reached
    # - a false negative for missing_required_header.
    body_schema = {
        "oneOf": [
            {"type": "null"},
            {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        ]
    }
    operation = body_operation(
        ctx,
        body_schema,
        parameters=[ctx.openapi.parameter("header", "X-Required-Header", {"type": "string"})],
        path="/test",
    )
    validator = operation.schema.adapter.jsonschema_validator_cls(body_schema, validate_formats=False)

    missing_header_cases = [
        case
        for case in scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.MISSING_PARAMETER)
        if case.meta.phase.data.parameter == "X-Required-Header"
    ]

    assert missing_header_cases, "Expected at least one MISSING_PARAMETER case for X-Required-Header"
    # Template body must be valid so the server reaches header validation, not body rejection.
    assert all(validator.is_valid(case.body) for case in missing_header_cases), (
        f"Missing-header cases must have a valid body, got: {[case.body for case in missing_header_cases]}"
    )


BODY_WITH_REQUIRED_PROPERTY = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}


def _required_parameter_cases(ctx, location):
    operation = body_operation(
        ctx,
        BODY_WITH_REQUIRED_PROPERTY,
        parameters=[ctx.openapi.parameter(location, "X-Token", {"type": "string"})],
    )
    return collect_cases(operation, GenerationMode.NEGATIVE)


def _component_mode(case, location):
    info = case.meta.components.get(location)
    return info.mode if info is not None else None


def test_required_parameter_without_negative_value_kept_in_negative_cases(ctx):
    location = "header"
    # A case that means to mutate the body must not also drop a required parameter it cannot mutate.
    parameter_location = ParameterLocation(location)
    assert {
        (
            tuple(sorted(getattr(case, parameter_location.container_name).items())),
            _component_mode(case, parameter_location),
        )
        for case in _required_parameter_cases(ctx, location)
        if case.meta.phase.data.parameter != "X-Token" and case.meta.phase.data.scenario not in MEDIA_TYPE_PROBES
    } == {((("X-Token", ""),), GenerationMode.POSITIVE)}


def test_missing_required_parameter_case_omits_only_that_parameter(ctx):
    location = "header"
    parameter_location = ParameterLocation(location)
    assert [
        (
            getattr(case, parameter_location.container_name),
            _component_mode(case, parameter_location),
            case.meta.generation.mode,
            case.meta.phase.data.scenario,
        )
        for case in _required_parameter_cases(ctx, location)
        if case.meta.phase.data.parameter == "X-Token"
    ] == [({}, GenerationMode.NEGATIVE, GenerationMode.NEGATIVE, CoverageScenario.MISSING_PARAMETER)]


def _missing_body_cases(operation):
    return [
        case
        for case in scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.MISSING_PARAMETER)
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
    ]


def test_missing_required_body_case_sends_no_content_type(ctx):
    operation = body_operation(ctx, BODY_WITH_REQUIRED_PROPERTY)
    (case,) = _missing_body_cases(operation)

    prepared = prepare_request(case, headers=None, config=SanitizationConfig(enabled=False))

    assert prepared.body is None
    assert "Content-Type" not in prepared.headers


def test_missing_body_case_removes_the_content_type_negation_it_drops(ctx):
    # The body-less request never sends the mutated `Content-Type`, so its headers contain no negation.
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "header", "Content-Type", {"type": "string", "enum": ["application/zip"]}, required=False
                ),
                ctx.openapi.parameter("header", "X-Token", {"type": "string"}),
            ],
            "requestBody": ctx.openapi.request_body(BODY_WITH_REQUIRED_PROPERTY),
            "responses": DEFAULT_RESPONSES,
        },
    )

    assert [
        (dict(case.headers), _component_mode(case, ParameterLocation.HEADER)) for case in _missing_body_cases(operation)
    ] == [({"X-Token": ""}, GenerationMode.POSITIVE)]


def test_missing_required_body_case_accepts_unsupported_media_type(ctx, response_factory):
    # A body-less request has no `Content-Type`, so 415 is a conformant rejection.
    operation = body_operation(ctx, BODY_WITH_REQUIRED_PROPERTY)
    (case,) = _missing_body_cases(operation)

    assert negative_data_rejection(check_context(), response_factory.requests(status_code=415), case) is None


def test_no_missing_body_case_for_optional_body(ctx):
    operation = body_operation(ctx, BODY_WITH_REQUIRED_PROPERTY, body_required=False)

    assert _missing_body_cases(operation) == []


UNRESOLVABLE_REQUIRED_BODY = {
    "required": True,
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Missing"}}},
}


def test_only_missing_body_case_when_required_body_reference_is_unresolvable(ctx):
    operation = build_operation(ctx, request_body=UNRESOLVABLE_REQUIRED_BODY)

    assert [
        (case.body, case.media_type, case.meta.generation.mode, case.meta.phase.data.description)
        for case in iter_cases(operation, *GenerationMode)
    ] == [(NOT_SET, None, GenerationMode.NEGATIVE, "Missing request body")]


def test_no_positive_cases_when_required_body_reference_is_unresolvable(ctx):
    operation = build_operation(ctx, request_body=UNRESOLVABLE_REQUIRED_BODY)

    assert iter_cases(operation, GenerationMode.POSITIVE) == []


PARTIALLY_UNRESOLVABLE_REQUIRED_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        },
        "application/xml": {"schema": {"$ref": "#/components/schemas/Missing"}},
    },
}


def test_resolvable_media_type_is_covered_when_sibling_reference_is_unresolvable(ctx):
    operation = build_operation(
        ctx,
        request_body=PARTIALLY_UNRESOLVABLE_REQUIRED_BODY,
        parameters=[ctx.openapi.parameter("query", "tag", {"type": "string"})],
    )

    assert {
        (case.media_type, case.meta.phase.data.parameter_location)
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
    } == {
        (None, ParameterLocation.BODY),
        ("application/json", None),
        ("application/json", ParameterLocation.BODY),
        ("application/json", ParameterLocation.HEADER),
        ("application/json", ParameterLocation.QUERY),
    }


def test_missing_required_header_case_respects_before_call_hook_restoring_header(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("header", "X-Required-Header", {"type": "string"})],
        path="/items",
        method="put",
    )

    missing_header_case = next(
        case
        for case in scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.MISSING_PARAMETER)
        if case.meta.phase.data.parameter == "X-Required-Header"
    )

    assert missing_header_case.meta.generation.mode == GenerationMode.NEGATIVE

    missing_header_case.headers["X-Required-Header"] = "restored"

    assert missing_header_case.meta.generation.mode == GenerationMode.POSITIVE

    kwargs = missing_header_case.as_transport_kwargs(base_url="http://127.0.0.1")
    assert kwargs["headers"].get("X-Required-Header") == "restored"


@pytest.mark.parametrize(("name", "result"), [("filter_case", False), ("map_case", None)])
def test_hook_drops_cases_in_coverage_phase(ctx, name, result):
    loaded = schemathesis.openapi.from_dict(
        build_schema(
            ctx,
            parameters=[ctx.openapi.parameter("query", "key", {"type": "integer"}, required=None)],
            method="get",
        )
    )
    operation = loaded["/foo"]["get"]

    assert generate_hooked_cases(operation, GenerationMode.POSITIVE), "Expected coverage cases before filtering"

    @loaded.hook(name)
    def drop(context, case):
        return result

    assert generate_hooked_cases(operation, GenerationMode.POSITIVE) == []


def test_map_case_hook_applied_in_coverage_phase(ctx):
    loaded = schemathesis.openapi.from_dict(
        build_schema(
            ctx,
            parameters=[ctx.openapi.parameter("query", "key", {"type": "integer"}, required=None)],
            method="get",
        )
    )

    @loaded.hook
    def map_case(context, case):
        if case.query is not None:
            case.query["injected"] = "yes"
        return case

    operation = loaded["/foo"]["get"]
    cases = generate_hooked_cases(operation, GenerationMode.POSITIVE)

    assert cases, "Expected at least one coverage case"
    assert all(c.query is None or c.query.get("injected") == "yes" for c in cases), (
        "map_case hook should have injected 'injected' into every query"
    )


@pytest.mark.parametrize("hook_name", ["map_case", "before_call"])
def test_hook_edits_stay_in_their_case(ctx, app_runner, hook_name):
    tags = {"type": "array", "items": {"type": "string"}, "minItems": 1}
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("path", "id", {"type": "integer"}),
            ctx.openapi.parameter("query", "tags", tags),
        ],
        body={"type": "object", "properties": {"tags": tags, "name": {"type": "string"}}, "required": ["tags"]},
        path="/items/{id}",
    )

    def edit(case):
        case.path_parameters["edits"] = case.path_parameters.get("edits", 0) + 1
        return case

    if hook_name == "map_case":
        schemathesis.hook(hook_name)(lambda context, case: edit(case))
    else:
        schemathesis.hook(hook_name)(lambda context, case, kwargs: edit(case))
    cases = generate_hooked_cases(operation, GenerationMode.NEGATIVE)
    if hook_name == "before_call":
        base_url = app_runner.openapi_url(Flask(__name__), path="")
        for case in cases:
            case.call(base_url=base_url)
    assert {case.path_parameters["edits"] for case in cases} == {1}


def test_content_json_query_params_single_encoding_in_coverage(ctx):
    # See GH-3701
    operation = body_operation(
        ctx,
        {"type": "array", "items": {"type": "string"}},
        parameters=[
            {
                "name": "filters",
                "in": "query",
                "required": True,
                "content": {"application/json": {"schema": {"type": "array", "example": []}}},
            },
        ],
    )

    cases = iter_cases(operation, GenerationMode.POSITIVE)

    assert len(cases) >= 2
    for case in cases:
        if case.query is None:
            continue
        raw = case.query.get("filters")
        if raw is None:
            continue
        assert isinstance(raw, str), f"Expected JSON string, got {type(raw).__name__}: {raw!r}"
        parsed = json.loads(raw)
        assert isinstance(parsed, list), "filters should decode to a list after single JSON encoding"


# YAML 1.1 parsers read a bare `on:` as the boolean key `True`.
BOOLEAN_KEY_BODY_SCHEMA = {
    "type": "object",
    "properties": {
        True: {"type": "string"},
        "name": {"type": "string"},
    },
}


def boolean_key_operation(ctx, location, property_schema):
    object_schema = {"type": "object", "properties": {True: property_schema, "name": {"type": "string"}}}
    if location == "query":
        parameters = [ctx.openapi.parameter("query", "key", object_schema)]
        return build_operation(ctx, parameters, path="/hooks")
    return body_operation(ctx, object_schema, path="/hooks")


def test_coverage_boolean_property_key(ctx):
    operation = boolean_key_operation(ctx, "query", {"type": "string", "enum": ["ALPHA"]})
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    values = [case.query for case in cases]
    assert {"true": "ALPHA", "name": ""} in values


def test_coverage_boolean_property_key_malformed_keyword(ctx):
    operation = boolean_key_operation(ctx, "body", {"type": "string", "minLength": "x"})
    with pytest.raises(InvalidSchema) as exc:
        iter_cases(operation, GenerationMode.POSITIVE)
    assert (exc.value.path, exc.value.method) == ("/hooks", "post")


def test_non_array_examples_are_ignored(ctx):
    malformed = {"type": "integer", "examples": 5}
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/components/schemas/A"}},
            "required": ["a"],
        },
        version="3.0.2",
        components={"schemas": {"A": malformed}},
    )
    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE) if case.body is not NOT_SET]
    assert bodies == [{"a": 0}, {"a": 2**63}]


def test_coverage_negative_max_length_preserved_in_optimized_schema(ctx):
    # When a pattern's outer '?' is rewritten to '{0,1}' without encoding maxLength
    # into the inner quantifiers, maxLength must survive in optimized_schema so the
    # conformance checker can flag over-long strings as schema-invalid.
    body_schema = {
        "type": "string",
        "maxLength": 10,
        "minLength": 0,
        "pattern": r"^(?:[A-Z0-9](?:[A-Z0-9][- ]?)*[A-Z0-9])?$",
    }
    operation = body_operation(ctx, body_schema, path="/zipcode")

    optimized_schema = optimized_body_schema(operation)
    assert "maxLength" in optimized_schema, f"maxLength must be preserved in optimized_schema; got: {optimized_schema}"

    max_length_cases = [
        case
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if isinstance(case.body, str) and len(case.body) > 10
    ]
    assert max_length_cases, "Expected at least one NEGATIVE case with a body string longer than maxLength=10"
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, cases=max_length_cases)


def test_coverage_body_with_boolean_property_key_negative(ctx):
    operation = body_operation(
        ctx,
        BOOLEAN_KEY_BODY_SCHEMA,
        parameters=[ctx.openapi.parameter("header", "X-Hook-Key", {"type": "string"})],
        path="/hooks",
    )

    assert iter_cases(operation, GenerationMode.NEGATIVE)


def test_coverage_form_urlencoded_binary_format_negative(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["file", "name"],
            "properties": {
                "file": {"type": "string", "format": "binary"},
                "name": {"type": "string"},
            },
        },
        media_type="application/x-www-form-urlencoded",
        path="/upload",
    )

    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    assert len(cases) > 0
    for case in cases:
        assert case.meta.phase.name == TestPhase.COVERAGE


def test_coverage_positive_body_only_long_enough_pattern_branch_satisfies_format(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "issued": {
                    "type": "string",
                    "format": "date",
                    "pattern": "^(2020-01-02|x)$",
                    "minLength": 2,
                    "maxLength": 10,
                }
            },
        },
        path="/reports",
    )
    assert assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=iter_cases) == [
        {"issued": "2020-01-02"},
        {},
    ]


def test_coverage_positive_body_only_long_enough_pattern_branch_violates_format(ctx):
    # No other match fits the length window, so the property goes instead of shipping a non-date.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "issued": {
                    "type": "string",
                    "format": "date",
                    "pattern": "^(20200102|x)$",
                    "minLength": 2,
                    "maxLength": 8,
                }
            },
        },
        path="/reports",
    )
    assert assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=iter_cases) == [{}]


def test_items_with_conflicting_object_type_gets_negative_coverage(ctx):
    # The body itself can never be POSITIVE, but `items`' own sub-schema should still see a valid draw.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "items": {
                "type": "object",
                "properties": {"kind": {"type": "string", "example": "removeUserTargets"}},
            },
        },
    )
    cases = collect_cases(operation, GenerationMode.NEGATIVE)

    with_valid_array = [
        c
        for c in cases
        if isinstance(c.body, list)
        and c.body
        and all(isinstance(item, dict) and item.get("kind") == "removeUserTargets" for item in c.body)
    ]
    assert with_valid_array, (
        f"Expected a NEGATIVE case with 'kind' inside an array body. Got bodies: {[c.body for c in cases]}"
    )


def test_items_with_conflicting_object_type_and_example_stays_negative(ctx):
    # An `example` describing the object must not leak through as the array `items` forces generation into.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "items": {"type": "string"},
            "example": {"kind": "removeUserTargets"},
        },
    )
    cases = collect_cases(operation, GenerationMode.NEGATIVE)

    def body_is_negative(case):
        component = case.meta.components.get(ParameterLocation.BODY)
        return component is not None and component.mode == GenerationMode.NEGATIVE

    no_op_mutations = [c for c in cases if body_is_negative(c) and c.body == {"kind": "removeUserTargets"}]
    assert not no_op_mutations, f"Body: {[c.body for c in no_op_mutations]}"


def test_object_example_with_readonly_key_ships_without_it(ctx):
    # A curated body `example` naming a server-set field must still ship once, minus that field.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/File"},
        path="/r",
        components={
            "schemas": {
                "File": {
                    "type": "object",
                    "example": {
                        "content": "Zm9v",
                        "content_path": "/v1/files/abc/content",
                        "id": "abc",
                        "name": "foo.txt",
                        "size": 35,
                    },
                    "properties": {
                        "content": {"type": "string"},
                        "content_path": {"type": "string", "readOnly": True},
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "size": {"type": "integer"},
                    },
                },
            },
        },
    )
    assert {"content": "Zm9v", "id": "abc", "name": "foo.txt", "size": 35} in [
        case.body for case in iter_cases(operation, GenerationMode.POSITIVE)
    ]


def test_example_with_nested_ref_violation_is_not_used(ctx):
    # An `example` whose nested values violate an enum reachable via `$ref` must not
    # be emitted as a positive case. Without bundle-aware validation the ref cannot
    # resolve, the validator silently accepts the example, and an invalid body ships.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Wrapper"},
        path="/r",
        components={
            "schemas": {
                "Wrapper": {
                    "type": "object",
                    "required": ["item"],
                    "properties": {"item": {"$ref": "#/components/schemas/Item"}},
                },
                "Item": {
                    "type": "object",
                    "required": ["choices"],
                    "example": {"choices": ["bad"]},
                    "properties": {
                        "choices": {"type": "array", "items": {"$ref": "#/components/schemas/Choice"}},
                    },
                },
                "Choice": {"type": "string", "enum": ["allowed"]},
            },
        },
    )
    resolved_body = {
        "type": "object",
        "required": ["item"],
        "properties": {
            "item": {
                "type": "object",
                "required": ["choices"],
                "properties": {
                    "choices": {"type": "array", "items": {"type": "string", "enum": ["allowed"]}},
                },
            },
        },
    }
    validator = jsonschema_rs.validator_for(resolved_body)
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    assert cases, "expected at least one positive coverage case"
    for case in cases:
        assert validator.is_valid(case.body), f"Invalid positive body emitted: {case.body!r}"


def test_content_example_invalid_under_draft4_only_schema_is_not_used(ctx):
    # Schemas mixing draft-specific keywords with content-level examples must not ship examples
    # whose values violate item-schemas (e.g. `null` in a `number` array) as positive coverage bodies.
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/json": {
                    "examples": {
                        "bad": {"value": {"w": [0.5, None]}},
                        "good": {"value": {"w": [0.5, 0.5]}},
                    },
                    "schema": {
                        "type": "object",
                        "properties": {
                            "w": {
                                "type": "array",
                                "minItems": 2,
                                "items": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                            "k": {
                                "type": "array",
                                "minItems": 2,
                                "items": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
                            },
                        },
                    },
                }
            },
        },
        path="/r",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    assert cases, "expected at least one positive coverage case"
    for case in cases:
        body = case.body
        if isinstance(body, dict) and isinstance(body.get("w"), list):
            assert None not in body["w"], f"Invalid positive body emitted: {body!r}"


def test_oneof_ref_branches_with_discriminator_each_get_distinct_positive_coverage(ctx):
    # A nested discriminator `oneOf` under an outer `oneOf`-discriminated body must
    # yield at least one value uniquely satisfying each inner branch.
    raw = build_schema(
        ctx,
        body={"$ref": "#/components/schemas/Rule"},
        path="/r",
        components={
            "schemas": {
                "Rule": {
                    "discriminator": {
                        "propertyName": "ruleType",
                        "mapping": {
                            "http": "#/components/schemas/HttpRule",
                            "kinesis": "#/components/schemas/KinesisRule",
                        },
                    },
                    "oneOf": [
                        {"$ref": "#/components/schemas/HttpRule"},
                        {"$ref": "#/components/schemas/KinesisRule"},
                    ],
                },
                "HttpRule": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["ruleType", "url"],
                    "properties": {
                        "ruleType": {"type": "string", "enum": ["http"]},
                        "url": {"type": "string"},
                    },
                },
                "KinesisRule": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["ruleType", "target"],
                    "properties": {
                        "ruleType": {"type": "string", "enum": ["kinesis"]},
                        "target": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["auth"],
                            "properties": {
                                "auth": {
                                    "discriminator": {
                                        "propertyName": "mode",
                                        "mapping": {
                                            "credentials": "#/components/schemas/Credentials",
                                            "assumeRole": "#/components/schemas/AssumeRole",
                                        },
                                    },
                                    "oneOf": [
                                        {"$ref": "#/components/schemas/Credentials"},
                                        {"$ref": "#/components/schemas/AssumeRole"},
                                    ],
                                },
                            },
                        },
                    },
                },
                "Credentials": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["accessKey", "secretKey"],
                    "properties": {
                        "mode": {"type": "string", "enum": ["credentials"]},
                        "accessKey": {"type": "string"},
                        "secretKey": {"type": "string"},
                    },
                },
                "AssumeRole": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["roleArn"],
                    "properties": {
                        "mode": {"type": "string", "enum": ["assumeRole"]},
                        "roleArn": {"type": "string"},
                    },
                },
            },
        },
    )
    loaded = schemathesis.openapi.from_dict(raw)
    operation = loaded["/r"]["POST"]
    creds_validator = jsonschema_rs.validator_for(raw["components"]["schemas"]["Credentials"])
    assume_validator = jsonschema_rs.validator_for(raw["components"]["schemas"]["AssumeRole"])
    creds_only = 0
    assume_only = 0
    for case in iter_cases(operation, GenerationMode.POSITIVE):
        body = case.body
        if not isinstance(body, dict) or not isinstance(body.get("target"), dict):
            continue
        auth = body["target"].get("auth")
        if not isinstance(auth, dict):
            continue
        ok_c = creds_validator.is_valid(auth)
        ok_a = assume_validator.is_valid(auth)
        if ok_c and not ok_a:
            creds_only += 1
        elif ok_a and not ok_c:
            assume_only += 1
    assert creds_only > 0 and assume_only > 0, f"creds_only={creds_only}, assume_only={assume_only}"


def test_negative_enum_emits_entries_with_type_mismatch_for_keyword_coverage(ctx):
    # Positive path skips every entry as `type`-invalid, so only negatives can exercise `enum` here.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "chunk_size": {"enum": [2, 4, 6, 8, 10], "type": "string"},
            },
        },
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    emitted = {
        c.body["chunk_size"]
        for c in cases
        if isinstance(c.body, dict) and "chunk_size" in c.body and isinstance(c.body["chunk_size"], int)
    }
    assert {2, 4, 6, 8, 10}.issubset(emitted), f"Expected each enum entry as a negative; got: {emitted}"


def test_negative_enum_does_not_flag_integer_entries_matching_declared_type(ctx):
    # Integer enum entries are valid under `type: integer` (and `type: number`); the
    # "Enum value with type mismatching" fallback must skip them, not emit them as negatives.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"value": {"type": "integer", "enum": [1, 2]}},
        },
    )
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False)


def test_negative_enum_skips_mismatched_entries_read_as_valid(ctx):
    location = "query"
    # Servers read `1` sent for a boolean parameter as `true`.
    schema = {"type": "boolean", "enum": ["0", "1", True, False]}
    parameters = [ctx.openapi.parameter(location, "p", schema)]
    operation = build_operation(ctx, parameters=parameters, path="/items", method="get")

    assert [
        case.meta.raw_containers[ParameterLocation(location)]["p"]
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.description == "Enum value with type mismatching the declared 'type'"
    ] == []


@pytest.mark.parametrize(
    ("body_schema", "expected"),
    [
        ({"type": "array", "items": {"type": "string", "enum": []}}, [[]]),
        ({"type": "array", "minItems": 1, "items": {"type": "string", "enum": [1, 2]}}, []),
    ],
    ids=["empty-enum", "entries-violating-item-type"],
)
def test_positive_array_items_enum_without_usable_entries(ctx, body_schema, expected):
    # An empty array is the only conforming value when no entry is usable; requiring one item leaves nothing.
    assert [case.body for case in iter_cases(body_operation(ctx, body_schema), GenerationMode.POSITIVE)] == expected


def test_negative_int64_boundary_below_minimum_is_invalid(ctx):
    # Integers just below the implied int64 minimum must be treated as invalid, not rounded onto the bound.
    operation = body_operation(ctx, {"type": "integer", "format": "int64", "maximum": 100})

    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    below_minimum = [case for case in cases if isinstance(case.body, int) and case.body < -(2**63)]
    assert below_minimum, "expected a below-minimum negative case"
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, cases=below_minimum)


DRAFT6_KEYWORD_SCHEMAS = [
    ({"type": "string", "const": "fixed"}, CoverageScenario.INVALID_ENUM_VALUE),
    (
        {"type": "object", "propertyNames": {"pattern": "^[a-z]+$"}, "minProperties": 1},
        CoverageScenario.OBJECT_INVALID_PROPERTY_NAME,
    ),
]


@pytest.mark.parametrize(("body_schema", "scenario"), DRAFT6_KEYWORD_SCHEMAS, ids=["const", "propertyNames"])
def test_negative_draft6_keywords_not_negated_under_draft4(ctx, body_schema, scenario):
    # OAS 3.0 validates with Draft 4, which predates these keywords — their mutations are valid to the reference validator.
    cases = collect_coverage_cases(ctx, body_schema)
    assert scenario not in {c.meta.phase.data.scenario for c in cases}


@pytest.mark.parametrize(("body_schema", "scenario"), DRAFT6_KEYWORD_SCHEMAS, ids=["const", "propertyNames"])
def test_negative_draft6_keywords_negated_under_draft2020(ctx, body_schema, scenario):
    cases = collect_coverage_cases(ctx, body_schema, version="3.1.0")
    assert scenario in {c.meta.phase.data.scenario for c in cases}


def test_coverage_positive_template_with_enum_and_type_mismatch(ctx):
    # YAML parsing artifacts (e.g. bare `true`/`false`) in an enum with type:"string" must not
    # produce a schema-invalid template body.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["mode"],
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": [True, False, "active"],
                }
            },
        },
        parameters=[ctx.openapi.parameter("path", "id", {"type": "integer"})],
        path="/items/{id}",
        method="put",
    )

    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, cases=iter_cases(operation, GenerationMode.NEGATIVE))


def test_coverage_positive_template_required_property_absent_from_properties(ctx):
    # A required property not listed in `properties` must still appear in the template
    # body so the positive template is schema-valid when the negation is elsewhere.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["setting"],
            "properties": {
                "setting": {
                    "required": ["name"],
                    "properties": {
                        "value": {"type": "string"},
                    },
                }
            },
        },
        parameters=[ctx.openapi.parameter("path", "id", {"type": "integer"})],
        path="/items/{id}",
        method="put",
    )

    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, cases=iter_cases(operation, GenerationMode.NEGATIVE))


def test_coverage_positive_template_skips_false_schema_property(ctx):
    # A property with boolean `false` schema means no value is valid — skip it rather than
    # assigning `0`, which would make the POSITIVE body schema-invalid.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "extra": False,
            },
        },
        parameters=[ctx.openapi.parameter("path", "id", {"type": "integer"})],
        path="/items/{id}",
        method="patch",
        version="3.1.0",
    )

    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, cases=iter_cases(operation, GenerationMode.NEGATIVE))


def test_negative_min_length_emitted_when_pattern_requires_more_than_bound(ctx):
    # When `minLength > 1` AND `pattern` requires more chars than `minLength - 1`,
    # the bounded draw is unsatisfiable; fall back to truncation rather than dropping the negative.
    operation = body_operation(
        ctx,
        {
            "minLength": 2,
            "pattern": "^[A-Z][A-Za-z0-9-_+]+(?:/[A-Z][A-Za-z0-9-_+]+)*$",
            "type": "string",
        },
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    short_strings = [
        c.body for c in scenario_cases(cases, CoverageScenario.STRING_BELOW_MIN_LENGTH) if isinstance(c.body, str)
    ]
    assert short_strings, f"Expected a STRING_BELOW_MIN_LENGTH negative; got bodies: {[c.body for c in cases]}"
    for body in short_strings:
        assert len(body) < 2, f"Negative body {body!r} is not shorter than minLength=2"


def _assert_form_negatives_survive_stringification(operation):
    # Form encoding turns every value into a string; negatives must stay invalid in that shape.
    validator = body_validator(operation, "application/x-www-form-urlencoded")
    for case in iter_cases(operation, GenerationMode.NEGATIVE):
        if case.media_type != "application/x-www-form-urlencoded" or not isinstance(case.body, dict):
            continue
        if body_mode(case) != GenerationMode.NEGATIVE:
            continue
        wire = {key: str(value) for key, value in case.body.items()}
        assert not validator.is_valid(wire), f"NEGATIVE body is schema-valid after string coercion: {case.body!r}"


def test_coverage_negative_string_property_xml_not_wire_identical(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"url": {"type": "string", "nullable": True}},
        },
        media_type="application/xml",
        path="/items",
    )

    validator = body_validator(operation, "application/xml")

    for case in iter_cases(operation, GenerationMode.NEGATIVE):
        if case.media_type != "application/xml":
            continue
        if body_mode(case) != GenerationMode.NEGATIVE or not isinstance(case.body, dict):
            continue
        # Simulate XML encoding: primitives → str(v), empty dict/None → "" (empty element text content).
        # Lists and other complex values serialize differently (multiple elements) — skip those.
        for k, v in case.body.items():
            if isinstance(v, (bool, int, float)):
                wire = str(v)
                assert not validator.is_valid({**case.body, k: wire}), (
                    f"Property {k!r}: NEGATIVE body {case.body!r} becomes schema-valid after XML encoding (→ {wire!r})"
                )
            elif v == {} or v is None:
                assert not validator.is_valid({**case.body, k: ""}), (
                    f"Property {k!r}: NEGATIVE body {case.body!r} becomes schema-valid after XML encoding (→ '')"
                )


# Boundary values here match two branches, yet values only one branch accepts exist and must be sent.
@pytest.mark.parametrize(
    ("schema", "components"),
    [
        ({"oneOf": [{"type": "integer"}, {"type": "number"}]}, {}),
        (
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"email": {"type": "string", "example": "a@b.com"}},
                    },
                    {
                        "type": "object",
                        "properties": {
                            "email": {"type": "string"},
                            "code": {"type": "string"},
                        },
                    },
                ]
            },
            {},
        ),
    ],
    ids=["integer-number", "email-code"],
)
def test_coverage_positive_oneof_body_valid_for_whole_schema(ctx, schema, components):
    operation = body_operation(ctx, schema, path="/modify", method="patch", components=components)

    assert_bodies(operation, GenerationMode.POSITIVE, valid=True)


# YAML `!!binary` values load as bytes, and no validator loads a schema holding them, so no value can be confirmed.
def test_coverage_positive_oneof_overlap_without_a_loadable_validator_sends_no_body(ctx):
    operation = body_operation(
        ctx,
        {"oneOf": [{"type": "integer"}, {"type": "number"}], "default": b"\x00"},
        path="/modify",
        method="patch",
    )

    assert [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)] == []


def test_coverage_form_urlencoded_primitive_body_negative_no_crash(ctx):
    operation = body_operation(
        ctx, {"type": "integer", "format": "int32"}, media_type="application/x-www-form-urlencoded", path="/convert"
    )

    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    assert len(cases) > 0
    for case in cases:
        case.as_curl_command()


def test_coverage_negative_string_above_max_length_invalid_when_pattern_quantifier_merged(ctx):
    # An unanchored quantifier like `{1,50}` doesn't prevent a 51-char string from passing
    # JSON Schema validation (partial match). The optimizer must anchor the pattern.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {
                    "type": "string",
                    "pattern": "[^/:|\\x00-\\x1f]+",
                    "minLength": 1,
                    "maxLength": 50,
                }
            },
        },
        path="/items",
    )
    above_max_cases = scenario_cases(
        iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.STRING_ABOVE_MAX_LENGTH
    )
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, cases=above_max_cases, validate_formats=False)


@pytest.mark.parametrize(
    ("annotations", "expected", "scenario"),
    [
        ({}, [{"a": 0}, {"a": 2**63}], CoverageScenario.VALID_OBJECT),
        ({"example": 42, "examples": ["nope"], "default": 42}, [{"a": 0}, {"a": 2**63}], CoverageScenario.VALID_OBJECT),
        ({"examples": ["nope", {"a": 3}, 42]}, [{"a": 3}, {"a": 2**63}], CoverageScenario.EXAMPLE_VALUE),
        ({"example": 42, "default": {"a": 3}}, [{"a": 3}, {"a": 0}, {"a": 2**63}], CoverageScenario.DEFAULT_VALUE),
        ({"example": {"a": 3}, "default": "oops"}, [{"a": 3}, {"a": 2**63}], CoverageScenario.EXAMPLE_VALUE),
    ],
)
def test_positive_object_annotations_fall_back_to_template(ctx, annotations, expected, scenario):
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"], **annotations}
    operation = body_operation(ctx, schema)
    operation.schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    cases = list(iter_cases(operation, GenerationMode.POSITIVE))

    assert [case.body for case in cases] == expected
    assert cases[0].meta.phase.data.scenario == scenario
    validator = jsonschema_rs.Draft4Validator(schema)
    for case in cases:
        validator.validate(case.body)


def test_positive_array_invalid_annotations_keep_baseline(ctx):
    base = {"type": "array"}
    expected = [case.body for case in collect_coverage_cases(ctx, base, positive=True, version="3.1.0")]
    annotated = collect_coverage_cases(ctx, {**base, "example": 5}, positive=True, version="3.1.0")
    assert [case.body for case in annotated] == expected


def test_positive_object_example_with_invalid_format_not_yielded(ctx):
    # Schema-level example with a property value that violates format: date-time (missing timezone).
    # The invalid example must not appear as a POSITIVE coverage case.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "properties": {
                "entryDate": {"type": "string", "format": "date-time"},
            },
            "example": {"entryDate": "2017-01-01T00:00:00"},
        },
        positive=True,
    )


def test_coverage_positive_pattern_with_branch_group_not_corrupted(ctx):
    # A group matching one or two characters has no quantifier range that stops at exactly 100, so
    # the tuned schema settles below it and only the declared one can say whether a value is valid.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter(
                "query",
                "name",
                {
                    "type": "string",
                    "pattern": "^[a-z0-9]([a-z0-9]|-[a-z0-9])*$",
                    "minLength": 1,
                    "maxLength": 100,
                },
            )
        ],
        path="/items",
        method="get",
    )
    query_param = next(p for p in operation.query if p.name == "name")
    validator = jsonschema_rs.validator_for(query_param.unoptimized_schema)

    cases = iter_cases(operation, GenerationMode.POSITIVE)
    positive_cases = [c for c in cases if c.query and "name" in c.query]
    assert len(positive_cases) > 0
    for case in positive_cases:
        assert validator.is_valid(case.query["name"]), f"Rewritten pattern corrupted: {case.query['name']!r}"


def test_coverage_positive_property_names_enum_respected(ctx):
    # propertyNames with an enum must constrain generated keys; x-schemathesis-additional violates it.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "propertyNames": {"enum": ["red", "blue"]},
            "additionalProperties": {
                "type": "object",
                "required": ["value"],
                "properties": {"value": {"type": "integer"}},
            },
        },
        positive=True,
        version="3.1.0",
    )


def test_coverage_positive_pattern_character_classes_stay_ascii(ctx):
    # Validators read `\d` and `\w` as ASCII only, so Unicode digits and letters are rejected.
    collect_coverage_cases(
        ctx,
        {
            "type": "object",
            "required": ["code"],
            "properties": {"code": {"type": "string", "pattern": r"^(a|b)[\w-]+$", "minLength": 20}},
        },
        positive=True,
    )


def test_negative_data_rejection_no_crash_with_large_dfa_pattern(ctx, response_factory):
    # \S{1,8192} exceeds jsonschema_rs's default DFA size limit; FANCY_REGEX_OPTIONS must be
    # passed when building the multi-element-array validator inside the check.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "configuration_token", {"type": "string", "pattern": r"\S{1,8192}"})
        ],
        path="/configuration",
        method="get",
    )

    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    response = response_factory.requests(status_code=200)
    ctx_check = check_context()

    for case in cases:
        try:
            negative_data_rejection(ctx_check, response, case)
        except AcceptedNegativeData:
            pass


NULLABLE_BINARY_MULTIPART_SCHEMA = {
    "type": "object",
    "required": ["data"],
    "properties": {
        "data": {
            "type": "string",
            "format": "binary",
            "nullable": True,
        }
    },
}


def test_negative_data_rejection_no_false_positive_for_nullable_binary_multipart(ctx, response_factory):
    # `nullable: true` on a binary field converts to anyOf[{string/binary}, {null}].
    # Negating the null branch generates type mutations (dict, int, bool, etc.) that get
    # serialized to strings in multipart (str({}) -> "{}"), making them valid for the binary
    # field. is_valid_for_another_branch must account for wire serialization so these aren't yielded.
    operation = body_operation(ctx, NULLABLE_BINARY_MULTIPART_SCHEMA, media_type="multipart/form-data", path="/upload")

    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    response = response_factory.requests(status_code=200)
    ctx_check = check_context()

    for case in cases:
        body = case.body
        if not isinstance(body, dict) or "data" not in body:
            continue
        data_value = body["data"]
        if isinstance(data_value, (str, bytes)):
            continue
        # Non-string value for binary field: str(data_val) is a valid binary string in multipart,
        # so the API will accept it — negative_data_rejection must not fire (false positive).
        assert negative_data_rejection(ctx_check, response, case) is None, (
            f"False positive: body {body!r} with data={data_value!r} ({type(data_value).__name__}) "
            f"becomes a valid binary string after multipart serialization"
        )


@pytest.mark.parametrize(
    ("text_branch", "expected"),
    [
        ({"type": "string", "pattern": "^[0-9]+$"}, [{"f": [""]}]),
        ({"type": "string", "pattern": "^[0-9]+$", "nullable": True}, [{"f": [""]}]),
        ({"allOf": [{"type": "string", "pattern": "^[0-9]+$"}]}, [{"f": [""]}]),
        ({"allOf": [{"$ref": "#/components/schemas/Loop"}]}, [{"f": [""]}]),
        ({"allOf": [{"minimum": 10}, {"maximum": 20}]}, [{"f": [4]}]),
        ({"enum": ["4"]}, []),
    ],
    ids=["string", "nullable-string", "all-of", "all-of-ref-cycle", "untyped-all-of", "untyped-enum"],
)
def test_negative_multipart_array_items_skip_values_another_branch_accepts_as_text(ctx, text_branch, expected):
    # Each array item is sent as its own text part, so `4` arrives as "4" and matches the text branch.
    items = {"anyOf": [{"type": "integer", "minimum": 5}, text_branch]}
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"f": {"type": "array", "items": items}}},
        media_type="multipart/form-data",
        components={
            "schemas": {
                "Text": {"type": "string", "pattern": "^[0-9]+$"},
                "Loop": {"allOf": [{"type": "string", "pattern": "^[0-9]+$"}, {"$ref": "#/components/schemas/Loop"}]},
            }
        },
    )

    assert [
        case.body
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario in (CoverageScenario.VALUE_BELOW_MINIMUM, CoverageScenario.INVALID_PATTERN)
    ] == expected


def test_negative_data_rejection_no_false_positive_for_multipart_body_type_mutations(ctx, response_factory):
    # Non-dict body values render as malformed multipart that lenient servers accept.
    operation = body_operation(ctx, NULLABLE_BINARY_MULTIPART_SCHEMA, media_type="multipart/form-data", path="/upload")

    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    response = response_factory.requests(status_code=200)
    ctx_check = check_context()

    for case in cases:
        if case.body is NOT_SET or isinstance(case.body, dict):
            continue
        assert negative_data_rejection(ctx_check, response, case) is None, (
            f"False positive: body {case.body!r} ({type(case.body).__name__})"
        )


def test_coverage_positive_body_string_type_with_empty_properties(ctx):
    # A property with type:string and properties:{} must generate a string value, not {}.
    # The properties keyword is irrelevant when type is not object.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["content"],
            "properties": {
                "content": {"type": "string", "properties": {}},
            },
        },
        parameters=[ctx.openapi.parameter("path", "id", {"type": "integer"})],
        path="/items/{id}",
        method="put",
    )
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, cases=iter_cases(operation, GenerationMode.NEGATIVE))


def test_coverage_positive_body_required_unsatisfiable_array_enum(ctx):
    # A required property nothing satisfies leaves no valid body; the template must not ship an incomplete one as
    # POSITIVE, even when the query parameter gives the phase something else to negate.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["clientName", "grantTypes"],
            "properties": {
                "clientName": {"type": "string"},
                "grantTypes": {
                    "type": "array",
                    "enum": ["authorization_code", "refresh_token"],
                    "items": {"type": "string"},
                },
            },
        },
        parameters=[ctx.openapi.parameter("query", "version", {"type": "integer"})],
        path="/clients",
    )
    positives = [
        case.body for case in iter_cases(operation, *GenerationMode) if body_mode(case) == GenerationMode.POSITIVE
    ]
    assert positives == [], f"Unsatisfiable body emitted as POSITIVE: {positives!r}"


def test_coverage_no_recursion_for_allof_with_unmergeable_anyof_property(ctx):
    # Coverage must not recurse infinitely when canonicalish cannot merge allOf entries
    # (e.g. two object schemas with overlapping anyOf properties) and returns allOf with no type.
    operation = body_operation(
        ctx,
        {
            "allOf": [
                {
                    "type": "object",
                    "required": ["count"],
                    "properties": {
                        "count": {"anyOf": [{"const": None}, {"type": "integer", "minimum": 0}]},
                        "name": {"type": "string"},
                    },
                },
                {
                    "type": "object",
                    "properties": {
                        "count": {
                            "anyOf": [
                                {"const": None},
                                {"type": "integer", "minimum": 0, "maximum": 100},
                            ]
                        },
                        "value": {"type": "number"},
                    },
                },
            ]
        },
        path="/items",
        version="3.1.0",
    )
    # Must complete without RecursionError
    iter_cases(operation, GenerationMode.POSITIVE)


def test_coverage_positive_object_with_min_properties_no_required(ctx):
    # Object with minProperties:1 but no required fields must never yield {} as a positive body.
    body_schema = {
        "type": "object",
        "minProperties": 1,
        "properties": {
            "accountId": {"type": "string"},
            "domain": {"type": "string"},
        },
    }
    collect_coverage_cases(ctx, body_schema, positive=True)


def test_coverage_positive_object_no_required_collapsed_template_emits_empty_once(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "xml": {"name": "User"},
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "string"},
                "c": {"type": "string"},
                "d": {"type": "string"},
            },
        },
        path="/x",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE)
    empty_bodies = [c.body for c in cases if c.body == {}]
    assert len(empty_bodies) == 1, f"Expected one empty-body case, got {len(empty_bodies)}: {[c.body for c in cases]}"


def test_coverage_positive_oneof_branch_with_conflicting_root_type(ctx):
    # The root schema declares type:array but oneOf[0] declares type:object.
    # Positive coverage must never yield an object body — it can't satisfy both constraints.
    body_schema = {
        "type": "array",
        "items": {"type": "string"},
        "oneOf": [
            {
                "type": "object",
                "properties": {"items": {"type": "array", "items": {"type": "string"}}},
                "required": ["items"],
            },
            {
                "type": "array",
                "items": {"type": "string"},
            },
        ],
    }
    collect_coverage_cases(ctx, body_schema, positive=True)


def test_coverage_positive_body_nested_required_unsatisfiable_field(ctx):
    # A nested required field nothing satisfies (pattern contradicts format) leaves no valid body at all.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["card"],
            "properties": {
                "card": {
                    "type": "object",
                    "required": ["name", "expiry"],
                    "properties": {
                        "name": {"type": "string"},
                        "expiry": {
                            "type": "string",
                            "format": "date",
                            "pattern": "YYYY-MM",
                        },
                    },
                }
            },
        },
        path="/items",
    )
    positives = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)]
    assert positives == [], f"Unsatisfiable body emitted as POSITIVE: {positives!r}"


def test_revalidation_preserves_negative_mode_for_format_violating_body(ctx):
    # A NEGATIVE body with a format-violating value ('' for a uuid field) must stay
    # NEGATIVE after body reassignment triggers _revalidate_metadata.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "iterationId": {
                    "type": "string",
                    "format": "uuid",
                    "nullable": True,
                }
            },
        },
        path="/items",
    )

    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    target = next(
        (
            case
            for case in cases
            if isinstance(case.body, dict)
            and case.body.get("iterationId") == ""
            and body_mode(case) == GenerationMode.NEGATIVE
        ),
        None,
    )
    assert target is not None, "No NEGATIVE case with iterationId='' found"

    # Simulates what the engine does when auth or overrides reassign the body.
    target.body = target.body

    assert target.meta is not None
    assert target.meta.components[ParameterLocation.BODY].mode == GenerationMode.NEGATIVE


def test_negative_coverage_emits_invalid_format_for_uuid_body_property(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["orderId"],
            "properties": {"orderId": {"type": "string", "format": "uuid"}},
        },
        path="/items",
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)
    format_violators = [
        case
        for case in scenario_cases(cases, CoverageScenario.INVALID_FORMAT)
        if isinstance(case.body, dict) and "orderId" in case.body
    ]
    assert format_violators, "no INVALID_FORMAT case emitted for body property with format: uuid"
    value = format_violators[0].body["orderId"]
    with pytest.raises(ValueError):
        uuid.UUID(value)


@pytest.mark.parametrize(
    "property_schema",
    [
        {"$ref": "#/components/schemas/Item"},
        {"type": "object", "$ref": "#/components/schemas/Item"},
    ],
    ids=["plain-ref", "ref-with-sibling"],
)
def test_negative_coverage_emits_invalid_format_for_referenced_body_property(ctx, property_schema):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"a": property_schema},
                }
            ),
            "responses": DEFAULT_RESPONSES,
        },
        version="3.1.0",
        components={"schemas": {"Item": {"properties": {"url": {"format": "uri"}}}}},
    )

    assert [
        (case.body, case.meta.phase.data.description)
        for case in scenario_cases(iter_cases(operation, GenerationMode.NEGATIVE), CoverageScenario.INVALID_FORMAT)
    ] == [
        ({"a": {"url": ""}}, "a -> url: Value not matching the 'uri' format"),
    ]


def test_negative_coverage_emits_invalid_format_for_duration_body_property(ctx):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["retentionTime"],
            "properties": {"retentionTime": {"type": "string", "format": "duration"}},
        },
        path="/tasks",
        version="2.0",
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    assert [
        case.body["retentionTime"]
        for case in scenario_cases(cases, CoverageScenario.INVALID_FORMAT)
        if isinstance(case.body, dict) and "retentionTime" in case.body
    ], "no INVALID_FORMAT case emitted for body property with format: duration"


def test_coverage_form_urlencoded_filters_primitives_with_bundled_ref(ctx):
    # Every NEGATIVE form-urlencoded body must remain schema-invalid after string coercion.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "input": {
                    "anyOf": [
                        {
                            "oneOf": [
                                {"type": "string", "maxLength": 1000},
                                {
                                    "type": "array",
                                    "items": {"$ref": "#/components/schemas/Nested"},
                                },
                            ]
                        },
                        {"type": "null"},
                    ]
                }
            },
        },
        media_type="application/x-www-form-urlencoded",
        path="/t",
        components={
            "schemas": {
                "Nested": {
                    "type": "object",
                    "properties": {"child": {"$ref": "#/components/schemas/Nested"}},
                }
            }
        },
    )
    _assert_form_negatives_survive_stringification(operation)


def test_coverage_form_urlencoded_filters_nested_wire_identical_mutations(ctx):
    # Every NEGATIVE form-urlencoded body must remain schema-invalid after string coercion.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "input": {
                    "anyOf": [
                        {
                            "oneOf": [
                                {"type": "string", "maxLength": 10000},
                                {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["role"],
                                        "properties": {
                                            "role": {
                                                "type": "string",
                                                "enum": ["user", "assistant"],
                                            }
                                        },
                                    },
                                },
                            ]
                        },
                        {"type": "null"},
                    ]
                }
            },
        },
        media_type="application/x-www-form-urlencoded",
        path="/t",
    )
    _assert_form_negatives_survive_stringification(operation)


def _negative_scalar_values(operation, name):
    return [
        case.body[name]
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if isinstance(case.body, dict) and not isinstance(case.body.get(name, []), (list, dict))
    ]


def test_coverage_form_array_property_skips_scalars_sent_like_a_valid_one_item_array(ctx):
    # A form field sends `0` exactly as it sends `[0]`, so the server cannot tell them apart.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"f": {"type": "array", "items": {"type": "integer"}}}, "required": ["f"]},
        media_type="application/x-www-form-urlencoded",
        components={"schemas": {"Integers": {"allOf": [{"type": "array", "items": {"type": "integer"}}]}}},
    )

    assert _negative_scalar_values(operation, "f") == [0.5, True, "AAA"]


def test_coverage_form_string_array_property_skips_scalars_sent_like_a_valid_one_item_array(ctx):
    # Every scalar reaches the server as a string, which is a valid one-item array of strings.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"f": {"type": "array", "items": {"type": "string"}}}, "required": ["f"]},
        media_type="application/x-www-form-urlencoded",
    )

    assert _negative_scalar_values(operation, "f") == []


def test_undeclared_method_probes_dedup_across_operations(ctx):
    # Each (path, unexpected_method) pair is emitted once across all declared operations on the path.
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                method: {"responses": {"200": {"description": "OK"}}} for method in ("get", "post", "put", "delete")
            },
        },
    )
    unexpected_methods = {"options", "patch", "trace", "query"}
    schema.config.phases.coverage.unexpected_methods = unexpected_methods

    seen: list[tuple[str, str]] = []
    session = GenerationSession()
    for declared in ("GET", "POST", "PUT", "DELETE"):
        for case in schema.iter_coverage_cases(
            schema["/items"][declared],
            generation_modes=[GenerationMode.NEGATIVE],
            generation_config=schema.config.generation,
            session=session,
        ):
            if case.meta.phase.data.scenario == CoverageScenario.UNSPECIFIED_HTTP_METHOD:
                seen.append((case.operation.path, case.method))

    assert sorted(seen) == sorted([("/items", method.upper()) for method in unexpected_methods])


def test_wildcard_consumes_picks_concrete_media_type(ctx):
    # Real clients never send Content-Type: */*; coverage must pick a concrete media type.
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "consumes": ["*/*"],
            "parameters": [
                ctx.openapi.parameter("body", "body", {"type": "object", "properties": {"x": {"type": "string"}}})
            ],
            "responses": {"default": {"description": "OK"}},
        },
        version="2.0",
    )
    media_types = {
        case.media_type for case in iter_cases(operation, GenerationMode.POSITIVE) if case.body is not NOT_SET
    }
    assert media_types == {"application/json"}


def test_multipart_body_with_binary_ref_completes_coverage(ctx):
    # Multipart bodies whose schema referenced a nested $ref aborted with a validator error mid-iteration.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Upload"},
        media_type="multipart/form-data",
        path="/upload",
        version="3.0.0",
        components={
            "schemas": {
                "Upload": {
                    "nullable": True,
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "owner": {"$ref": "#/components/schemas/Owner"},
                    },
                },
                "Owner": {"type": "object", "properties": {"id": {"type": "string"}}},
            }
        },
    )
    config = SanitizationConfig(enabled=False)
    count = 0
    for case in iter_cases(operation, *GenerationMode):
        prepare_request(case, headers=None, config=config)
        count += 1
    assert count > 0


def test_explicit_content_type_header_does_not_collide_with_body_coverage(ctx):
    # When CT is declared as an explicit header parameter, body cases must keep CT pinned to the
    # body's media type, and CT-mutation cases must not also have a body (the two kinds of cases are independent).
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"email": {"type": "string"}}},
        parameters=[
            {
                "name": "Content-Type",
                "in": "header",
                "type": "string",
                "enum": ["application/json", "application/xml"],
                "default": "application/json",
            }
        ],
        path="/forgot",
        version="2.0",
    )
    body_cases_cts = set()
    ct_mutation_bodies = []
    for case in iter_cases(operation, GenerationMode.POSITIVE) + iter_cases(operation, GenerationMode.NEGATIVE):
        headers = case.headers or {}
        ct = headers.get("Content-Type")
        parameter_location = case.meta.phase.data.parameter_location
        param_name = case.meta.phase.data.parameter
        is_content_type_mutation = (
            parameter_location == ParameterLocation.HEADER and (param_name or "").lower() == "content-type"
        )
        if is_content_type_mutation:
            ct_mutation_bodies.append(case.body)
        elif case.body is not NOT_SET:
            assert ct == "application/json", f"body case got Content-Type={ct!r}, expected 'application/json'"
            body_cases_cts.add(ct)
    assert body_cases_cts == {"application/json"}, f"expected body cases pinned to JSON, got {body_cases_cts}"
    assert ct_mutation_bodies, "expected Content-Type mutation cases to be generated"
    assert all(b is NOT_SET for b in ct_mutation_bodies), (
        f"CT-mutation cases should not have a body, got: {ct_mutation_bodies}"
    )


def test_content_type_header_keeps_declared_value_when_body_media_type_conflicts(ctx):
    # A declared Content-Type header must keep a value its own schema accepts, even when the body media type differs.
    operation = body_operation(
        ctx,
        {"type": "string", "format": "binary"},
        media_type="application/octet-stream",
        parameters=[
            ctx.openapi.parameter(
                "header",
                "Content-type",
                {"type": "string", "default": "application/x-tar", "enum": ["application/x-tar"]},
                required=None,
            )
        ],
    )
    values = set()
    for case in collect_cases(operation, GenerationMode.POSITIVE):
        headers = case.meta.raw_containers.get(ParameterLocation.HEADER) or {}
        if "Content-type" in headers:
            values.add(headers["Content-type"])
    assert values == {"application/x-tar"}


def test_content_type_header_pins_to_a_declared_body_media_type_it_accepts(ctx):
    # With several bodies declared, the pinned value is one of them rather than any string the header allows.
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter(
                "header", "Content-Type", {"type": "string", "enum": ["text/plain", "application/xml"]}, required=None
            )
        ],
        request_body={
            "required": True,
            "content": {
                "application/json": {"schema": {"type": "object"}},
                "application/xml": {"schema": {"type": "object"}},
            },
        },
    )
    values = set()
    for case in collect_cases(operation, GenerationMode.POSITIVE):
        if case.body is NOT_SET:
            continue
        headers = case.meta.raw_containers.get(ParameterLocation.HEADER) or {}
        values.add(headers.get("Content-Type"))
    assert values == {"application/xml"}


def test_content_type_header_matches_each_body_media_type(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("header", "Content-Type", {"type": "string"}, required=None)],
        request_body={
            "required": True,
            "content": {
                "application/json": {"schema": {"type": "object"}},
                "text/plain": {"schema": {"type": "string"}},
            },
        },
    )
    pairs = {
        (case.media_type, (case.headers or {}).get("Content-Type"))
        for case in collect_cases(operation, GenerationMode.POSITIVE)
        if case.body is not NOT_SET
    }
    assert pairs == {("application/json", "application/json"), ("text/plain", "text/plain")}


def test_recursive_ref_negative_descends_past_self_reference(ctx):
    # Self-referential arms must receive a type-violating element at the inner-`$ref` position,
    # not just be skipped when the negative generator hits the recursion boundary.
    operation = body_operation(
        ctx,
        {"$ref": "#/definitions/Filter"},
        path="/filter",
        version="2.0",
        definitions={
            "Filter": {
                "type": "object",
                "properties": {
                    "and": {
                        "type": "array",
                        "minItems": 2,
                        "items": {"$ref": "#/definitions/Filter"},
                    },
                    "or": {
                        "type": "array",
                        "minItems": 2,
                        "items": {"$ref": "#/definitions/Filter"},
                    },
                    "not": {"$ref": "#/definitions/Filter"},
                    "leaf": {"type": "string"},
                },
            },
        },
    )
    validator = body_validator(operation)

    negatives = [case for case in iter_cases(operation, GenerationMode.NEGATIVE) if case.body is not NOT_SET]
    invalid_items_for: set[str] = set()
    invalid_not = False
    for case in negatives:
        body = case.body
        if not isinstance(body, dict) or validator.is_valid(body):
            continue
        for arm in ("and", "or"):
            arm_value = body.get(arm)
            if not isinstance(arm_value, list) or len(arm_value) < 2:
                continue
            if any(not isinstance(item, dict) for item in arm_value):
                invalid_items_for.add(arm)
        not_value = body.get("not")
        if not_value is not None and not isinstance(not_value, dict):
            invalid_not = True
    assert invalid_items_for == {"and", "or"}, f"missing arm items violations: {invalid_items_for}"
    assert invalid_not, "missing 'not' arm type violation"


def test_unsatisfiable_items_schema_falls_back_to_single_item_negative(ctx):
    # When the items schema can't produce a valid filler (here `{"not": {}}` matches nothing),
    # the negative-items branch falls back to a single-item array rather than emitting nothing.
    operation = body_operation(ctx, {"type": "array", "minItems": 2, "items": {"not": {}}}, path="/items")
    bodies = [case.body for case in iter_cases(operation, GenerationMode.NEGATIVE) if case.body is not NOT_SET]
    single_item_arrays = [b for b in bodies if isinstance(b, list) and len(b) == 1]
    assert single_item_arrays, f"fallback should emit single-item arrays, got bodies: {bodies}"


def _tool_branch_property(tag_keyword, value):
    # `None` produces a bare string property so the pin falls back to the schema name.
    if tag_keyword is None:
        return {"type": "string"}
    if tag_keyword == "enum":
        return {"type": "string", "enum": [value]}
    return {"type": "string", "const": value}


def _tool_components(tag_keyword, *, mapping=None):
    discriminator: dict = {"propertyName": "type"}
    if mapping is not None:
        discriminator["mapping"] = mapping
    return {
        "schemas": {
            "Tool": {
                "discriminator": discriminator,
                "oneOf": [
                    {"$ref": "#/components/schemas/FunctionTool"},
                    {"$ref": "#/components/schemas/WebSearchTool"},
                ],
            },
            "FunctionTool": {
                "type": "object",
                "required": ["type", "name"],
                "properties": {
                    "type": _tool_branch_property(tag_keyword, "function"),
                    "name": {"type": "string"},
                },
            },
            "WebSearchTool": {
                "type": "object",
                "required": ["type", "query"],
                "properties": {
                    "type": _tool_branch_property(tag_keyword, "web_search"),
                    "query": {"type": "string"},
                },
            },
        },
    }


def _discriminator_positive_bodies(operation):
    return [case.body for case in iter_cases(operation, GenerationMode.POSITIVE) if isinstance(case.body, dict)]


def test_discriminator_pin_uses_branch_value_when_available(ctx):
    # const/enum on the branch provides the literal tag; absence falls back to the schema name.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["tools"],
            "properties": {"tools": {"$ref": "#/components/schemas/Tool"}},
        },
        path="/r",
        components=_tool_components("enum"),
    )
    bodies = _discriminator_positive_bodies(operation)
    tags = {body["tools"]["type"] for body in bodies if isinstance(body.get("tools"), dict) and "type" in body["tools"]}
    assert tags == {"function", "web_search"}, bodies


def test_discriminator_explicit_mapping_overrides_branch_const(ctx):
    # The mapping pins FunctionTool to "f-tag" (conflicts with its const "function" -> unsatisfiable),
    # and WebSearchTool to "web_search" (matches its const). If the mapping correctly wins over the
    # branch const, only the WebSearchTool branch is generatable.
    components = _tool_components(
        "const",
        mapping={
            "f-tag": "#/components/schemas/FunctionTool",
            "web_search": "#/components/schemas/WebSearchTool",
        },
    )
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["tools"],
            "properties": {"tools": {"$ref": "#/components/schemas/Tool"}},
        },
        path="/r",
        components=components,
    )
    bodies = _discriminator_positive_bodies(operation)
    tags = {body["tools"]["type"] for body in bodies if isinstance(body.get("tools"), dict) and "type" in body["tools"]}
    assert tags == {"web_search"}, f"mapping must override branch const; got tags={tags}, bodies={bodies}"


def _pets_with_default_mapping(ctx):
    return body_operation(
        ctx,
        {"$ref": "#/components/schemas/Pet"},
        path="/pets",
        version="3.2.0",
        components={
            "schemas": {
                "Pet": {
                    "oneOf": [{"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/OtherPet"}],
                    "discriminator": {
                        "propertyName": "petType",
                        "mapping": {"cat": "#/components/schemas/Cat"},
                        "defaultMapping": "OtherPet",
                    },
                },
                "Cat": {
                    "type": "object",
                    "properties": {"petType": {"type": "string"}, "meows": {"type": "boolean"}},
                    "required": ["petType", "meows"],
                    "additionalProperties": False,
                },
                "OtherPet": {"type": "object", "properties": {"petType": {"type": "string"}}, "required": ["petType"]},
            }
        },
    )


def test_discriminator_default_mapping_positive_covers_unmapped_tag(ctx):
    bodies = _discriminator_positive_bodies(_pets_with_default_mapping(ctx))
    assert bodies == [
        {"meows": False, "petType": "cat"},
        {"meows": True, "petType": "cat"},
        {"petType": ""},
        {"petType": OVERSIZED},
        {"petType": "AAA"},
    ]


def test_discriminator_default_mapping_negative_skips_unmapped_tags(ctx):
    operation = _pets_with_default_mapping(ctx)
    # Any string tag that does not name Cat routes to OtherPet, which accepts it.
    accepted = [
        case.body
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if isinstance(case.body, dict)
        and isinstance(case.body.get("petType"), str)
        and case.body["petType"] not in ("cat", "Cat")
    ]
    assert accepted == []


def test_negative_coverage_violates_int64_format_bounds(ctx):
    # The range implied by `format: int64` must reach negative generation as real bounds,
    # so out-of-range integers stay covered as boundary violations instead of positive data.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"value": {"type": "integer", "format": "int64"}},
            "required": ["value"],
        },
        path="/x",
        version="3.1.0",
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    violations = {
        case.meta.phase.data.scenario: case.body["value"]
        for case in cases
        if isinstance(case.body, dict) and isinstance(case.body.get("value"), int)
    }
    assert violations[CoverageScenario.VALUE_ABOVE_MAXIMUM] == 2**63
    assert violations[CoverageScenario.VALUE_BELOW_MINIMUM] == -(2**63) - 2048
    assert all(case.meta.generation.mode == GenerationMode.NEGATIVE for case in cases)


def test_coverage_parameter_negatives_survive_unserializable_body_media_type(ctx):
    # The declared media type has no serializer, but path-parameter negatives do not depend on the body.
    operation = build_operation(
        ctx,
        parameters=[
            {"name": "name", "in": "path", "required": True, "type": "string", "maxLength": 3},
            ctx.openapi.parameter("body", "content", {"type": "string"}),
        ],
        path="/items/{name}",
        method="put",
        version="2.0",
        consumes=["text/powershell"],
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    assert [
        case.path_parameters["name"] for case in scenario_cases(cases, CoverageScenario.STRING_ABOVE_MAX_LENGTH)
    ] == ["0000"]


def test_negative_coverage_violates_maximum_wider_than_int64_range(ctx):
    # `maximum` above the `format: int64` maximum still has to be exceeded, or the bound is never tested.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {
                "value": {"type": "integer", "format": "int64", "maximum": 9223372036854776000, "minimum": 0}
            },
            "required": ["value"],
        },
        path="/x",
        version="2.0",
    )
    cases = iter_cases(operation, GenerationMode.NEGATIVE)

    assert [case.body["value"] for case in scenario_cases(cases, CoverageScenario.VALUE_ABOVE_MAXIMUM)] == [
        9223372036854777856
    ]


def test_ref_parameter_schema_keeps_combination_coverage(ctx):
    # Parameter combinations are generated from a synthesized schema, where a `$ref` still has to resolve.
    enum = {"type": "string", "enum": ["a", "b"]}

    def descriptions(first, second):
        operation = build_operation(
            ctx,
            parameters=[
                ctx.openapi.parameter("query", "q", first),
                ctx.openapi.parameter("query", "r", second, required=False),
            ],
            path="/r",
            method="get",
            components={"schemas": {"E": enum}},
        )
        return sorted(case.meta.phase.data.description for case in iter_cases(operation, *GenerationMode))

    reference = {"$ref": "#/components/schemas/E"}
    assert descriptions(
        {"type": "object", "properties": {"t": reference}, "required": ["t"], "additionalProperties": False},
        reference,
    ) == descriptions(
        {"type": "object", "properties": {"t": enum}, "required": ["t"], "additionalProperties": False},
        enum,
    )


def test_allow_header_conformance(ctx, cli, snapshot_cli):
    # The server leaves the documented POST out of `Allow`; a fixed value keeps the reported header stable.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {},
                "post": {"responses": {"201": {"description": "Created"}}},
            }
        }
    )

    @app.route("/items", methods=["GET", "OPTIONS"], provide_automatic_options=False)
    def items():
        if request.method == "OPTIONS":
            return Response(headers={"Allow": "GET, HEAD, OPTIONS"})
        return jsonify([])

    assert (
        cli.run_openapi_app(
            app,
            "--checks=allow_header_conformance",
            "--phases=coverage",
            "--mode=negative",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    "item_schema",
    [
        {"type": "array", "items": {"type": "string"}},
        {"type": "array", "items": {"type": "string"}, "minItems": 2},
        {"type": "array", "items": {"type": "string"}, "maxItems": 0},
    ],
    ids=["unbounded", "min-items", "max-items-zero"],
)
def test_container_path_parameter_never_blanks_the_path_segment(ctx, item_schema):
    # A blank segment collapses the URL onto another operation, so the case tests something else.
    operation = build_operation(ctx, parameters=[ctx.openapi.parameter("path", "v", item_schema)], path="/p/{v}")
    for case in iter_cases(operation, *GenerationMode):
        assert case.formatted_path != "/p/", f"blank path segment from {case.path_parameters!r}"


def test_path_parameter_enum_never_blanks_the_path_segment(ctx):
    # A blank segment collapses the URL onto another operation, so the case tests something else.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("path", "v", {"type": "string", "enum": ["", "active"]})],
        path="/p/{v}",
    )
    assert {case.path_parameters["v"] for case in collect_cases(operation, GenerationMode.POSITIVE)} == {"active"}


def test_spec_hint_with_non_alphanumeric_characters(ctx):
    location = "header"
    value = "application/json"
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter(location, "X-Sample", {"type": "string", "example": value})],
    )
    assert value in {
        getattr(case, LOCATION_TO_CONTAINER[location]).get("X-Sample")
        for case in iter_cases(operation, GenerationMode.POSITIVE)
    }


def test_required_string_with_max_length_beyond_generation_buffer(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "key", {"type": "string", "maxLength": 65535})],
    )
    assert any("key" in case.query for case in iter_cases(operation, GenerationMode.POSITIVE))


def test_two_object_query_parameters_yield_no_duplicate_requests(ctx):
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "filter", {"type": "object"}, required=False),
            ctx.openapi.parameter("query", "sort_by", {"type": "object"}, required=False),
        ],
        method="get",
    )
    assert [case.query for case in iter_cases(operation, *GenerationMode)] == [
        {},
        {"filter": ""},
        {"sort_by": ""},
        {"x-schemathesis-unknown-property": "42"},
    ]


def test_array_query_parameter_yields_no_duplicate_requests(ctx):
    # A one-item list and the bare value put the same `ids=` on the wire.
    operation = build_operation(
        ctx,
        parameters=[
            {
                "name": "ids",
                "in": "query",
                "required": False,
                "style": "form",
                "explode": True,
                "schema": {"type": "array", "items": {"type": "integer"}},
            }
        ],
        method="get",
    )
    assert [case.query for case in iter_cases(operation, *GenerationMode)] == [
        {"ids": ["0"]},
        {"ids": []},
        {"ids": ["9223372036854775808"]},
        {"ids": "0.5"},
        {"ids": "true"},
        {"ids": "null"},
        {"ids": "AAA"},
        {"ids": [["null", "null"]]},
    ]


def test_body_and_parameter_cases_yield_no_duplicate_requests(ctx):
    # The body case already contains the template's empty header, so the header's own positive repeats it.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string", "example": "app"}},
        },
        parameters=[ctx.openapi.parameter("header", "X-Key", {"type": "string", "nullable": True}, required=False)],
    )
    assert [(dict(case.headers), case.body) for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        ({"X-Key": ""}, {"name": "app"}),
        ({"X-Key": ""}, {"name": OVERSIZED}),
        ({"X-Key": "null"}, {"name": "app"}),
    ]


def test_unbuildable_optional_property_does_not_erase_positive_cases(ctx):
    # One property nothing can satisfy must not wipe out every positive case for the whole body.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "token": {"type": "string", "pattern": "\\p{Tibetan}+"},
            },
        },
    )
    assert [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        {"name": ""},
        {"name": OVERSIZED},
    ]


def test_annotation_keyword_does_not_erase_positive_cases(ctx):
    # Keywords that describe an object rather than constrain it must not change what it generates.
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "xml": {"name": "payload"},
            "required": ["token"],
            "properties": {
                "token": {
                    "type": "string",
                    "pattern": ".*",
                    "minLength": 0,
                    "maxLength": 2147483647,
                },
            },
        },
    )
    assert [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)] == [{"token": ""}]


def test_querystring_parameter_is_not_duplicated(ctx):
    # A `querystring` parameter serializes its whole content as the raw query, so repeating it means nothing.
    operation = build_operation(
        ctx,
        [
            {
                "name": "raw",
                "in": "querystring",
                "required": True,
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {"type": "object", "properties": {"a": {"type": "string"}}}
                    }
                },
            },
        ],
        version="3.2.0",
    )
    assert [
        case.meta.phase.data.parameter
        for case in collect_cases(operation, GenerationMode.NEGATIVE, generate_duplicate_query_parameters=True)
        if case.meta.phase.data.scenario == CoverageScenario.DUPLICATE_PARAMETER
    ] == []


def test_no_duplicate_case_for_array_or_unsatisfiable_query_parameters(ctx):
    # A repeated key is how an exploded array travels, so repeating it sends a valid array.
    operation = build_operation(
        ctx,
        [
            ctx.openapi.parameter("query", "ids", {"type": "array", "items": {"pattern": "^[0-9]{3,5}$"}}),
            ctx.openapi.parameter("query", "limit", {"type": "integer", "minimum": 5, "maximum": 1}, required=False),
            ctx.openapi.parameter("query", "name", {"type": "string"}),
        ],
    )
    duplicated = []

    def test(case):
        if case.meta.phase.data.scenario == CoverageScenario.DUPLICATE_PARAMETER:
            duplicated.append(case.meta.phase.data.parameter)

    run_test(operation, test, generate_duplicate_query_parameters=True)
    assert duplicated == ["name"]


@pytest.mark.parametrize(
    ("minimum", "keeps_example"),
    [(5, False), (1, True)],
    ids=["contradicted", "compatible"],
)
def test_parameter_example_is_dropped_when_an_inferred_bound_contradicts_it(ctx, minimum, keeps_example):
    operation = build_operation(
        ctx,
        [{"name": "q", "in": "query", "required": True, "schema": {"type": "string"}, "example": "ab"}],
    )
    store = ErrorFeedbackStore()
    store.record(
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.QUERY,
            parameter_path=("q",),
            kind=ObservationKind.SIZE_BOUND,
            raw_message=f"size must be at least {minimum}",
            payload=SizeBoundPayload(min=minimum, max=None),
        )
    )
    values = [case.query["q"] for case in iter_cases(operation, GenerationMode.POSITIVE, error_feedback=store)]
    assert values and all(len(value) >= minimum for value in values), values
    assert ("ab" in values) is keeps_example


@pytest.mark.parametrize(
    ("minimum", "keeps_example"),
    [(5, False), (1, True)],
    ids=["contradicted", "compatible"],
)
def test_body_example_is_dropped_when_an_inferred_bound_contradicts_it(ctx, minimum, keeps_example):
    operation = body_operation(
        ctx,
        {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "example": {"name": "ab"},
        },
    )
    store = ErrorFeedbackStore()
    store.record(
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.BODY,
            parameter_path=("name",),
            kind=ObservationKind.SIZE_BOUND,
            raw_message=f"size must be at least {minimum}",
            payload=SizeBoundPayload(min=minimum, max=None),
        )
    )
    bodies = [
        case.body
        for case in iter_cases(operation, GenerationMode.POSITIVE, error_feedback=store)
        if case.body is not NOT_SET
    ]
    assert bodies and all(len(body["name"]) >= minimum for body in bodies), bodies
    assert ({"name": "ab"} in bodies) is keeps_example


@pytest.mark.parametrize("declared", ["inline", "all-of", "next-to-ref"])
def test_multipart_template_body_built_from_custom_property_encodings(ctx, declared):
    # A property with a registered `encoding.contentType` draws from that strategy; other required
    # properties get values valid against their own schemas.
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    upload = {
        "type": "object",
        "properties": {
            "file": {"type": "string", "format": "binary"},
            # Keeps a referenced body bundled with a `$ref` at its root
            "note": {"$ref": "#/components/schemas/Note"},
            "name": {"type": "string"},
            "avatar": {"$ref": "#/components/schemas/Bin"},
            "count": {"type": "integer", "minimum": 3},
            "kind": {"enum": ["x"]},
            "attachments": {"type": "array", "items": {"$ref": "#/components/schemas/Bin"}, "minItems": 1},
        },
        "required": ["file", "name", "avatar", "count", "kind", "attachments"],
    }
    details = {
        "type": "object",
        "properties": {name: upload["properties"][name] for name in ("name", "avatar", "count", "kind", "attachments")},
        "required": ["name", "avatar", "count", "kind", "attachments"],
    }
    attached = {
        "type": "object",
        "properties": {"file": upload["properties"]["file"], "note": upload["properties"]["note"]},
        "required": ["file"],
    }
    schema = {
        "inline": upload,
        "ref": {"$ref": "#/components/schemas/Upload"},
        "all-of": {"allOf": [attached, {"$ref": "#/components/schemas/Details"}]},
        "next-to-ref": {"$ref": "#/components/schemas/Details", **attached},
    }[declared]
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "q", {"type": "string", "enum": ["a", "b"]}, required=None)],
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": schema,
                    "encoding": {"file": {"contentType": "image/png"}},
                }
            },
        },
        version="3.1.0" if declared == "next-to-ref" else "3.0.2",
        components={
            "schemas": {
                "Upload": upload,
                "Details": details,
                "Note": {"type": "string"},
                "Bin": {"type": "string", "format": "binary"},
            }
        },
    )
    bodies = [_binary_as_bytes(case.body) for case in iter_cases(operation, GenerationMode.POSITIVE)]
    sample = FILE_SAMPLES["png"]
    expected = {"file": b"\x89PNG", "name": "", "avatar": sample, "count": 3, "kind": "x", "attachments": [sample]}
    assert expected in bodies, bodies[:5]


def _binary_as_bytes(value):
    # Every `Binary` compares equal as a `str`, so only its bytes tell two payloads apart.
    if isinstance(value, Binary):
        return value.data
    if isinstance(value, dict):
        return {key: _binary_as_bytes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_binary_as_bytes(item) for item in value]
    return value


def test_multipart_unique_binary_items_differ_by_bytes(ctx):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "files": {
                            "type": "array",
                            "items": {"type": "string", "format": "binary"},
                            "minItems": 2,
                            "uniqueItems": True,
                        }
                    },
                    "required": ["files"],
                },
                media_type="multipart/form-data",
            ),
        },
    )
    files = [
        case.body["files"]
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if isinstance(case.body, dict) and "files" in case.body
    ]
    assert files
    for items in files:
        assert len(items) >= 2, items
        assert len({item.data for item in items}) == len(items), items


def test_body_examples_mismatching_schema_do_not_suppress_positive_generation(ctx):
    # A spec's `examples` can describe a shape unrelated to the body schema (real-world specs
    # often disagree); they shouldn't poison generation into never producing a valid body.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "feedType", {"type": "string", "enum": ["a", "b"]})],
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string", "format": "binary"}},
                        "required": ["file"],
                    },
                    "examples": {
                        "json1": {"value": {"Price": [{"foo": "bar"}], "PriceHeader": {"a": 1}}},
                        "xml1": {"value": {"Price": [{"baz": "qux"}], "PriceHeader": {"b": 2}}},
                    },
                }
            },
        },
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
    scenarios = {c.meta.phase.data.scenario for c in cases}
    assert CoverageScenario.VALID_OBJECT in scenarios, scenarios
    assert CoverageScenario.INVALID_ENUM_VALUE in scenarios, scenarios


def test_body_list_examples_are_unwrapped(ctx):
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/json": {"schema": {"type": "object"}, "examples": [{"value": {"name": "marker"}}]}
            },
        },
        components={"examples": {"Marker": {"value": {"name": "marker"}}}},
    )
    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)]
    assert {"name": "marker"} in bodies, bodies
    assert not any(
        isinstance(body, list) or (isinstance(body, dict) and ("value" in body or "$ref" in body)) for body in bodies
    ), bodies


def test_body_list_examples_without_data_are_skipped(ctx):
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object"},
                    "examples": [{"serializedValue": '{"name": "marker"}'}],
                }
            },
        },
        version="3.2.0",
    )
    assert [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)] == [{}]


def test_object_parameter_example_out_of_range_as_float32_is_not_a_positive_value(ctx):
    # `0.99999999` narrows to `1.0` in single precision, which `exclusiveMaximum` rejects.
    operation = build_operation(
        ctx,
        parameters=[
            {
                "name": "q",
                "in": "query",
                "required": True,
                "style": "deepObject",
                "explode": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "f": {"type": "number", "format": "float", "maximum": 1, "exclusiveMaximum": True},
                    },
                    "required": ["f"],
                },
                "example": {"f": 0.99999999},
            }
        ],
    )
    values = [case.query["q[f]"] for case in iter_cases(operation, GenerationMode.POSITIVE)]
    assert "0.99999999" not in values, values


def test_multipart_property_with_unregistered_content_type_falls_back_to_schema_generation(ctx):
    # An `encoding.contentType` with no registered strategy contributes nothing custom;
    # the property is generated from its schema like any other.
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string", "enum": ["from-schema"]}},
                        "required": ["file"],
                    },
                    "encoding": {"file": {"contentType": "application/x-unregistered"}},
                }
            },
        },
    )
    bodies = [case.body for case in iter_cases(operation, GenerationMode.POSITIVE)]
    assert {"file": "from-schema"} in bodies, bodies[:5]


def test_multipart_with_custom_encoding_and_unsatisfiable_required_part_is_only_omitted(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "count": {"type": "integer", "minimum": 5, "maximum": 1},
                        },
                        "required": ["file", "count"],
                    },
                    "encoding": {"file": {"contentType": "image/png"}},
                }
            },
        },
    )
    assert [(case.meta.phase.data.scenario, case.body) for case in iter_cases(operation, *ALL_MODES)] == [
        (CoverageScenario.MISSING_PARAMETER, NOT_SET)
    ]


def test_each_custom_media_type_alternative_yields_its_own_body(ctx):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))
    schemathesis.openapi.media_type("image/jpeg", st.just(b"\xff\xd8jpeg"))
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
            },
        },
    )
    assert [(case.media_type, case.body) for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        ("application/pdf", b"%PDF-1.4"),
        ("image/jpeg", b"\xff\xd8jpeg"),
    ]


def test_wildcard_custom_media_type_alternatives_yield_matching_bodies(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    schemathesis.openapi.media_type("image/jpeg", st.just(b"\xff\xd8jpeg"))
    operation = build_operation(
        ctx,
        request_body=ctx.openapi.request_body({"type": "string", "format": "binary"}, media_type="image/*"),
    )
    assert [(case.media_type, case.body) for case in iter_cases(operation, GenerationMode.POSITIVE)] == [
        ("image/png", b"\x89PNG"),
        ("image/jpeg", b"\xff\xd8jpeg"),
    ]


def test_built_in_image_media_types_yield_matching_files(ctx):
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}},
        },
    )
    assert [
        (case.media_type, file_extension(case.body.data)) for case in iter_cases(operation, GenerationMode.POSITIVE)
    ] == [("image/jpeg", "jpg")]


def test_custom_media_type_body_emits_no_positive_case_in_negative_mode(ctx):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))
    operation = build_operation(
        ctx,
        request_body=ctx.openapi.request_body({"type": "string", "format": "binary"}, media_type="application/pdf"),
    )
    assert [
        (case.meta.generation.mode, case.meta.phase.data.scenario)
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
    ] == [(GenerationMode.NEGATIVE, CoverageScenario.MISSING_PARAMETER)]


def test_multipart_body_with_custom_encoding_yields_positive_case(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object", "properties": {"file": {"type": "string", "format": "binary"}}},
                    "encoding": {"file": {"contentType": "image/png"}},
                }
            },
        },
    )
    assert [
        (case.meta.generation.mode, case.body)
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.body is not NOT_SET
    ] == [(GenerationMode.POSITIVE, {"file": b"\x89PNG"})]


def test_multipart_wildcard_custom_encoding_records_matching_part_content_type(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    operation = build_operation(
        ctx,
        request_body={
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object", "properties": {"file": {"type": "string", "format": "binary"}}},
                    "encoding": {"file": {"contentType": "image/*"}},
                }
            },
        },
    )
    assert [
        (case.body, case.multipart_content_types)
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.body is not NOT_SET
    ] == [({"file": b"\x89PNG"}, {"file": "image/png"})]


def test_error_feedback_without_observations_keeps_every_case(ctx):
    # An empty object sends the same request as leaving the parameter out, once as valid and once as invalid data.
    operation = build_operation(
        ctx,
        [ctx.openapi.parameter("query", "filter", {"type": "object", "properties": {"name": {"type": "string"}}})],
        method="get",
    )
    without_feedback, with_feedback = (
        [
            (case.generation_mode, case.query)
            for case in build_coverage_generator(
                operation.schema.config, operation, override=Override(), feedback=feedback, session=GenerationSession()
            )
            if case.method == "GET"
        ]
        for feedback in (FeedbackSources(), FeedbackSources(error_feedback=ErrorFeedbackStore()))
    )
    assert [mode for mode, query in without_feedback if not query] == [GenerationMode.POSITIVE, GenerationMode.NEGATIVE]
    assert with_feedback == without_feedback


def test_combination_cases_deduplicate_repeated_requests(ctx):
    # 'X-Token' is the same header as 'x-token', so the all-headers combination repeats the default request.
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("header", "x-token", {"type": "string", "enum": ["secret"]}),
                ctx.openapi.parameter("header", "X-Token", {"type": "string", "enum": ["secret"]}, required=False),
                ctx.openapi.parameter("header", "X-Other", {"type": "string", "enum": ["other"]}, required=False),
            ],
        },
    )
    stream = [
        (
            case.meta.phase.data.scenario.value,
            case.meta.generation.mode.value,
            case.meta.phase.data.parameter,
            dict(case.headers or {}),
        )
        for case in iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
    ]
    assert stream == [
        ("default_positive_test", "positive", None, {"x-token": "secret", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "0", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "0.5", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "true", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "null", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "null,null", "X-Other": "other"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "{}", "X-Other": "other"}),
        ("invalid_enum_value", "negative", "x-token", {"x-token": "AAA", "X-Other": "other"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "0"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "0.5"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "true"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "null"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "null,null"}),
        ("incorrect_type", "negative", "X-Other", {"x-token": "secret", "X-Other": "{}"}),
        ("invalid_enum_value", "negative", "X-Other", {"x-token": "secret", "X-Other": "AAA"}),
        ("missing_parameter", "negative", "x-token", {"X-Other": "other"}),
        ("object_only_required", "positive", None, {"x-token": "secret"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "0"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "0.5"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "true"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "null"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "null,null"}),
        ("incorrect_type", "negative", "x-token", {"x-token": "{}"}),
        ("invalid_enum_value", "negative", "x-token", {"x-token": "AAA"}),
        (
            "object_unexpected_properties",
            "negative",
            None,
            {"x-token": "secret", "x-schemathesis-unknown-property": "42"},
        ),
    ]


def test_combination_cases_with_body_deduplicate_repeated_requests(ctx):
    # The all-optional combination sends the same query and body as the array parameter's own positive case.
    operation = body_operation(
        ctx,
        {"enum": [{"x": 1}]},
        parameters=[
            ctx.openapi.parameter("query", "a", {"type": "string"}, required=False),
            ctx.openapi.parameter("query", "b", {"type": "array", "items": {"type": "string"}}, required=False),
        ],
    )
    sent = [
        (prepared.url, prepared.body)
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        for prepared in [Request(**case.as_transport_kwargs(base_url="http://127.0.0.1")).prepare()]
    ]
    assert len(sent) == len(set(sent)), sent


def test_boolean_parameter_schema(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("path", "p", True)],
        path="/items/{p}",
        method="get",
        version="3.1.0",
    )
    cases = iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
    assert cases
    for case in cases:
        assert_requests_call(case)


def test_boolean_parameter_type_negatives_are_not_boolean_literals(ctx):
    location = "query"
    # Servers read text such as `0` or `true` sent for a boolean parameter as a valid boolean.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter(location, "p", {"type": "boolean"})],
        path="/items",
        method="get",
    )
    assert [
        case.meta.raw_containers[ParameterLocation(location)]["p"]
        for case in iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario == CoverageScenario.INCORRECT_TYPE
    ] == [2, 0.5, "null", "AAA", ["null", "null"]]


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"oneOf": [{"type": "string"}, False]},
        {"allOf": [{"type": "string"}, True]},
    ],
    ids=["plain", "oneOf-false", "allOf-true"],
)
def test_string_query_parameter_with_boolean_subschema_has_no_wire_valid_negatives(ctx, schema):
    # Every query value is a string on the wire, so only omitting the parameter is negative.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "q", schema)],
        path="/items",
        method="get",
        version="3.1.0",
    )
    assert [(case.query, case.meta.phase.data.scenario) for case in iter_cases(operation, GenerationMode.NEGATIVE)] == [
        ({}, CoverageScenario.MISSING_PARAMETER)
    ]


def test_boolean_body_schema(ctx):
    operation = body_operation(ctx, True, media_type="application/json", version="3.1.0")
    cases = iter_cases(operation, GenerationMode.POSITIVE, GenerationMode.NEGATIVE)
    assert cases
    for case in cases:
        assert_requests_call(case)


ARRAY_QUERY_PARAMETER = {
    "name": "ids",
    "in": "query",
    "required": True,
    "schema": {"type": "array", "items": {"type": "string"}, "minItems": 0},
}
STRING_QUERY_PARAMETER_DISALLOWING_EMPTY = {
    "name": "ids",
    "in": "query",
    "required": True,
    "allowEmptyValue": False,
    "schema": {"type": "string"},
}
QUERY_PARAMETERS_ALLOWING_EMPTY = [
    {"name": "value", "in": "query", "required": True, "allowEmptyValue": True, "schema": schema}
    for schema in (
        {"type": "boolean"},
        {"type": "string", "enum": ["asc"]},
        {"type": "string", "minLength": 1},
    )
]


def test_empty_query_value_is_not_negative_when_the_schema_allows_it(ctx):
    # An empty value serializes to nothing, so generation avoids it - but the published schema may still allow it.
    operation = build_operation(ctx, parameters=[ARRAY_QUERY_PARAMETER], method="get")

    matching = [
        case
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS and case.query.get("ids") == []
    ]

    assert matching == []


def test_nullable_string_parameter_has_no_negatives_valid_as_text(ctx):
    # A list of nulls is sent as the text `null,null`, which is a valid string.
    parameter = ctx.openapi.parameter("header", "q", {"type": "string", "nullable": True})
    operation = build_operation(ctx, parameters=[parameter], method="get")

    assert [
        case.meta.phase.data.scenario
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "q"
    ] == [CoverageScenario.MISSING_PARAMETER]


def test_string_parameter_with_items_has_no_array_negatives_valid_as_text(ctx):
    location = "header"
    # Arrays are sent as text, which is a valid string, e.g. `[0]` as "0" or `[{}]` as "".
    schema = {"type": "string", "items": {"type": "string", "pattern": "^a=.+"}}
    parameter = ctx.openapi.parameter(location, "q", schema)
    operation = build_operation(ctx, parameters=[parameter], path="/foo", method="get")

    assert [
        case.meta.raw_containers[ParameterLocation(location)]["q"]
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "q" and case.meta.phase.data.scenario == CoverageScenario.INCORRECT_TYPE
    ] == []


def test_query_parameter_beside_another_branch_has_no_negatives_read_as_valid(ctx):
    # Servers read `null` as null and `true` or `0` as booleans.
    parameter = {
        "name": "q",
        "in": "query",
        "required": True,
        "allowEmptyValue": False,
        "schema": {"type": "integer", "nullable": True},
    }
    operation = build_operation(ctx, parameters=[parameter], method="get")

    assert [
        case.query.get("q")
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "q" and case.meta.phase.data.scenario != CoverageScenario.MISSING_PARAMETER
    ] == ["AAA", "true", "0.5"]


def test_one_of_parameter_has_no_negatives_read_as_valid(ctx):
    location = "path"
    expected = [
        (CoverageScenario.INVALID_PATTERN, "%C2%84"),
        (CoverageScenario.INCORRECT_TYPE, "null%2Cnull"),
        (CoverageScenario.INCORRECT_TYPE, "AAA"),
        (CoverageScenario.INCORRECT_TYPE, "0.5"),
    ]
    # `0` breaks the integer branch, yet its text matches the string branch.
    schema = {"oneOf": [{"type": "integer", "minimum": 1}, {"type": "string", "pattern": "^[a-z0-9_-]+$"}]}
    parameter = ctx.openapi.parameter(location, "key", schema)
    operation = build_operation(ctx, parameters=[parameter], method="get", path="/foo/{key}")

    assert [
        (case.meta.phase.data.scenario, case.get_container(ParameterLocation(location)).get("key"))
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "key"
    ] == expected


@pytest.mark.parametrize("location", ["path", "header"])
@pytest.mark.parametrize("collection_format", ["csv", "pipes"])
def test_negative_data_rejection_for_nested_array_parameter(ctx, response_factory, location, collection_format):
    # Servers read `0` as `[[0]]`, a valid array of integer arrays.
    parameter = {
        "name": "X-Ids",
        "in": location,
        "required": True,
        "type": "array",
        "items": {"type": "array", "items": {"type": "integer"}},
        "collectionFormat": collection_format,
    }
    path = "/items/{X-Ids}" if location == "path" else "/items"
    operation = build_operation(ctx, parameters=[parameter], path=path, method="get", version="2.0")
    response = response_factory.requests(status_code=200)

    reported = []
    for case in collect_cases(operation, GenerationMode.NEGATIVE):
        if case.meta.phase.data.scenario != CoverageScenario.INCORRECT_TYPE:
            continue
        try:
            negative_data_rejection(check_context(), response, case)
        except AcceptedNegativeData:
            reported.append(unquote(case.get_container(ParameterLocation(location))["X-Ids"]))

    assert "0" not in reported
    assert {"null,null", "AAA", "null", "true", "0.5"} <= set(reported)


def load_header_array_operation(ctx, **header):
    parameters = [
        {"name": "X-Ids", "in": "header", "required": True, "type": "array", **header},
        {"name": "limit", "in": "header", "type": "integer"},
    ]
    return build_operation(ctx, parameters=parameters, method="get", version="2.0")


INTEGERS = {"items": {"type": "integer"}, "minItems": 2, "maxItems": 3}
NESTED = {"items": {"type": "array", "items": {"type": "integer"}, "collectionFormat": "pipes"}}


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ({**INTEGERS, "collectionFormat": "csv"}, {"0,0", "0,0,0"}),
        # Not a header format, so there is no separator to use.
        ({**INTEGERS, "collectionFormat": "multi"}, {"0,0", "0,0,0"}),
        ({**NESTED, "enum": [[[1, 2], [3]]]}, {"1|2,3"}),
        ({"collectionFormat": "ssv", "items": {"type": "string"}, "enum": [["a", "", "b"]]}, {"a  b"}),
    ],
    ids=["csv", "multi", "nested", "blank-item-in-enum"],
)
def test_swagger_header_array_uses_declared_separator(ctx, response_factory, header, expected):
    operation = load_header_array_operation(ctx, **header)
    response = response_factory.requests(status_code=400)

    sent = set()
    for case in collect_cases(operation, GenerationMode.POSITIVE):
        sent.add(case.headers["X-Ids"])
        with pytest.raises(RejectedPositiveData):
            positive_data_acceptance(check_context(), response, case)

    assert expected <= sent
    if "minItems" in header:
        separator = {"pipes": "|", "ssv": " ", "tsv": "\t"}.get(header["collectionFormat"], ",")
        assert {len(value.split(separator)) for value in sent} <= {2, 3}


@pytest.mark.parametrize(
    "header",
    [
        {"items": {"type": "string"}, "minItems": 2, "maxItems": 3},
        {"items": {"type": "array", "items": {"type": "integer"}}, "minItems": 2, "maxItems": 3},
    ],
    ids=["strings", "nested"],
)
@pytest.mark.parametrize(
    "modes",
    [[GenerationMode.POSITIVE], [GenerationMode.NEGATIVE]],
)
def test_whitespace_separated_header_keeps_outer_items(ctx, header, modes):
    # HTTP clients reject header values opening with whitespace, and servers trim it.
    operation = load_header_array_operation(ctx, collectionFormat="ssv", **header)

    values = [case.headers["X-Ids"] for case in iter_cases(operation, *modes) if "X-Ids" in case.headers]

    assert values
    assert [value for value in values if value != value.strip()] == []


@pytest.mark.parametrize("parameter", QUERY_PARAMETERS_ALLOWING_EMPTY, ids=["boolean", "enum", "min-length"])
def test_allow_empty_value_is_not_negative(ctx, parameter):
    operation = build_operation(ctx, parameters=[parameter], method="get")

    assert all(case.query.get("value") != "" for case in collect_cases(operation, GenerationMode.NEGATIVE))


def test_numeric_bounds_on_string_parameter_are_not_negated(ctx):
    parameter = {"in": "query", "type": "string", "minimum": 1, "maximum": 15}
    # Numeric bounds never constrain a string, so the text "0" or "16" is a valid value.
    operation = build_operation(
        ctx, parameters=[{**parameter, "name": "x", "required": True}], version="2.0", path="/foo", method="get"
    )
    container = LOCATION_TO_CONTAINER[ParameterLocation(parameter["in"])]

    assert [
        (case.meta.phase.data.scenario, getattr(case, container).get("x"))
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "x"
    ] == [(CoverageScenario.MISSING_PARAMETER, None)]


def test_numeric_parameter_is_sent_blank(ctx):
    location = "path"
    # Spring reads a blank numeric value as null, which handlers often dereference.
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter(location, "x", {"type": "integer"}, required=True)],
        path="/foo/{x}",
        method="get",
    )
    container = LOCATION_TO_CONTAINER[ParameterLocation(location)]

    assert [
        case.meta.phase.data.scenario
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.parameter == "x" and getattr(case, container).get("x") == "%20"
    ] == [CoverageScenario.INCORRECT_TYPE]


def test_numeric_parameters_are_sent_blank_after_an_operation_with_a_nested_number(ctx):
    number = {"type": "number"}
    schema = ctx.openapi.load_schema(
        {
            "/filter": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "where", {"type": "object", "properties": {"price": number}})
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/items": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "limit", number, required=False),
                        ctx.openapi.parameter("query", "offset", number, required=False),
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    session = GenerationSession()

    def blank_queries(path):
        return [
            case.query
            for case in schema.iter_coverage_cases(
                schema[path]["GET"],
                generation_modes=[GenerationMode.NEGATIVE],
                generation_config=schema.config.generation,
                session=session,
            )
            if "" in case.query.values()
        ]

    blank_queries("/filter")

    assert blank_queries("/items") == [
        {"limit": "", "offset": "0"},
        {"limit": "0", "offset": ""},
        {"limit": ""},
        {"offset": ""},
    ]


def test_nullable_numeric_query_parameter_is_not_sent_blank(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "x", {"type": "integer", "nullable": True})],
        method="get",
    )

    assert all(case.query.get("x") != "" for case in collect_cases(operation, GenerationMode.NEGATIVE))


def test_empty_query_array_is_negative_among_other_parameters_when_the_schema_forbids_it(ctx):
    parameter = {
        "name": "ids",
        "in": "query",
        "required": True,
        "schema": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "style": "form",
        "explode": False,
    }
    second = {"name": "kind", "in": "query", "required": True, "schema": {"type": "string"}}
    operation = build_operation(ctx, parameters=[parameter, second, OPTIONAL_QUERY_PARAMETER], method="get")

    assert [
        case
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario == CoverageScenario.ARRAY_BELOW_MIN_ITEMS
        and case.meta.raw_containers.get(ParameterLocation.QUERY, {}).get("ids") == []
    ]


OPTIONAL_QUERY_PARAMETER = {"name": "extra", "in": "query", "schema": {"type": "string"}}


def test_empty_optional_query_value_is_not_negative_beside_only_optional_parameters(ctx):
    operation = build_operation(
        ctx,
        parameters=[{**STRING_QUERY_PARAMETER_DISALLOWING_EMPTY, "required": False}, OPTIONAL_QUERY_PARAMETER],
        method="get",
    )

    assert [
        case.query
        for case in iter_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.generation.mode == GenerationMode.NEGATIVE and case.query.get("ids") == ""
    ] == []


INTEGER = {"type": "integer"}
INTEGER_ARRAY = {"type": "array", "items": INTEGER}
STRING_ARRAY = {"type": "array", "items": {"type": "string"}}
OBJECT_WITH_INTEGER = {"type": "object", "properties": {"a": INTEGER}}
NESTED_OBJECT = {"type": "object", "properties": {"a": OBJECT_WITH_INTEGER}}
JOINED = {"explode": False}
DEEP_OBJECT = {"style": "deepObject", "explode": True}


def sent_negative_values(operation, **kwargs):
    # The query or the last path segment, or the header or cookie text.
    sent = []
    for case in iter_cases(operation, GenerationMode.NEGATIVE, **kwargs):
        if case.meta.phase.data.parameter != "x":
            continue
        transport_kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1")
        prepared = Request(
            method="GET",
            url=transport_kwargs["url"],
            params=transport_kwargs.get("params"),
            headers=transport_kwargs["headers"],
            cookies=transport_kwargs.get("cookies"),
        ).prepare()
        in_url = unquote(prepared.path_url).removeprefix("/foo").lstrip("/")
        sent.append(prepared.headers.get("x", prepared.headers.get("Cookie", in_url)))
    return sent


@pytest.mark.parametrize(
    ("version", "location", "schema", "style", "valid", "invalid"),
    [
        ("3.0.2", "path", INTEGER_ARRAY, {}, {"0"}, {"0.5", "AAA"}),
        ("3.0.2", "path", INTEGER_ARRAY, {"style": "label", "explode": True}, {".0", ".0.5"}, {".true", ".AAA"}),
        ("3.0.2", "header", INTEGER_ARRAY, {}, {"0"}, {"0.5", "AAA"}),
        ("3.0.2", "query", OBJECT_WITH_INTEGER, JOINED, {"?x=", "?x=,0.5"}, {"?x=a,0.5", "?x=a,AAA"}),
        ("3.0.2", "query", OBJECT_WITH_INTEGER, DEEP_OBJECT, {"?x=", "?x[]=0.5"}, {"?x[a]=0.5", "?x[a]=AAA"}),
        ("3.1.0", "query", {"type": ["integer", "boolean"], "maximum": 0}, {}, {"?x=1"}, {"?x=0.5", "?x=AAA"}),
    ],
    ids=[
        "path-array",
        "path-label-array",
        "header-array",
        "query-joined-object",
        "query-deep-object",
        "query-boolean-above-maximum",
    ],
)
def test_text_that_servers_read_as_valid_is_not_negative(ctx, version, location, schema, style, valid, invalid):
    operation = build_operation(
        ctx,
        parameters=[{"name": "x", "in": location, "required": location == "path", "schema": schema, **style}],
        path="/foo/{x}" if location == "path" else "/foo",
        method="get",
        version=version,
    )

    sent = set(sent_negative_values(operation))

    assert sent & valid == set()
    assert invalid - sent == set()


@pytest.mark.parametrize(
    ("version", "location", "definition", "expected"),
    [
        ("3.1.0", "path", {"schema": {"type": ["integer", "null"]}}, "null"),
        ("3.0.2", "query", {"schema": {**STRING_ARRAY, "maxItems": 2}, **JOINED}, "?x=,,"),
        (
            "3.0.2",
            "query",
            {"schema": {"type": "object", "additionalProperties": INTEGER}},
            "?x-schemathesis-additional=0.5",
        ),
        # No validator can be built for bytes, which YAML schemas may hold.
        ("3.0.2", "query", {"schema": {"type": "array", "items": {**INTEGER, "default": b"0"}}}, "?x=AAA"),
    ],
    ids=["path-null", "query-joined-array", "query-map", "query-bytes"],
)
def test_text_that_servers_may_reject_stays_negative(ctx, version, location, definition, expected):
    operation = build_operation(
        ctx,
        parameters=[{"name": "x", "in": location, "required": location == "path", **definition}],
        path="/foo/{x}" if location == "path" else "/foo",
        method="get",
        version=version,
    )

    assert expected in sent_negative_values(operation)


@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
def test_text_that_servers_read_as_valid_is_not_negative_beside_other_parameters(ctx, required):
    operation = build_operation(
        ctx,
        parameters=[
            {"name": "x", "in": "query", "required": required, "schema": INTEGER_ARRAY},
            {"name": "y", "in": "query", "schema": INTEGER},
        ],
        method="get",
    )

    sent = sent_negative_values(operation)

    assert not {"?x=0", "?x=0&y=0"} & set(sent)
    assert {"?x=0.5", "?x=0.5&y=0"} <= set(sent)


def test_values_past_a_learned_limit_stay_negative(ctx):
    operation = build_operation(
        ctx, [{"name": "x", "in": "query", "required": True, "schema": {"type": "string"}}], method="get"
    )
    store = ErrorFeedbackStore()
    store.record(
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.QUERY,
            parameter_path=("x",),
            kind=ObservationKind.SIZE_BOUND,
            raw_message="size must be at least 5",
            payload=SizeBoundPayload(min=5, max=None),
        )
    )

    assert "?x=0000" in sent_negative_values(operation, error_feedback=store)


def test_positive_multipart_upload_sends_a_named_real_file(ctx):
    # Handlers that decode the upload need a parseable file with a matching extension to reach their own logic.
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"image": {"type": "string", "format": "binary"}}, "required": ["image"]},
        media_type="multipart/form-data",
        path="/upload",
    )
    files = [
        REQUESTS_TRANSPORT.serialize_case(case)["files"]
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.meta.phase.data.parameter_location == ParameterLocation.BODY
    ]
    assert [("image", ("image.png", ANY, "application/octet-stream"))] in files, files
    assert any(part[1][1].startswith(b"\x89PNG\r\n\x1a\n") for parts in files for part in parts), files


def test_positive_bodies_follow_ref_sibling_keywords_as_the_draft_reads_them(ctx):
    operation = body_operation(
        ctx,
        {"type": "object", "properties": {"a": {"$ref": "#/components/schemas/A", "anyOf": [{"type": "null"}]}}},
        version="3.1.0",
        components={"schemas": {"A": {"type": "boolean"}}},
    )
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)


def test_negative_bodies_survive_invalid_keyword_behind_ref_in_any_of(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Filters"}),
            "responses": DEFAULT_RESPONSES,
        },
        version="3.1.0",
        components={
            "schemas": {
                "Filters": {
                    "anyOf": [
                        {"type": "integer"},
                        {"$ref": "#/components/schemas/Compound"},
                    ]
                },
                "Compound": {"$recursiveAnchor": True, "type": "string"},
            }
        },
    )
    assert coverage_bodies(operation, GenerationMode.NEGATIVE) == [
        {},
        [None, None],
        None,
        False,
        2.5890419884777833e-42,
    ]


def test_positive_arrays_satisfy_contains_the_openapi_30_validator_ignores(ctx):
    # Draft 4 has no `contains`, yet a server reading it still expects a matching element.
    body = {
        "type": "array",
        "items": {"type": "integer"},
        "contains": {"type": "integer", "minimum": 10},
        "maxItems": 256,
    }
    operation = body_operation(ctx, body)
    bodies = assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)
    assert [value for value in bodies if not any(item >= 10 for item in value)] == []


def test_positive_body_reaches_max_length_past_the_drawable_limit_for_a_permissive_pattern(ctx):
    length = 16384
    operation = body_operation(ctx, {"type": "string", "pattern": ".*", "maxLength": length})
    assert length in {len(case.body) for case in collect_cases(operation, GenerationMode.POSITIVE)}


@pytest.mark.parametrize(
    "body",
    [
        {"type": "object", "properties": {"a": {"type": "null"}}, "patternProperties": {"a": False}},
        {"type": "number", "exclusiveMaximum": -1e30, "multipleOf": 0.3},
    ],
    ids=["pattern-properties-forbidding", "multiple-of-past-exclusive-maximum-precision"],
)
def test_coverage_bodies_match_their_mode(ctx, body):
    operation = body_operation(ctx, body, version="3.1.0")
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)
    assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, source=collect_cases)


@pytest.mark.parametrize(
    ("mode", "body", "schema_kwargs", "assert_kwargs"),
    [
        # Float subtraction drifts off the multiple (`99999.99 - 0.01 = 99999.98000000001`).
        pytest.param(
            GenerationMode.POSITIVE,
            {
                "type": "object",
                "properties": {"amount": {"type": "number", "minimum": 0, "maximum": 99999.99, "multipleOf": 0.01}},
            },
            {"version": "2.0"},
            {},
            id="positive_number_near_boundary_respects_multiple_of",
        ),
        # Base's `additionalProperties: false` forbids the outer's only optional property.
        pytest.param(
            GenerationMode.POSITIVE,
            {
                "type": "object",
                "additionalProperties": False,
                "allOf": [{"$ref": "#/components/schemas/Base"}],
                "properties": {"properties": {"properties": {"x": {"type": "string"}}}},
            },
            {
                "components": {
                    "schemas": {
                        "Base": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"etag": {"type": "string"}},
                        }
                    }
                }
            },
            {"source": collect_cases},
            id="positive_body_under_allof_with_optional_outer_property_only",
        ),
        # Invalid formats stay strings when the type also allows `null`.
        pytest.param(
            GenerationMode.NEGATIVE,
            {"type": "object", "properties": {"email": {"type": ["string", "null"], "format": "email"}}},
            {},
            {},
            id="coverage_negative_format_nullable",
        ),
        pytest.param(
            GenerationMode.NEGATIVE,
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "maxItems": 20,
                        "items": {
                            "oneOf": [
                                {
                                    "allOf": [
                                        {
                                            "type": "object",
                                            "required": ["type", "role", "content"],
                                            "properties": {
                                                "role": {"type": "string", "enum": ["user", "assistant"]},
                                                "content": {"oneOf": [{"type": "string"}, {"type": "array"}]},
                                                "type": {"type": "string", "enum": ["message"]},
                                            },
                                        },
                                        {"properties": {"type": {"const": "EasyInputMessage"}}},
                                    ]
                                }
                            ],
                            "discriminator": {"propertyName": "type"},
                        },
                    }
                },
            },
            {},
            {},
            id="coverage_array_above_max_items_with_complex_items_schema",
        ),
        # `maxItems: 0` permits only `[]`.
        pytest.param(
            GenerationMode.POSITIVE,
            {
                "type": "object",
                "properties": {
                    "stacks": {"type": "array", "maxItems": 0, "items": {"type": "string", "enum": ["unknown"]}}
                },
            },
            {},
            {},
            id="positive_array_with_maxitems_zero",
        ),
        # `minLength`/`maxLength` do not apply to an integer.
        pytest.param(
            GenerationMode.NEGATIVE,
            {"type": "object", "properties": {"ttl": {"type": "integer", "minLength": 30, "maxLength": 3600}}},
            {},
            {},
            id="minlength_maxlength_negative_skipped_for_integer_type",
        ),
        pytest.param(
            GenerationMode.POSITIVE,
            {
                "type": "object",
                "additionalProperties": {"type": "integer"},
                "required": ["xa"],
                "allOf": [{"patternProperties": {"^x": {"minimum": 5}}}],
            },
            {},
            {},
            id="allof_pattern_properties_keep_outer_additional_properties_schema",
        ),
    ],
)
def test_coverage_bodies_match_a_single_mode(ctx, mode, body, schema_kwargs, assert_kwargs):
    operation = body_operation(ctx, body, **schema_kwargs)
    assert_bodies(operation, mode, valid=mode == GenerationMode.POSITIVE, **assert_kwargs)


def test_positive_body_drops_every_any_of_shape_the_parent_forbids(ctx):
    # Each branch proposes a key `additionalProperties: false` rejects, leaving only `null`.
    body = {
        "type": "object",
        "required": ["data"],
        "properties": {
            "data": {
                "additionalProperties": False,
                "anyOf": [
                    {"properties": {"last_name": {"type": "string"}}, "required": ["last_name"]},
                    {"properties": {"nickname": {"type": "string"}}, "required": ["nickname"]},
                ],
            }
        },
    }
    operation = body_operation(ctx, body)
    assert assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases) == [{"data": None}]


def test_additional_property_name_skips_a_declared_one(ctx):
    body = {
        "type": "object",
        "properties": {"x-schemathesis-additional": {"type": "string"}},
        "additionalProperties": {"type": "integer"},
    }
    operation = body_operation(ctx, body)
    bodies = assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)
    assert {"x-schemathesis-additional": "", "x-schemathesis-additional1": 0} in bodies


def test_no_unexpected_property_when_every_candidate_name_matches_a_property_pattern(ctx):
    # A name matching `patternProperties` is checked by that pattern, so it cannot break `additionalProperties: false`.
    body = {"type": "object", "patternProperties": {"property": {"type": "string"}}, "additionalProperties": False}
    operation = body_operation(ctx, body)
    assert assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, source=collect_cases) == [
        {"property": {}},
        {"property": [None, None]},
        {"property": None},
        {"property": False},
        {"property": 0},
        [None, None],
        "AAA",
        None,
        False,
        0,
    ]


def test_no_pattern_violation_for_properties_sharing_a_pattern_every_string_matches(ctx):
    inner = {"type": "string", "minLength": 1, "pattern": "[\\s\\S]"}
    operation = body_operation(ctx, {"type": "object", "properties": {"alpha": inner, "beta": dict(inner)}})
    bodies = assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, source=collect_cases)
    assert [body for body in bodies if isinstance(body, dict) and "" not in body.values()] == [
        {"alpha": "0", "beta": {}},
        {"alpha": "0", "beta": [None, None]},
        {"alpha": "0", "beta": None},
        {"alpha": "0", "beta": False},
        {"alpha": "0", "beta": 0},
        {"alpha": {}, "beta": "0"},
        {"alpha": [None, None], "beta": "0"},
        {"alpha": None, "beta": "0"},
        {"alpha": False, "beta": "0"},
        {"alpha": 0, "beta": "0"},
    ]


def test_negative_bodies_for_formats_with_narrow_violations(ctx):
    operation = body_operation(ctx, {"type": "number", "format": "float", "minimum": 0.1})
    assert assert_bodies(operation, GenerationMode.NEGATIVE, valid=False, source=collect_cases) == [
        -0.9,
        {},
        [None, None],
        "AAA",
        None,
        False,
    ]


def test_no_invalid_format_query_value_when_its_pattern_has_no_python_equivalent(ctx):
    parameter = ctx.openapi.parameter("query", "q", {"type": "string", "format": "date", "pattern": "\\p{Tibetan}"})
    operation = build_operation(ctx, parameters=[parameter], method="get", version="3.1.0")
    assert [case.query for case in collect_cases(operation, GenerationMode.NEGATIVE)] == [{}] * 12


def targeted_values(operation, mode, container, name):
    return [
        (getattr(case, container) or {}).get(name)
        for case in collect_cases(operation, mode)
        if case.meta.phase.data.parameter == name
    ]


def test_negative_query_value_past_the_generation_buffer(ctx):
    schema = {"type": "string", "maxLength": 65536}
    operation = build_operation(ctx, parameters=[ctx.openapi.parameter("query", "q", schema)], method="get")
    assert targeted_values(operation, GenerationMode.NEGATIVE, "query", "q") == [None, "a" * 65537]


def test_no_positive_case_when_the_pattern_needs_characters_the_location_cannot_hold(ctx):
    schema = {
        "type": "string",
        "pattern": "arn:aws:kinesisvideo:[a-z0-9-]+:[0-9]+:[a-z]+/[a-zA-Z0-9_.-]+/[0-9]+",
        "minLength": 1,
        "maxLength": 1024,
    }
    operation = build_operation(
        ctx, parameters=[ctx.openapi.parameter("path", "p", schema)], method="get", path="/foo/{p}"
    )
    with pytest.raises(pytest.fail.Exception, match="generated no cases"):
        collect_cases(operation, GenerationMode.POSITIVE)


def test_positive_content_type_header_parameter_follows_the_body_media_types(ctx):
    expected = [
        ("application/xml", "text/plain"),
        ("application/xml", "text/plain"),
        ("application/xml", "application/json"),
    ]
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("header", "Content-Type", {"type": "string", "enum": ["application/xml"]})],
        request_body={
            "required": True,
            "content": {
                "application/json": {"schema": {"type": "object"}},
                "text/plain": {"schema": {"type": "string"}},
            },
        },
    )
    assert sorted(
        (case.headers["Content-Type"], case.media_type) for case in collect_cases(operation, GenerationMode.POSITIVE)
    ) == sorted(expected)


UNREPRESENTABLE_HEADER = {"type": "string", "pattern": "^-$"}


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (
            {"X-A": {"type": "string", "enum": ["a"]}, "X-Dash": UNREPRESENTABLE_HEADER},
            [("Only required properties", {}), ("Default positive test case", {"X-A": "a"})],
        ),
        (
            {
                "X-0": UNREPRESENTABLE_HEADER,
                "X-A": {"type": "string", "enum": ["a"]},
                "X-B": {"type": "string", "enum": ["b"]},
                "X-C": {"type": "string", "enum": ["c"]},
            },
            [
                ("All required and 2 optional properties", {"X-A": "a", "X-B": "b"}),
                ("All required properties and optional 'X-C'", {"X-C": "c"}),
                ("All required properties and optional 'X-B'", {"X-B": "b"}),
                ("All required properties and optional 'X-A'", {"X-A": "a"}),
                ("Only required properties", {}),
                ("Default positive test case", {"X-A": "a", "X-B": "b", "X-C": "c"}),
            ],
        ),
    ],
    ids=["optional-without-a-value", "combination-size"],
)
def test_positive_optional_combinations_describe_only_sent_headers(ctx, headers, expected):
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("query", "q", {"type": "string", "enum": ["q"]}),
            *(ctx.openapi.parameter("header", name, schema, required=None) for name, schema in headers.items()),
        ],
        method="get",
    )
    assert [
        (case.meta.phase.data.description, case.headers) for case in collect_cases(operation, GenerationMode.POSITIVE)
    ] == expected


def test_positive_body_for_repeated_consumes_entry_is_not_sent_twice(ctx):
    operation = ctx.openapi.load_operation(
        "POST /foo",
        {
            "parameters": [
                ctx.openapi.parameter("body", "body", {"type": "object", "properties": {"a": {"type": "integer"}}})
            ],
        },
        version="2.0",
        consumes=["application/json", "application/json"],
    )
    assert [(case.media_type, case.body) for case in collect_cases(operation, GenerationMode.POSITIVE)] == [
        ("application/json", {"a": 2**63}),
        ("application/json", {}),
        ("application/json", {"a": 0}),
    ]


def test_parameter_with_an_always_true_not_still_gets_a_value(ctx):
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("path", "p", {"type": "string", "not": False}),
            ctx.openapi.parameter("header", "X-A", {"type": "string", "not": False}),
        ],
        method="get",
        path="/foo/{p}",
        version="3.1.0",
    )
    assert [(case.path_parameters, case.headers) for case in collect_cases(operation, GenerationMode.POSITIVE)] == [
        ({"p": "0"}, {"X-A": ""})
    ]


def test_negative_query_array_with_items_the_validator_cannot_load(ctx):
    # A value JSON cannot hold, such as YAML `!!binary`, keeps the validator from loading, so every negative ships.
    schema = {"type": "array", "items": {"type": "string", "x-raw": b"\x00"}}
    operation = build_operation(ctx, parameters=[ctx.openapi.parameter("query", "ids", schema)], method="get")
    assert targeted_values(operation, GenerationMode.NEGATIVE, "query", "ids") == [[], "AAA", "null", "false", "0"]


def test_content_type_header_parameter_pinned_to_the_body_media_type_when_its_schema_cannot_check(ctx):
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("header", "Content-Type", True)],
        body={"type": "object"},
        version="3.1.0",
    )
    assert [(case.headers, case.body) for case in collect_cases(operation, GenerationMode.POSITIVE)] == [
        ({"Content-Type": "application/json"}, {})
    ]


def test_custom_encoded_multipart_body_in_optional_request_body(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    operation = build_operation(
        ctx,
        request_body={
            "content": {
                "multipart/form-data": {
                    "schema": {"type": "object", "properties": {"file": {"type": "string", "format": "binary"}}},
                    "encoding": {"file": {"contentType": "image/png"}},
                }
            }
        },
    )
    assert [
        (case.headers, case.body) for case in collect_cases(operation, GenerationMode.NEGATIVE) if case.headers
    ] == [
        ({"Accept": "application/xml"}, {"file": b"\x89PNG"}),
        ({"Accept": ";"}, {"file": b"\x89PNG"}),
        ({"Content-Type": "text/plain"}, {"file": b"\x89PNG"}),
        ({"Content-Type": ";"}, {"file": b"\x89PNG"}),
        ({"Content-Type": "multipart/form-data"}, NOT_SET),
    ]


def test_no_positive_custom_media_type_body_beside_a_required_parameter_without_values(ctx):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))
    operation = build_operation(
        ctx,
        parameters=[ctx.openapi.parameter("query", "q", {"type": "string", "enum": []})],
        request_body=ctx.openapi.request_body({"type": "string", "format": "binary"}, media_type="application/pdf"),
    )
    with pytest.raises(pytest.fail.Exception, match="generated no cases"):
        collect_cases(operation, GenerationMode.POSITIVE)


def coverage_bodies(operation, mode):
    try:
        cases = collect_cases(operation, mode)
    except pytest.fail.Exception:
        return []
    return [case.body for case in cases if body_mode(case) == mode and case.media_type is not None]


BODY_TYPE_VIOLATIONS = [[None, None], "AAA", None, False, 0]


@pytest.mark.parametrize(
    ("version", "body", "components", "positive", "negative"),
    [
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {"ab": {"type": "integer"}},
                "patternProperties": {"^\\p{L}$": {"type": "string"}},
                "required": ["ab"],
            },
            None,
            [{"ab": 2**63}, {"ab": 0}],
            [
                {},
                {"ab": {}},
                {"ab": [None, None]},
                {"ab": "AAA"},
                {"ab": None},
                {"ab": False},
                {"ab": 2.5890419884777833e-42},
                *BODY_TYPE_VIOLATIONS,
            ],
        ),
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {
                    "a": {"type": "string", "pattern": "^a+$", "minLength": 2},
                    "b": {"type": "string", "pattern": "^a+$", "minLength": 2, "title": "x"},
                },
                "required": ["a", "b"],
            },
            None,
            [{"a": "aa", "b": "aaa"}, {"a": "aaa", "b": "aa"}, {"a": "aa", "b": "aa"}],
            [
                {"a": "aa"},
                {"b": "aa"},
                {"a": "aa", "b": "a"},
                {"a": "aa", "b": "00"},
                {"a": "aa", "b": {}},
                {"a": "aa", "b": [None, None]},
                {"a": "aa", "b": None},
                {"a": "aa", "b": False},
                {"a": "aa", "b": 0},
                {"a": "a", "b": "aa"},
                {"a": "00", "b": "aa"},
                {"a": {}, "b": "aa"},
                {"a": [None, None], "b": "aa"},
                {"a": None, "b": "aa"},
                {"a": False, "b": "aa"},
                {"a": 0, "b": "aa"},
                *BODY_TYPE_VIOLATIONS,
            ],
        ),
        (
            "3.0.2",
            {
                "type": "array",
                "items": {"type": "object", "properties": {"a": {"type": "string", "pattern": "(?<=a+)b"}}},
            },
            None,
            [[], [{}]],
            [[[None, None]], ["AAA"], [None], [False], [0], {}, "AAA", None, False, 0],
        ),
        (
            "3.1.0",
            {
                "type": "object",
                "properties": {"a": {"oneOf": [{"$ref": "#/components/schemas/F"}, {"type": "integer"}]}},
                "required": ["a"],
            },
            {"F": False},
            [{"a": 2**63}, {"a": 0}],
            [
                {},
                {"a": "AAA"},
                {"a": 2.5890419884777833e-42},
                {"a": {}},
                {"a": [None, None]},
                {"a": OVERSIZED},
                {"a": ""},
                {"a": False},
                {"a": True},
                {"a": None},
                *BODY_TYPE_VIOLATIONS,
            ],
        ),
        (
            "3.1.0",
            {
                "allOf": [
                    {"$ref": "#/components/schemas/T"},
                    {"type": "object", "properties": {"a": {"type": "integer"}}},
                ]
            },
            {"T": True},
            [{}],
            [
                {"a": {}},
                {"a": [None, None]},
                {"a": "AAA"},
                {"a": None},
                {"a": False},
                {"a": 2.5890419884777833e-42},
                *BODY_TYPE_VIOLATIONS,
            ],
        ),
        (
            "3.0.2",
            {
                "allOf": [
                    {"type": "object", "additionalProperties": False},
                    {"type": "object", "additionalProperties": False},
                ]
            },
            None,
            [{}],
            [*BODY_TYPE_VIOLATIONS, {"x-schemathesis-unknown-property": 42}],
        ),
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {"a": {"type": "string", "format": "uuid", "pattern": "^[0-9a-f-]+$", "maxLength": 200}},
                "required": ["a"],
            },
            None,
            None,
            [
                {},
                {"a": ""},
                {"a": "0"},
                {"a": {}},
                {"a": [None, None]},
                {"a": None},
                {"a": False},
                {"a": 0},
                *BODY_TYPE_VIOLATIONS,
            ],
        ),
        (
            "3.0.2",
            {
                "type": "object",
                "properties": {
                    "a": {
                        "type": "array",
                        "items": {"type": ["integer", "string"]},
                        "contains": {"type": "integer"},
                        "maxContains": 1,
                        "minItems": 3,
                    }
                },
                "required": ["a"],
            },
            None,
            [{"a": [0, "", "", ""]}, {"a": [0, "", ""]}],
            None,
        ),
        (
            "3.1.0",
            {"type": "object", "additionalProperties": {"type": "integer"}, "propertyNames": False},
            None,
            [{}],
            BODY_TYPE_VIOLATIONS,
        ),
        (
            "3.0.2",
            {"type": "object", "maxProperties": 0, "propertyNames": {"not": {}}},
            None,
            [{}],
            BODY_TYPE_VIOLATIONS,
        ),
        (
            "3.1.0",
            {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}, "uniqueItems": True},
            None,
            [[]],
            [
                [0, 0],
                [{}],
                [[None, None]],
                ["AAA"],
                [None],
                [False],
                [2.5890419884777833e-42],
                {},
                "AAA",
                None,
                False,
                0,
            ],
        ),
        ("3.0.2", {"type": "string", "enum": ["AAA"]}, None, ["AAA"], [-58800, {}, [None, None], None, False, 0]),
        (
            "3.1.0",
            {"type": "object", "propertyNames": {"type": "string", "maxLength": 2}},
            None,
            [{}],
            [{"000": ""}, *BODY_TYPE_VIOLATIONS],
        ),
        (
            "3.1.0",
            {"type": "array", "prefixItems": [{"not": {}}, {"type": "integer"}]},
            None,
            [[]],
            [{}, "AAA", None, False, 0],
        ),
        ("3.0.2", {"type": "string", "multipleOf": 2}, None, [OVERSIZED, ""], [{}, [None, None], None, False, 0]),
        ("3.0.2", {"type": "array", "uniqueItems": False}, None, [[]], [{}, "AAA", None, False, 0]),
        (
            "3.0.2",
            {"type": "string", "uniqueItems": True, "not": {"minItems": 2}},
            None,
            None,
            [["null", "null"], {}, [None, None], None, False, 0],
        ),
        ("3.0.2", {"type": "string", "format": "iri"}, None, ["https://0.com"], [{}, [None, None], None, False, 0]),
        (
            "3.1.0",
            {"type": "integer", "minimum": 6, "exclusiveMinimum": 5},
            None,
            [2**63, 7, 6],
            [5, {}, [None, None], "AAA", None, False, 2.5890419884777833e-42],
        ),
        (
            "3.0.2",
            {"type": "string", "minLength": 2, "not": {"maxLength": 1}},
            None,
            [OVERSIZED, "000", "00"],
            [[], 2**63, "0", True, {}, [None, None], None, False, 0],
        ),
        ("3.0.2", {"type": "array", "maxItems": 40000}, None, [[]], [{}, "AAA", None, False, 0]),
        (
            "3.0.2",
            {"type": "array", "maxItems": 1, "items": {"not": {}}},
            None,
            [[]],
            [[{}], [[None, None]], [2**63], [0], [OVERSIZED], [""], [False], [True], [None], {}, "AAA", None, False, 0],
        ),
        (
            "3.0.2",
            {"type": "array", "maxItems": 1, "uniqueItems": True, "items": {"not": {}}},
            None,
            [[]],
            [[{}], [[None, None]], [2**63], [0], [OVERSIZED], [""], [False], [True], [None], {}, "AAA", None, False, 0],
        ),
        ("3.0.2", {"type": "object", "minProperties": 0}, None, [{}], BODY_TYPE_VIOLATIONS),
        (
            "3.0.2",
            {"type": "array", "contains": {"type": "string", "pattern": "(?u)^a+$"}},
            None,
            [],
            [{}, "AAA", None, False, 0],
        ),
    ],
    ids=[
        "pattern-properties-python-cannot-read",
        "properties-sharing-a-pattern",
        "items-with-a-lookbehind-pattern",
        "one-of-with-a-reference-to-false",
        "all-of-with-a-reference-to-true",
        "all-of-closed-objects",
        "uuid-with-a-pattern-and-a-max-length",
        "max-contains",
        "property-names-false",
        "max-properties-zero-and-no-valid-names",
        "prefix-items-with-unique-items",
        "enum-of-the-default-invalid-value",
        "property-names-max-length",
        "prefix-items-starting-with-false",
        "string-multiple-of",
        "unique-items-false",
        "string-with-array-keywords",
        "iri-format-under-openapi-30",
        "exclusive-minimum-equal-to-the-value-below-minimum",
        "min-length-contradicted-by-not",
        "max-items-past-the-generation-buffer",
        "max-items-with-false-items",
        "max-items-with-false-unique-items",
        "min-properties-zero",
        "contains-with-an-inline-unicode-flag-pattern",
    ],
)
def test_coverage_bodies(ctx, version, body, components, positive, negative):
    extra = {"components": {"schemas": components}} if components else {}
    operation = body_operation(ctx, body, version=version, **extra)
    if positive is not None:
        assert coverage_bodies(operation, GenerationMode.POSITIVE) == positive
    if negative is not None:
        assert coverage_bodies(operation, GenerationMode.NEGATIVE) == negative


@pytest.mark.parametrize(
    ("version", "schema"),
    [
        ("3.0.2", {"type": "array", "items": {"type": "object", "minProperties": 1}}),
        ("3.1.0", {"type": "array", "prefixItems": [{"type": "object", "minProperties": 1}]}),
    ],
    ids=["items", "prefix-items"],
)
def test_no_empty_object_item_negative_for_an_optional_query_array(ctx, version, schema):
    # `q=` with an empty object serializes to nothing, which is a valid request for an optional parameter.
    operation = build_operation(
        ctx, parameters=[ctx.openapi.parameter("query", "q", schema, required=None)], method="get", version=version
    )
    assert targeted_values(operation, GenerationMode.NEGATIVE, "query", "q") == [
        [["null", "null"]],
        "AAA",
        "null",
        "true",
        "0.5",
        "0",
    ]


def test_form_body_with_a_false_any_of_branch(ctx):
    body = {
        "type": "object",
        "properties": {"a": {"anyOf": [{"type": "integer", "maximum": 5}, False]}},
        "required": ["a"],
    }
    operation = body_operation(ctx, body, version="3.1.0", media_type="application/x-www-form-urlencoded")
    assert coverage_bodies(operation, GenerationMode.POSITIVE) == [{"a": 4}, {"a": 5}, {"a": 0}]
    assert coverage_bodies(operation, GenerationMode.NEGATIVE) == [{}, {"a": 6}, {"a": "AAA"}, {"a": True}, {"a": 0.5}]


@pytest.mark.parametrize(
    ("schema", "lengths"),
    [
        ({"pattern": "^[a-z]+$", "minLength": 9000}, [9001, 9000]),
        ({"pattern": "^[A-Z]+$", "minLength": 12000}, [12001, 12000]),
        ({"pattern": "^[A-Z]{12000,}$"}, [12000]),
        ({"pattern": "^[A-Z]+$", "minLength": 17000, "maxLength": 17000}, [17000]),
        ({"pattern": r"^\p{L}+$", "minLength": 9000}, [9001, 9000]),
        ({"pattern": "^(?=.*[0-9])[a-z0-9]+$", "minLength": 9000}, [9001, 9000]),
        ({"pattern": "^(?=[a-z])[a-z0-9]+$", "minLength": 9000, "maxLength": 9000}, [9000]),
        ({"pattern": "^([A-Z]{12000,}){2}$"}, [24000]),
        ({"pattern": "^([A-Z]+|[0-9]+)$", "minLength": 9000}, [9001, 9000]),
    ],
    ids=[
        "min-length",
        "longer-min-length",
        "repeat-in-pattern",
        "exact-length",
        "unicode-property",
        "lookahead",
        "lookahead-at-the-start",
        "long-repeat-in-long-repeat",
        "alternatives",
    ],
)
def test_positive_body_string_with_long_pattern_match(ctx, schema, lengths):
    body = {"type": "object", "properties": {"a": {"type": "string", **schema}}, "required": ["a"]}
    operation = body_operation(ctx, body)
    assert [len(body["a"]) for body in coverage_bodies(operation, GenerationMode.POSITIVE)] == lengths
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)


def test_negative_value_under_long_pattern_property(ctx):
    body = {"type": "object", "patternProperties": {"^[A-Z]{12000,}$": {"type": "integer", "maximum": 5}}}
    objects = [
        {len(name): value for name, value in body.items()}
        for body in coverage_bodies(body_operation(ctx, body), GenerationMode.NEGATIVE)
        if isinstance(body, dict)
    ]
    assert {12000: 6} in objects, objects


def test_negative_body_below_min_properties_past_the_drawn_limit(ctx):
    operation = body_operation(ctx, {"type": "object", "minProperties": 300, "properties": {"x0": {"type": "integer"}}})
    below = [
        body
        for body in coverage_bodies(operation, GenerationMode.NEGATIVE)
        if isinstance(body, dict) and len(body) == 299
    ]
    assert below == [{f"x{index}": None for index in range(1, 300)}]


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


PROPERTY = {"type": "object", "required": ["property"], "properties": {"property": {"type": "string"}}}
# A trimmed CQL2 grammar: `Func` arguments recurse through `$dynamicRef`, which Draft 4 reads as "anything".
CQL2_LIKE = {
    "Expr": {"$dynamicAnchor": "expr", "oneOf": [_ref("Cmp"), _ref("Func"), {"type": "boolean"}]},
    "Cmp": {
        "type": "object",
        "required": ["op", "args"],
        "properties": {
            "op": {"enum": ["="]},
            "args": {"type": "array", "minItems": 2, "maxItems": 2, "items": _ref("Scalar")},
        },
    },
    "Scalar": {"oneOf": [_ref("Casei"), _ref("Func"), _ref("Prop")]},
    "Casei": {
        "type": "object",
        "required": ["op", "args"],
        "properties": {
            "op": {"enum": ["casei"]},
            "args": {"type": "array", "minItems": 1, "maxItems": 1, "items": {"oneOf": [_ref("Prop"), _ref("Func")]}},
        },
    },
    "Func": {
        "type": "object",
        "required": ["op", "args"],
        "properties": {
            "op": {"type": "string", "not": {"enum": ["=", "casei"]}},
            "args": {"type": "array", "items": {"oneOf": [_ref("Prop"), {"$dynamicRef": "#expr"}]}},
        },
    },
    "Prop": PROPERTY,
}


def test_negative_bodies_are_rejected_under_every_draft(ctx):
    # A 3.0 body can reference a grammar written for a newer draft; a negative only one reading
    # rejects is a valid request under the other.
    operation = body_operation(ctx, _ref("Expr"), version="3.0.2", components={"schemas": CQL2_LIKE})
    document = json.loads(
        json.dumps({"$ref": "#/$defs/Expr", "$defs": CQL2_LIKE}).replace("#/components/schemas/", "#/$defs/")
    )
    validators = [
        body_validator(operation, validator_cls=jsonschema_rs.Draft4Validator),
        jsonschema_rs.Draft202012Validator(document),
    ]

    bodies = [case.body for case in iter_cases(operation, GenerationMode.NEGATIVE) if case.body is not NOT_SET]

    assert bodies, "No negative bodies generated"
    assert [value for value in bodies if any(validator.is_valid(value) for validator in validators)] == []


def test_coverage_pattern_with_identity_escape_in_query(ctx):
    schema = build_schema(
        ctx,
        [ctx.openapi.parameter("query", "latitude", {"type": "string", "pattern": r"^\-?\d+$"})],
    )

    assert_positive_coverage(schema, [{"query": {"latitude": "0"}}])


def test_positive_bodies_honor_ref_siblings_and_target_in_openapi_31(ctx):
    # Draft 2020-12 applies both the `$ref` target and the keywords beside it.
    operation = body_operation(
        ctx,
        {"$ref": "#/components/schemas/Target", "maximum": 100},
        version="3.1.0",
        components={"schemas": {"Target": {"type": "integer", "maximum": 10}}},
    )
    assert_bodies(operation, GenerationMode.POSITIVE, valid=True, source=collect_cases)


def test_large_number_in_non_body_parameters(ctx):
    operation = build_operation(
        ctx,
        parameters=[
            ctx.openapi.parameter("path", "id", {"type": "integer"}),
            ctx.openapi.parameter("query", "limit", {"type": "integer", "format": "int32"}),
            ctx.openapi.parameter("header", "X-Amount", {"type": "number"}),
        ],
        path="/foo/{id}",
        method="get",
    )
    assert [
        (case.path_parameters, case.query, case.headers)
        for case in iter_cases(operation, GenerationMode.POSITIVE)
        if case.meta.phase.data.scenario == CoverageScenario.LARGE_NUMBER
    ] == [
        ({"id": "9223372036854775808"}, {"limit": "-2147483648"}, {"X-Amount": "0"}),
        ({"id": "0"}, {"limit": "-2147483648"}, {"X-Amount": "9223372036854775808"}),
    ]
