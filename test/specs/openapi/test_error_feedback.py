from __future__ import annotations

import json

import jsonschema_rs
import pytest

from schemathesis.core.error_feedback import (
    MAX_ENTRIES_PER_BUCKET,
    BoundDirection,
    DateTimeShape,
    DateTimeShapePayload,
    EnumPayload,
    ErrorFeedbackStore,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.error_feedback.collector import parse_observations, record_response
from schemathesis.core.error_feedback.parsers.drf import DRFParser
from schemathesis.core.error_feedback.parsers.spring import SpringParser
from schemathesis.core.error_feedback.pipeline import FeedbackPipeline
from schemathesis.core.jsonschema import BUNDLE_STORAGE_KEY, make_validator, resolve_bundled_ref
from schemathesis.core.jsonschema.patterns import normalize_regex
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import deepclone
from schemathesis.core.transport import Response
from schemathesis.generation import GenerationMode
from schemathesis.specs.openapi._hypothesis import _body_required_per_feedback
from schemathesis.specs.openapi.definitions import OPENAPI_30, OPENAPI_31, SWAGGER_20
from schemathesis.specs.openapi.error_feedback import (
    DAY_FIRST_DATE_PATTERN,
    DAY_FIRST_DATE_TIME_PATTERN,
    LOCAL_DATE_TIME_PATTERN,
    SPACED_LOCAL_DATE_TIME_PATTERN,
    AdditionalPropertiesAdjustment,
    DateTimeShapeAdjustment,
    EnumAdjustment,
    FormatAdjustment,
    NumericBoundAdjustment,
    PatternAdjustment,
    RequiredFieldAdjustment,
    SizeBoundAdjustment,
    TypeMismatchAdjustment,
    UnexpectedPropertyAdjustment,
    apply_adjustments,
)
from test.core.error_feedback.helpers import meta_for, record_400
from test.core.error_feedback.parsers.helpers import DRF_DETAIL_WRAPPED_BODY, drf_observation

# Schema Object meta-validators per spec version. Adjusted schemas must pass them, or meta-schema draws fail,
# e.g. `required: []` violates `minItems: 1` in Swagger 2.0 and Open API 3.0.
_SCHEMA_OBJECT_VALIDATORS: dict[str, jsonschema_rs.Validator] = {
    "2.0": make_validator(
        {"$ref": "#/definitions/schema", "definitions": SWAGGER_20["definitions"]},
        jsonschema_rs.Draft4Validator,
    ),
    "3.0": make_validator(
        {"$ref": "#/definitions/Schema", "definitions": OPENAPI_30["definitions"]},
        jsonschema_rs.Draft4Validator,
    ),
    "3.1": make_validator(
        {"$ref": "#/$defs/schema", "$defs": OPENAPI_31["$defs"]},
        jsonschema_rs.Draft202012Validator,
    ),
}


def _has_type_union(value: object) -> bool:
    """Detect OpenAPI 3.1 / JSON Schema 2020-12 type-union syntax (`type: [..., null]`)."""
    if isinstance(value, dict):
        if isinstance(value.get("type"), list):
            return True
        return any(_has_type_union(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_type_union(v) for v in value)
    return False


def _assert_valid_schema_object(input_schema: object, out: object, *, draft: str = "3.0") -> None:
    """An adjustment must not make a valid Schema Object invalid; invalid inputs are skipped.

    `type: [..., null]` selects the 3.1 validator; others use `draft` (3.0 by default, which rejects `required: []`).
    """
    if not isinstance(out, dict) or not isinstance(input_schema, dict):
        return
    effective_draft = "3.1" if _has_type_union(out) or _has_type_union(input_schema) else draft
    validator = _SCHEMA_OBJECT_VALIDATORS[effective_draft]
    if not validator.is_valid(input_schema):
        return
    try:
        validator.validate(out)
    except jsonschema_rs.ValidationError as exc:
        raise AssertionError(f"Adjustment output is not a valid Schema Object: {exc}") from exc


def _apply_body_adjustment(adjustment, schema, observations, case_factory, *, draft="3.0"):
    # Adjustments edit in place; a clone keeps the parametrized input intact for the validity check and reruns.
    out = adjustment.apply(
        operation=case_factory().operation,
        location=ParameterLocation.BODY,
        schema=deepclone(schema),
        observations=observations,
    )
    _assert_valid_schema_object(schema, out, draft=draft)
    return out


def test_spring_parser_locates_declared_query_parameters(ctx, case_factory):
    # Spring omits the field's location, so a declared query parameter must not pass for a body field.
    operation = ctx.openapi.load_operation(
        "GET /api/stats",
        {
            "parameters": [ctx.openapi.parameter("query", "month", {"type": "integer"}, required=None)],
        },
    )
    body = {"errors": [{"field": "month", "defaultMessage": "must be between 1 and 12"}]}
    observations = SpringParser().parse(operation=operation, body=body, case=case_factory(operation=operation))
    assert observations
    assert {o.location for o in observations} == {ParameterLocation.QUERY}


def _adjust_after_error(operation, case_factory, response_factory, body):
    response = Response.from_any(response_factory.requests(content=json.dumps(body).encode(), status_code=400))
    store = ErrorFeedbackStore()
    for observation in FeedbackPipeline.from_registry().parse(
        operation=operation, case=case_factory(operation=operation), response=response
    ):
        store.record(observation)
    schema = operation.body[0].optimized_schema
    return apply_adjustments(operation=operation, location=ParameterLocation.BODY, schema=schema, store=store)


def _drf_query_operation(ctx, parameters):
    operation = ctx.openapi.load_operation("GET /api/audio", {"parameters": parameters})
    return operation


@pytest.mark.parametrize(
    ("parameters", "expected_path"),
    [
        ([{"name": "tags", "in": "query", "schema": {"type": "string"}}], ("tags",)),
        (
            [
                {
                    "name": "detail",
                    "in": "query",
                    "style": "deepObject",
                    "schema": {"type": "object", "properties": {"tags": {"type": "string"}}},
                }
            ],
            ("detail", "tags"),
        ),
    ],
    ids=["detail-envelope", "declared-detail-parameter"],
)
def test_drf_parser_unwraps_detail_envelope_around_query_errors(ctx, case_factory, parameters, expected_path):
    operation = _drf_query_operation(ctx, parameters)
    assert DRFParser().parse(
        operation=operation, body=DRF_DETAIL_WRAPPED_BODY, case=case_factory(operation=operation)
    ) == (
        drf_observation(
            operation="GET /api/audio",
            location=ParameterLocation.QUERY,
            path=expected_path,
            kind=ObservationKind.MUST_NOT_BE_BLANK,
            raw_message="This field may not be blank.",
        ),
    )


@pytest.mark.parametrize(
    ("body", "expected_paths"),
    [
        ({"detail": "Invalid input."}, []),
        ({"detail": {"tags": ["This field may not be blank."]}}, [("tags",)]),
    ],
    ids=["detail-message", "detail-envelope"],
)
def test_drf_parser_detail_message_is_not_an_envelope(ctx, case_factory, body, expected_paths):
    operation = _drf_query_operation(ctx, [ctx.openapi.parameter("query", "tags", {"type": "string"}, required=None)])
    observations = DRFParser().parse(operation=operation, body=body, case=case_factory(operation=operation))
    assert [observation.parameter_path for observation in observations] == expected_paths


@pytest.mark.parametrize(
    "body",
    [
        DRF_DETAIL_WRAPPED_BODY,
        {"error": "validation_failed", "details": {"tags": ["This field may not be blank."]}},
    ],
    ids=["detail", "details-next-to-error-code"],
)
def test_drf_detail_envelope_refines_declared_query_parameter(ctx, response_factory, body):
    operation = _drf_query_operation(ctx, [ctx.openapi.parameter("query", "tags", {"type": "string"}, required=None)])
    response = Response.from_any(response_factory.requests(content=json.dumps(body).encode(), status_code=400))
    store = ErrorFeedbackStore()
    record_response(store=store, operation=operation, case=operation.Case(query={"tags": "x"}), response=response)
    schema = operation.query.schema
    adjusted = apply_adjustments(operation=operation, location=ParameterLocation.QUERY, schema=schema, store=store)
    _assert_valid_schema_object(schema, adjusted)
    assert adjusted == {
        "type": "object",
        "properties": {"tags": {"type": "string", "minLength": 1}},
        "additionalProperties": False,
        "required": ["tags"],
    }


_CLOSED_FILTER = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}


# Undeclared query parameters are still sent, so a server may require one; a closed `deepObject` value gains no member.
@pytest.mark.parametrize(
    ("parameter", "query", "body", "expected"),
    [
        (
            {"name": "tags", "in": "query", "schema": {"type": "string"}},
            {"tags": "rock"},
            {"page": ["This field is required."]},
            {
                "type": "object",
                "properties": {"tags": {"type": "string"}, "page": {"type": "string", "minLength": 1}},
                "additionalProperties": False,
                "required": ["page"],
            },
        ),
        (
            {"name": "filter", "in": "query", "style": "deepObject", "explode": True, "schema": _CLOSED_FILTER},
            {"filter": {"a": "x"}},
            {"filter": {"b": ["This field is required."]}},
            {"type": "object", "properties": {"filter": _CLOSED_FILTER}, "additionalProperties": False},
        ),
    ],
    ids=["undeclared-parameter-learned", "closed-deep-object-unchanged"],
)
def test_required_undeclared_query_parameter_is_learned(ctx, response_factory, parameter, query, body, expected):
    operation = _drf_query_operation(ctx, [parameter])
    response = Response.from_any(response_factory.requests(content=json.dumps(body).encode(), status_code=400))
    store = ErrorFeedbackStore()
    record_response(store=store, operation=operation, case=operation.Case(query=query), response=response)
    schema = operation.query.schema
    adjusted = apply_adjustments(operation=operation, location=ParameterLocation.QUERY, schema=schema, store=store)
    _assert_valid_schema_object(schema, adjusted)
    assert adjusted == expected


@pytest.mark.parametrize(
    "body",
    [
        {
            "type": "https://tools.ietf.org/html/rfc9110#section-15.5.1",
            "title": "One or more validation errors occurred.",
            "status": 400,
            "errors": {"limit": ["The field limit must be between 1 and 10."]},
        },
        {
            "error": "validation_failed",
            "details": {
                "limit": [
                    "Ensure this value is greater than or equal to 1.",
                    "Ensure this value is less than or equal to 10.",
                ]
            },
        },
    ],
    ids=["aspnet", "envelope"],
)
def test_pipeline_locates_post_errors_in_declared_query_parameters(ctx, response_factory, body):
    operation = ctx.openapi.load_operation(
        "POST /api/items",
        {
            "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"}, required=None)],
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"name": {"type": "string"}}}, required=None
            ),
        },
    )
    case = operation.Case(query={"limit": 100}, body={"name": "item"}, _meta=meta_for(GenerationMode.POSITIVE))
    response = Response.from_any(response_factory.requests(content=json.dumps(body).encode(), status_code=400))
    store = ErrorFeedbackStore()
    record_response(store=store, operation=operation, case=case, response=response)

    query_schema = operation.query.schema
    adjusted = apply_adjustments(
        operation=operation,
        location=ParameterLocation.QUERY,
        schema=query_schema,
        store=store,
    )
    _assert_valid_schema_object(query_schema, adjusted)
    assert adjusted == {
        "type": "object",
        "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    ("response_body", "expected_kinds"),
    [
        (
            {"id": ["Ensure this value is less than or equal to 10."]},
            [ObservationKind.NUMERIC_BOUND],
        ),
        (
            {
                "message": "The id field must not be greater than 10.",
                "errors": {"id": ["The id field must not be greater than 10."]},
            },
            [ObservationKind.NUMERIC_BOUND],
        ),
        (
            {
                "type": "https://symfony.com/errors/validation",
                "title": "Validation Failed",
                "detail": "id: This value should be less than or equal to 10.",
                "violations": [
                    {
                        "propertyPath": "id",
                        "title": "This value should be less than or equal to 10.",
                        "template": "This value should be less than or equal to {{ compared_value }}.",
                        "parameters": {"{{ value }}": "500", "{{ compared_value }}": "10"},
                        "type": "urn:uuid:30fbb013-d015-4232-8b3b-8f3be97a7e14",
                    }
                ],
            },
            [ObservationKind.NUMERIC_BOUND],
        ),
        (
            {
                "type": "https://tools.ietf.org/html/rfc9110#section-15.5.1",
                "title": "One or more validation errors occurred.",
                "status": 400,
                "errors": {"Id": ["The field Id must be between 1 and 10."]},
            },
            [ObservationKind.NUMERIC_BOUND, ObservationKind.NUMERIC_BOUND],
        ),
    ],
    ids=["drf", "laravel", "symfony", "aspnet"],
)
def test_pipeline_prefers_sent_body_field_over_declared_path_parameter(
    ctx, case_factory, response_factory, response_body, expected_kinds
):
    operation = ctx.openapi.load_operation(
        "PUT /api/items/{id}",
        {
            "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                },
                required=None,
            ),
        },
    )
    response = Response.from_any(response_factory.requests(content=json.dumps(response_body).encode(), status_code=400))

    case = case_factory(operation=operation, path_parameters={"id": "abc"}, body={"id": 500, "name": "x"})
    assert [
        (observation.location, observation.parameter_path, observation.kind)
        for observation in parse_observations(operation=operation, case=case, response=response)
    ] == [(ParameterLocation.BODY, ("id",), kind) for kind in expected_kinds]

    case = case_factory(operation=operation, path_parameters={"id": "abc"}, body={"name": "x"})
    assert [
        (observation.location, observation.parameter_path, observation.kind)
        for observation in parse_observations(operation=operation, case=case, response=response)
    ] == [(ParameterLocation.PATH, ("id",), kind) for kind in expected_kinds]


_CLOSED_TOKEN_BODY = {"type": "object", "properties": {"token": {"type": "string"}}, "additionalProperties": False}
_CLOSED_CODE_BODY = {"type": "object", "properties": {"code": {"type": "string"}}, "additionalProperties": False}
_NAMED = {"$ref": "#/x-bundled/Name"}
_NAME = {"Name": {"type": "object", "properties": {"name": {"type": "string"}}}}
_COUNT = {"properties": {"count": {"type": "integer"}}}
_LIST = {"$ref": "#/x-bundled/List"}
_NAMES = {**_NAME, "List": {"type": "array"}}
_REQUIRED_NAMES = {
    **_NAMES,
    "Name": {"type": "object", "properties": {"name": {"type": "string", "minLength": 1}}, "required": ["name"]},
}


def _build_observations(*paths: tuple[str | int, ...]) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=p,
            kind=ObservationKind.MUST_NOT_BE_BLANK,
            raw_message="must not be blank",
        )
        for p in paths
    )


@pytest.mark.parametrize(
    "input_schema, paths, expected",
    [
        (
            {"type": "object", "properties": {"email": {"type": "string"}}},
            [("email",)],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {"type": "object", "properties": {}},
            [("email",)],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {"type": "object", "properties": {"email": {"type": "string", "minLength": 5}}},
            [("email",)],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "minLength": 5}},
                "required": ["email"],
            },
        ),
        (
            {"type": "object", "properties": {"age": {"type": "integer"}}},
            [("age",)],
            {
                "type": "object",
                "properties": {"age": {"type": "integer"}},
                "required": ["age"],
            },
        ),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {}},
                    {"type": "string"},
                ]
            },
            [("email",)],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"email": {"type": "string", "minLength": 1}},
                        "required": ["email"],
                    },
                    {"type": "string"},
                ]
            },
        ),
        (True, [("email",)], True),
        (
            {
                "type": ["object", "null"],
                "properties": {"email": {"type": ["string", "null"]}},
            },
            [("email",)],
            {
                "type": ["object", "null"],
                "properties": {"email": {"type": ["string", "null"], "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {
                "type": ["object", "null"],
                "properties": {"age": {"type": ["integer", "null"]}},
            },
            [("age",)],
            {
                "type": ["object", "null"],
                "properties": {"age": {"type": ["integer", "null"]}},
                "required": ["age"],
            },
        ),
        (
            {"properties": {"email": {"type": "string"}}, "required": "garbage"},
            [("email",)],
            {
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {"type": "object", "properties": {"email": True}},
            [("email",)],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {"type": "object", "properties": {"email": False}},
            [("email",)],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
        (
            {"type": "string"},
            [("email",)],
            {"type": "string"},
        ),
        (
            {"oneOf": [{"type": "string"}, {"type": "number"}]},
            [("email",)],
            {"oneOf": [{"type": "string"}, {"type": "number"}]},
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string"}},
                    }
                },
            },
            [("contact", "email")],
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string", "minLength": 1}},
                        "required": ["email"],
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {}},
            [("address", "street")],
            {
                "type": "object",
                "properties": {
                    "address": {
                        "type": "object",
                        "properties": {"street": {"type": "string", "minLength": 1}},
                        "required": ["street"],
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {}},
            [("address", "city", "zip")],
            {
                "type": "object",
                "properties": {
                    "address": {
                        "type": "object",
                        "properties": {
                            "city": {
                                "type": "object",
                                "properties": {"zip": {"type": "string", "minLength": 1}},
                                "required": ["zip"],
                            }
                        },
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {}},
            [()],
            {"type": "object", "properties": {}},
        ),
        (
            {"type": "object", "properties": {}},
            [("foo", 0, "bar")],
            {"type": "object", "properties": {}},
        ),
        (
            {"type": "object", "properties": {}},
            [("foo", 0)],
            {"type": "object", "properties": {}},
        ),
        (
            {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            [("email",)],
            {
                "type": "object",
                "properties": {"name": {"type": "string"}, "email": {"type": "string", "minLength": 1}},
                "required": ["name", "email"],
            },
        ),
        (
            {"type": "object"},
            [("address", "zip")],
            {
                "type": "object",
                "properties": {
                    "address": {
                        "type": "object",
                        "properties": {"zip": {"type": "string", "minLength": 1}},
                        "required": ["zip"],
                    }
                },
            },
        ),
        (
            _CLOSED_TOKEN_BODY,
            [("email",), ("details", "token")],
            _CLOSED_TOKEN_BODY,
        ),
        (
            _CLOSED_TOKEN_BODY,
            [("token",)],
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 1}}, "required": ["token"]},
        ),
        (
            {"type": "object", "additionalProperties": False},
            [("email",)],
            {"type": "object", "additionalProperties": False},
        ),
        (
            {"type": "object", "properties": {"token": {"type": "string"}}, "unevaluatedProperties": False},
            [("email",)],
            {"type": "object", "properties": {"token": {"type": "string"}}, "unevaluatedProperties": False},
        ),
        (
            {"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}},
            [("address", "email"), ("address", "details", "token")],
            {"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}},
        ),
        (
            {"type": "object", "properties": {"items": {"type": "array", "items": _CLOSED_TOKEN_BODY}}},
            [("items", 0, "email")],
            {"type": "object", "properties": {"items": {"type": "array", "items": _CLOSED_TOKEN_BODY}}},
        ),
        (
            {"allOf": [_CLOSED_TOKEN_BODY, {"type": "object", "properties": {"name": {"type": "string"}}}]},
            [("email",)],
            {"allOf": [_CLOSED_TOKEN_BODY, {"type": "object", "properties": {"name": {"type": "string"}}}]},
        ),
        (
            {"type": "object", "properties": {"token": {"type": "string"}}, "allOf": [_CLOSED_TOKEN_BODY]},
            [("email",)],
            {"type": "object", "properties": {"token": {"type": "string"}}, "allOf": [_CLOSED_TOKEN_BODY]},
        ),
        (
            {"oneOf": [_CLOSED_TOKEN_BODY, {"type": "object", "properties": {}}]},
            [("email",)],
            {
                "oneOf": [
                    _CLOSED_TOKEN_BODY,
                    {
                        "type": "object",
                        "properties": {"email": {"type": "string", "minLength": 1}},
                        "required": ["email"],
                    },
                ]
            },
        ),
        (
            {
                "type": "object",
                "properties": {"address": {"$ref": "#/x-bundled/schema1"}},
                BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY},
            },
            [("address", "email")],
            {
                "type": "object",
                "properties": {"address": {"$ref": "#/x-bundled/schema1"}},
                BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY},
            },
        ),
        (
            {"$ref": "#/x-bundled/schema1", BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY}},
            [("email",)],
            {"$ref": "#/x-bundled/schema1", BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY}},
        ),
        (
            {
                "$ref": "#/x-bundled/schema1",
                BUNDLE_STORAGE_KEY: {"schema1": {"type": "object", "allOf": [{"$ref": "#/x-bundled/schema1"}]}},
            },
            [("email",)],
            {
                "$ref": "#/x-bundled/schema1",
                BUNDLE_STORAGE_KEY: {
                    "schema1": {
                        "type": "object",
                        "allOf": [{"$ref": "#/x-bundled/schema1"}],
                        "properties": {"email": {"type": "string", "minLength": 1}},
                        "required": ["email"],
                    }
                },
            },
        ),
        (
            {"type": "object", "oneOf": [_CLOSED_TOKEN_BODY, _CLOSED_CODE_BODY]},
            [("email",)],
            {"type": "object", "oneOf": [_CLOSED_TOKEN_BODY, _CLOSED_CODE_BODY]},
        ),
        (
            {"type": "object", "anyOf": [_CLOSED_TOKEN_BODY]},
            [("email",)],
            {"type": "object", "anyOf": [_CLOSED_TOKEN_BODY]},
        ),
        (
            {
                "type": "object",
                "oneOf": [{"$ref": "#/x-bundled/schema1"}, {"$ref": "#/x-bundled/schema2"}],
                BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY, "schema2": _CLOSED_CODE_BODY},
            },
            [("email",)],
            {
                "type": "object",
                "oneOf": [{"$ref": "#/x-bundled/schema1"}, {"$ref": "#/x-bundled/schema2"}],
                BUNDLE_STORAGE_KEY: {"schema1": _CLOSED_TOKEN_BODY, "schema2": _CLOSED_CODE_BODY},
            },
        ),
        (
            {
                "type": "object",
                "oneOf": [{"$ref": "#/x-bundled/schema1"}, {"$ref": "#/x-bundled/schema2"}],
                BUNDLE_STORAGE_KEY: {
                    "schema1": {"allOf": [{"$ref": "#/x-bundled/schema3"}]},
                    "schema2": {"allOf": [{"$ref": "#/x-bundled/schema3"}], "required": ["token"]},
                    "schema3": _CLOSED_TOKEN_BODY,
                },
            },
            [("email",)],
            {
                "type": "object",
                "oneOf": [{"$ref": "#/x-bundled/schema1"}, {"$ref": "#/x-bundled/schema2"}],
                BUNDLE_STORAGE_KEY: {
                    "schema1": {"allOf": [{"$ref": "#/x-bundled/schema3"}]},
                    "schema2": {"allOf": [{"$ref": "#/x-bundled/schema3"}], "required": ["token"]},
                    "schema3": _CLOSED_TOKEN_BODY,
                },
            },
        ),
        (
            {
                "type": "object",
                "allOf": [{"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}, "required": ["address"]}],
            },
            [("address", "email")],
            {
                "type": "object",
                "allOf": [{"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}, "required": ["address"]}],
            },
        ),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}},
                    {"type": "object", "properties": {"address": {"type": "object", "properties": {}}}},
                ]
            },
            [("address", "details", "token")],
            {
                "oneOf": [
                    {"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}},
                    {
                        "type": "object",
                        "properties": {
                            "address": {
                                "type": "object",
                                "properties": {
                                    "details": {
                                        "type": "object",
                                        "properties": {"token": {"type": "string", "minLength": 1}},
                                        "required": ["token"],
                                    }
                                },
                            }
                        },
                    },
                ]
            },
        ),
        (
            {**_CLOSED_TOKEN_BODY, "patternProperties": {"^x-": {"type": "string"}}},
            [("x-trace",)],
            {
                **_CLOSED_TOKEN_BODY,
                "patternProperties": {"^x-": {"type": "string"}},
                "properties": {"token": {"type": "string"}, "x-trace": {"type": "string", "minLength": 1}},
                "required": ["x-trace"],
            },
        ),
        (
            {
                "type": "object",
                "allOf": [{"patternProperties": {"^x-": {"type": "string"}}}],
                "unevaluatedProperties": False,
            },
            [("x-trace",)],
            {
                "type": "object",
                "allOf": [{"patternProperties": {"^x-": {"type": "string"}}}],
                "unevaluatedProperties": False,
                "properties": {"x-trace": {"type": "string", "minLength": 1}},
                "required": ["x-trace"],
            },
        ),
        (
            {**_NAMED, **_COUNT, "unevaluatedProperties": False, BUNDLE_STORAGE_KEY: _NAMES},
            [("count",), ("name",), ("undeclared",)],
            {
                **_NAMED,
                **_COUNT,
                "required": ["count"],
                "unevaluatedProperties": False,
                BUNDLE_STORAGE_KEY: _REQUIRED_NAMES,
            },
        ),
        (
            {
                "type": "object",
                "properties": {"item": {**_NAMED, **_COUNT}, "items": {**_LIST, "items": {**_NAMED, **_COUNT}}},
                BUNDLE_STORAGE_KEY: _NAMES,
            },
            [("item", "count"), ("items", 0, "count"), ("items", 0, "name")],
            {
                "type": "object",
                "properties": {
                    "item": {**_NAMED, **_COUNT, "required": ["count"]},
                    "items": {**_LIST, "items": {**_NAMED, **_COUNT, "required": ["count"]}},
                },
                BUNDLE_STORAGE_KEY: _REQUIRED_NAMES,
            },
        ),
        (
            {
                "$ref": "#/x-bundled/schema1",
                BUNDLE_STORAGE_KEY: {
                    "schema1": {
                        "type": "object",
                        "allOf": [{"$ref": "#/x-bundled/schema1"}],
                        "unevaluatedProperties": False,
                    }
                },
            },
            [("email",)],
            {
                "$ref": "#/x-bundled/schema1",
                BUNDLE_STORAGE_KEY: {
                    "schema1": {
                        "type": "object",
                        "allOf": [{"$ref": "#/x-bundled/schema1"}],
                        "unevaluatedProperties": False,
                    }
                },
            },
        ),
        (
            {
                "oneOf": [
                    {"type": "object", "allOf": [{"properties": {"address": _CLOSED_TOKEN_BODY}}]},
                    {"type": "object", "properties": {}},
                ]
            },
            [("address", "email")],
            {
                "oneOf": [
                    {"type": "object", "allOf": [{"properties": {"address": _CLOSED_TOKEN_BODY}}]},
                    {
                        "type": "object",
                        "properties": {
                            "address": {
                                "type": "object",
                                "properties": {"email": {"type": "string", "minLength": 1}},
                                "required": ["email"],
                            }
                        },
                    },
                ]
            },
        ),
        (
            {"type": "object", "anyOf": [_CLOSED_TOKEN_BODY, True]},
            [("email",)],
            {
                "type": "object",
                "anyOf": [_CLOSED_TOKEN_BODY, True],
                "properties": {"email": {"type": "string", "minLength": 1}},
                "required": ["email"],
            },
        ),
    ],
    ids=[
        "string-property-bump-minlength",
        "absent-property-inject",
        "stronger-minlength-preserved",
        "integer-property-required-only",
        "oneof-applies-to-object-branch",
        "bool-schema-passthrough",
        "type-union-with-null-tightens-string",
        "type-union-with-null-preserves-non-string",
        "non-list-required-discarded",
        "boolean-true-leaf-replaced-with-default",
        "boolean-false-leaf-replaced-with-default",
        "non-object-root-no-targets-passthrough",
        "oneof-with-no-object-branches-no-targets-passthrough",
        "nested-path-tightens-and-marks-required",
        "nested-path-creates-missing-intermediate-object",
        "deep-path-synthesises-only-leaf-required",
        "empty-path-observation-skipped",
        "non-string-step-in-prefix-skipped",
        "non-string-leaf-skipped",
        "existing-required-kept",
        "nested-path-under-object-without-properties",
        "closed-object-gains-no-property",
        "closed-object-declared-property-required",
        "closed-object-without-properties-gains-none",
        "unevaluated-properties-closed-object-gains-no-property",
        "closed-nested-object-gains-no-property",
        "closed-array-items-gain-no-property",
        "closed-all-of-branch-blocks-root",
        "closed-all-of-branch-blocks-its-parent",
        "closed-one-of-branch-skipped-open-branch-kept",
        "closed-object-behind-ref-gains-no-property",
        "closed-root-behind-ref-gains-no-property",
        "self-referencing-all-of-open-object",
        "closed-one-of-branches-block-root",
        "closed-any-of-branch-blocks-root",
        "closed-one-of-ref-branches-block-root",
        "one-of-branches-sharing-a-closed-base-block-root",
        "closed-nested-object-in-all-of-branch-blocks-root",
        "closed-nested-object-in-one-of-branch-skipped-open-branch-kept",
        "closed-object-pattern-property-required",
        "unevaluated-properties-pattern-property-in-all-of-branch-required",
        "properties-next-to-reference-required",
        "nested-properties-next-to-reference-required",
        "self-referencing-all-of-closed-by-unevaluated-properties",
        "closed-nested-object-in-all-of-of-one-of-branch-skipped-open-branch-kept",
        "boolean-any-of-branch-keeps-root-open",
    ],
)
def test_required_field_adjustment_applies_correctly(input_schema, paths, expected, case_factory):
    assert (
        _apply_body_adjustment(RequiredFieldAdjustment(), input_schema, _build_observations(*paths), case_factory)
        == expected
    )


def test_required_field_adjustment_idempotent(case_factory):
    # `apply` mutates in place, so a second pass over the same dict must not drift.
    schema = {"type": "object", "properties": {}}
    observations = _build_observations(("email",))
    operation = case_factory().operation

    original = {**schema}
    RequiredFieldAdjustment().apply(
        operation=operation,
        location=ParameterLocation.BODY,
        schema=schema,
        observations=observations,
    )
    _assert_valid_schema_object(original, schema)
    snapshot = {**schema, "properties": {**schema["properties"]}, "required": [*schema["required"]]}
    RequiredFieldAdjustment().apply(
        operation=operation,
        location=ParameterLocation.BODY,
        schema=schema,
        observations=observations,
    )
    _assert_valid_schema_object(snapshot, schema)
    assert schema == snapshot


def test_apply_adjustments_returns_input_when_no_observations(case_factory):
    schema = {"type": "object", "properties": {}}
    store = ErrorFeedbackStore()
    out = apply_adjustments(
        operation=case_factory().operation,
        location=ParameterLocation.BODY,
        schema=schema,
        store=store,
    )
    _assert_valid_schema_object(schema, out)
    assert out is schema


def _build_size_bound_observations(
    *items: tuple[tuple[str | int, ...], int | None, int | None],
) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.SIZE_BOUND,
            raw_message=f"size must be between {min_value} and {max_value}",
            payload=SizeBoundPayload(min=min_value, max=max_value),
        )
        for path, min_value, max_value in items
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"username": {"type": "string"}}},
            [(("username",), 0, 15)],
            {
                "type": "object",
                "properties": {"username": {"type": "string", "minLength": 0, "maxLength": 15}},
            },
        ),
        (
            {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}},
            [(("tags",), 1, 5)],
            {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5},
                },
            },
        ),
        (
            {"type": "object", "properties": {"meta": {"type": "object"}}},
            [(("meta",), 1, 10)],
            {
                "type": "object",
                "properties": {"meta": {"type": "object", "minProperties": 1, "maxProperties": 10}},
            },
        ),
        (
            {"type": "object", "properties": {"age": {"type": "integer"}}},
            [(("age",), 0, 100)],
            {"type": "object", "properties": {"age": {"type": "integer"}}},
        ),
        (
            {
                "type": "object",
                "properties": {"username": {"type": "string", "minLength": 5, "maxLength": 50}},
            },
            [(("username",), 0, 15)],
            {
                "type": "object",
                "properties": {"username": {"type": "string", "minLength": 5, "maxLength": 15}},
            },
        ),
        (
            {"type": "object", "properties": {"username": {"type": ["string", "null"]}}},
            [(("username",), 0, 15)],
            {
                "type": "object",
                "properties": {"username": {"type": ["string", "null"], "minLength": 0, "maxLength": 15}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("username",), 0, 15)],
            {"type": "object", "properties": {}},
        ),
        (
            {"type": "string"},
            [(("username",), 0, 15)],
            {"type": "string"},
        ),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"username": {"type": "string"}}},
                    {"type": "string"},
                ]
            },
            [(("username",), 0, 15)],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"username": {"type": "string", "minLength": 0, "maxLength": 15}},
                    },
                    {"type": "string"},
                ]
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string"}},
                    }
                },
            },
            [(("contact", "email"), 5, 64)],
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string", "minLength": 5, "maxLength": 64}},
                    }
                },
            },
        ),
        (True, [(("username",), 0, 15)], True),
        (
            {"type": "object", "properties": {"username": {"type": "string"}}},
            [((), 0, 15)],
            {"type": "object", "properties": {"username": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"username": {"type": "string"}}},
            [((0,), 0, 15)],
            {"type": "object", "properties": {"username": {"type": "string"}}},
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {"type": "object", "properties": "broken"},
                },
            },
            [(("contact", "email"), 5, 64)],
            {
                "type": "object",
                "properties": {
                    "contact": {"type": "object", "properties": "broken"},
                },
            },
        ),
        (
            {"type": "object", "properties": {"username": {"type": "string", "maxLength": 10}}},
            [(("username",), 0, 15)],
            {"type": "object", "properties": {"username": {"type": "string", "minLength": 0, "maxLength": 10}}},
        ),
        (
            {"type": "object", "properties": {"name": {"type": "string"}}},
            [(("name",), 3, None)],
            {"type": "object", "properties": {"name": {"type": "string", "minLength": 3}}},
        ),
        (
            {"type": "object", "properties": {"name": {"type": "string"}}},
            [(("name",), None, 20)],
            {"type": "object", "properties": {"name": {"type": "string", "maxLength": 20}}},
        ),
    ],
    ids=[
        "string-property-applies-length-bounds",
        "array-property-applies-item-bounds",
        "object-property-applies-property-bounds",
        "integer-property-no-applicable-keyword",
        "tighter-server-bound-overrides-looser-existing",
        "type-union-with-null-applies-length-bounds",
        "absent-property-not-synthesised",
        "non-object-root-passthrough",
        "oneof-applies-to-object-branch",
        "nested-path-applies-bounds",
        "bool-schema-passthrough",
        "empty-path-observation-skipped",
        "non-string-step-skipped",
        "non-dict-intermediate-properties-skipped",
        "stricter-existing-bound-preserved",
        "min-only-payload",
        "max-only-payload",
    ],
)
def test_size_bound_adjustment_applies_correctly(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(
            SizeBoundAdjustment(), input_schema, _build_size_bound_observations(*items), case_factory
        )
        == expected
    )


def _build_format_observations(*items: tuple[tuple[str | int, ...], str]) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.FORMAT,
            raw_message=f"must be a valid {name}",
            payload=FormatPayload(name=name),
        )
        for path, name in items
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"email": {"type": "string"}}},
            [(("email",), "email")],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "format": "email"}},
            },
        ),
        (
            {
                "type": "object",
                "properties": {"email": {"type": "string", "format": "uri"}},
            },
            [(("email",), "email")],
            {
                "type": "object",
                "properties": {"email": {"type": "string", "format": "uri"}},
            },
        ),
        (
            {"type": "object", "properties": {"age": {"type": "integer"}}},
            [(("age",), "email")],
            {"type": "object", "properties": {"age": {"type": "integer"}}},
        ),
        (
            {"type": "object", "properties": {"email": {"type": ["string", "null"]}}},
            [(("email",), "email")],
            {
                "type": "object",
                "properties": {"email": {"type": ["string", "null"], "format": "email"}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("email",), "email")],
            {"type": "object", "properties": {}},
        ),
        (True, [(("email",), "email")], True),
        ({"type": "string"}, [(("email",), "email")], {"type": "string"}),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"email": {"type": "string"}}},
                    {"type": "string"},
                ]
            },
            [(("email",), "email")],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"email": {"type": "string", "format": "email"}},
                    },
                    {"type": "string"},
                ]
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "oneOf": [
                            True,
                            {"type": "object", "properties": {"email": {"type": "string"}}},
                        ]
                    }
                },
            },
            [(("contact", "email"), "email")],
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "oneOf": [
                            True,
                            {
                                "type": "object",
                                "properties": {"email": {"type": "string", "format": "email"}},
                            },
                        ]
                    }
                },
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string"}},
                    }
                },
            },
            [(("contact", "email"), "email")],
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"email": {"type": "string", "format": "email"}},
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}},
            [((), "email")],
            {"type": "object", "properties": {"x": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}},
            [((0,), "email")],
            {"type": "object", "properties": {"x": {"type": "string"}}},
        ),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"email": {"type": "string"}}},
                    {"type": "object", "properties": {"email": {"type": "string", "minLength": 5}}},
                ]
            },
            [(("email",), "email")],
            {
                "oneOf": [
                    {"type": "object", "properties": {"email": {"type": "string", "format": "email"}}},
                    {"type": "object", "properties": {"email": {"type": "string", "minLength": 5, "format": "email"}}},
                ]
            },
        ),
    ],
    ids=[
        "string-property-format-injected",
        "existing-format-preserved",
        "non-string-property-skipped",
        "type-union-with-null-format-injected",
        "absent-property-not-synthesised",
        "bool-schema-passthrough",
        "non-object-root-passthrough",
        "oneof-applies-to-object-branch",
        "oneof-skips-boolean-branch",
        "nested-path-format-injected",
        "empty-path-observation-skipped",
        "non-string-step-skipped",
        "every-root-branch-gets-format",
    ],
)
def test_format_adjustment_applies_correctly(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(FormatAdjustment(), input_schema, _build_format_observations(*items), case_factory)
        == expected
    )


def _build_numeric_bound_observations(
    *items: tuple[tuple[str | int, ...], float, BoundDirection, bool],
) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.NUMERIC_BOUND,
            raw_message=f"must be {direction.value} {bound}",
            payload=NumericBoundPayload(bound=bound, direction=direction, exclusive=exclusive),
        )
        for path, bound, direction, exclusive in items
    )


@pytest.fixture
def openapi_31_case_factory(openapi_31):
    def factory():
        return openapi_31["/users"]["GET"].Case(method="GET", media_type="application/json")

    return factory


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
def test_adjustments_reach_properties_behind_ref(ctx, version):
    address = {
        "type": "object",
        "properties": {
            "street": {"type": "string"},
            "zip": {"type": "string"},
            "code": {"type": "string"},
            "level": {"type": "integer"},
            "kind": {"type": "string"},
            "since": {"type": "string"},
        },
    }
    operation = ctx.openapi.load_operation(
        "POST /users",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/User"}),
        },
        version=version,
        components={
            "schemas": {
                "User": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "address": {"$ref": "#/components/schemas/Address"}},
                },
                "Address": address,
            }
        },
    )
    store = ErrorFeedbackStore()
    for path, kind, payload in [
        (("address", "street"), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=3, max=None)),
        (("address", "zip"), ObservationKind.MUST_NOT_BE_BLANK, None),
        (("address", "zip"), ObservationKind.FORMAT, FormatPayload(name="postal-code")),
        (("address", "code"), ObservationKind.PATTERN, PatternPayload(regex="^[A-Z]+$")),
        (
            ("address", "level"),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=1, direction=BoundDirection.MIN, exclusive=False),
        ),
        (("address", "kind"), ObservationKind.ENUM, EnumPayload(values=("home", "work"))),
        (("address", "since"), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="java.time.LocalDate")),
        (("address",), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None),
    ]:
        store.record(
            Observation(
                operation_label=operation.label,
                location=ParameterLocation.BODY,
                parameter_path=path,
                kind=kind,
                raw_message="invalid",
                payload=payload,
            )
        )
    schema = operation.body[0].optimized_schema
    adjusted = apply_adjustments(operation=operation, location=ParameterLocation.BODY, schema=schema, store=store)
    assert adjusted == {
        "$ref": "#/x-bundled/schema000001",
        "x-bundled": {
            "schema000001": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "address": {"$ref": "#/x-bundled/schema000002"}},
            },
            "schema000002": {
                "type": "object",
                "properties": {
                    "street": {"type": "string", "minLength": 3},
                    "zip": {"type": "string", "minLength": 1, "format": "postal-code"},
                    "code": {"type": "string", "pattern": "^[A-Z]+$"},
                    "level": {"type": "integer", "minimum": 1},
                    "kind": {"type": "string", "enum": ["home", "work"]},
                    "since": {"type": "string", "format": "date"},
                },
                "required": ["zip"],
                "additionalProperties": False,
            },
        },
    }


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {"score": {"type": "integer", "minimum": 0}}},
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 100.0, BoundDirection.MAX, True)],
            {
                "type": "object",
                "properties": {"score": {"type": "integer", "maximum": 100, "exclusiveMaximum": True}},
            },
        ),
        (
            {"type": "object", "properties": {"price": {"type": "number"}}},
            [(("price",), 0.5, BoundDirection.MIN, True)],
            {
                "type": "object",
                "properties": {"price": {"type": "number", "minimum": 0.5, "exclusiveMinimum": True}},
            },
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer", "minimum": -10}}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {
                "type": "object",
                "properties": {"score": {"type": "integer", "minimum": -10}},
            },
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer", "maximum": 999}}},
            [(("score",), 100.0, BoundDirection.MAX, True)],
            {
                "type": "object",
                "properties": {"score": {"type": "integer", "maximum": 999}},
            },
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 100.0, BoundDirection.MAX, False)],
            {"type": "object", "properties": {"score": {"type": "integer", "maximum": 100}}},
        ),
        (
            {"type": "object", "properties": {"name": {"type": "string"}}},
            [(("name",), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {"name": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"score": {"type": ["integer", "null"]}}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {
                "type": "object",
                "properties": {"score": {"type": ["integer", "null"], "minimum": 0}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {}},
        ),
        (True, [(("score",), 0.0, BoundDirection.MIN, False)], True),
        ({"type": "string"}, [(("score",), 0.0, BoundDirection.MIN, False)], {"type": "string"}),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"score": {"type": "integer"}}},
                    {"type": "string"},
                ]
            },
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"score": {"type": "integer", "minimum": 0}},
                    },
                    {"type": "string"},
                ]
            },
        ),
        (
            {"type": "object", "properties": {"x": {"type": "integer"}}},
            [((), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {"x": {"type": "integer"}}},
        ),
    ],
    ids=[
        "integer-min-inclusive",
        "integer-max-exclusive-draft4",
        "number-decimal-bound",
        "existing-min-not-overwritten",
        "existing-max-not-overwritten",
        "max-inclusive-draft4",
        "non-numeric-property-skipped",
        "type-union-with-null-applies",
        "absent-property-not-synthesised",
        "bool-schema-passthrough",
        "non-object-root-passthrough",
        "oneof-applies-to-object-branch",
        "empty-path-observation-skipped",
    ],
)
def test_numeric_bound_adjustment_applies_correctly_draft4(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(
            NumericBoundAdjustment(), input_schema, _build_numeric_bound_observations(*items), case_factory
        )
        == expected
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {"score": {"type": "integer", "minimum": 0}}},
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 0.0, BoundDirection.MIN, True)],
            {
                "type": "object",
                "properties": {"score": {"type": "integer", "exclusiveMinimum": 0}},
            },
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer"}}},
            [(("score",), 100.0, BoundDirection.MAX, True)],
            {
                "type": "object",
                "properties": {"score": {"type": "integer", "exclusiveMaximum": 100}},
            },
        ),
        (
            {"type": "object", "properties": {"price": {"type": "number"}}},
            [(("price",), 0.5, BoundDirection.MIN, True)],
            {
                "type": "object",
                "properties": {"price": {"type": "number", "exclusiveMinimum": 0.5}},
            },
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer", "exclusiveMinimum": 5}}},
            [(("score",), 0.0, BoundDirection.MIN, False)],
            {"type": "object", "properties": {"score": {"type": "integer", "exclusiveMinimum": 5}}},
        ),
        (
            {"type": "object", "properties": {"score": {"type": "integer", "exclusiveMaximum": 5}}},
            [(("score",), 100.0, BoundDirection.MAX, False)],
            {"type": "object", "properties": {"score": {"type": "integer", "exclusiveMaximum": 5}}},
        ),
        (
            {"type": "object", "properties": {"scores": {"type": "array", "items": {"type": "integer"}}}},
            [(("scores",), 0.0, BoundDirection.MIN, True)],
            {
                "type": "object",
                "properties": {"scores": {"type": "array", "items": {"type": "integer", "exclusiveMinimum": 0}}},
            },
        ),
    ],
    ids=[
        "integer-min-inclusive",
        "integer-min-exclusive-draft2020",
        "integer-max-exclusive-draft2020",
        "number-decimal-exclusive-draft2020",
        "existing-exclusive-min-not-overwritten",
        "existing-exclusive-max-not-overwritten",
        "array-items-exclusive-draft2020",
    ],
)
def test_numeric_bound_adjustment_applies_correctly_draft2020(input_schema, items, expected, openapi_31_case_factory):
    assert (
        _apply_body_adjustment(
            NumericBoundAdjustment(),
            input_schema,
            _build_numeric_bound_observations(*items),
            openapi_31_case_factory,
            draft="3.1",
        )
        == expected
    )


@pytest.mark.parametrize(
    ("declared_type", "bound", "expected"),
    [
        ("integer", 5.0, "5"),
        ("number", 5.0, "5.0"),
        (["integer", "number"], 5.0, "5.0"),
        ("integer", 5.5, "5.5"),
    ],
    ids=["integer-integral", "number", "integer-or-number", "integer-fractional"],
)
def test_numeric_bound_is_written_as_integer_only_for_integer_properties(case_factory, declared_type, bound, expected):
    # Coverage emits the bound itself, so `5.0` on an integer property would reach the server as a float.
    out = _apply_body_adjustment(
        NumericBoundAdjustment(),
        {"type": "object", "properties": {"score": {"type": declared_type}}},
        _build_numeric_bound_observations((("score",), bound, BoundDirection.MIN, False)),
        case_factory,
    )
    assert json.dumps(out["properties"]["score"]["minimum"]) == expected


def test_numeric_bound_adjustment_tightens_a_format_derived_bound(case_factory):
    # A server-reported bound is sharper than the `int32` width and must win over it.
    schema = {
        "type": "object",
        "properties": {"month": {"type": "integer", "format": "int32", "minimum": -(2**31), "maximum": 2**31 - 1}},
    }
    out = NumericBoundAdjustment().apply(
        operation=case_factory().operation,
        location=ParameterLocation.QUERY,
        schema=schema,
        observations=_build_numeric_bound_observations(
            (("month",), 1.0, BoundDirection.MIN, False),
            (("month",), 12.0, BoundDirection.MAX, False),
        ),
    )
    assert out["properties"]["month"]["minimum"] == 1
    assert out["properties"]["month"]["maximum"] == 12


def test_numeric_bound_adjustment_reaches_array_items(case_factory):
    # A repeated query parameter reports its bound under the field name; the bound applies to each element.
    schema = {"type": "object", "properties": {"month": {"type": "array", "items": {"type": "integer"}}}}
    out = NumericBoundAdjustment().apply(
        operation=case_factory().operation,
        location=ParameterLocation.QUERY,
        schema=schema,
        observations=_build_numeric_bound_observations(
            (("month",), 1.0, BoundDirection.MIN, False),
            (("month",), 12.0, BoundDirection.MAX, False),
        ),
    )
    assert out == {
        "type": "object",
        "properties": {"month": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 12}}},
    }


def _build_pattern_observations(*items: tuple[tuple[str | int, ...], str]) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.PATTERN,
            raw_message=f'must match "{regex}"',
            payload=PatternPayload(regex=regex),
        )
        for path, regex in items
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "[A-Z]{2,4}")],
            {
                "type": "object",
                "properties": {"code": {"type": "string", "pattern": "[A-Z]{2,4}"}},
            },
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string", "pattern": "[a-z]+"}}},
            [(("code",), "[A-Z]+")],
            {
                "type": "object",
                "properties": {"code": {"type": "string", "pattern": "[a-z]+"}},
            },
        ),
        (
            {"type": "object", "properties": {"age": {"type": "integer"}}},
            [(("age",), "[0-9]+")],
            {"type": "object", "properties": {"age": {"type": "integer"}}},
        ),
        (
            {"type": "object", "properties": {"code": {"type": ["string", "null"]}}},
            [(("code",), "[A-Z]+")],
            {
                "type": "object",
                "properties": {"code": {"type": ["string", "null"], "pattern": "[A-Z]+"}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("code",), "[A-Z]+")],
            {"type": "object", "properties": {}},
        ),
        (True, [(("code",), "[A-Z]+")], True),
        ({"type": "string"}, [(("code",), "[A-Z]+")], {"type": "string"}),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"code": {"type": "string"}}},
                    {"type": "string"},
                ]
            },
            [(("code",), "[A-Z]+")],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"code": {"type": "string", "pattern": "[A-Z]+"}},
                    },
                    {"type": "string"},
                ]
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"phone": {"type": "string"}},
                    }
                },
            },
            [(("contact", "phone"), "\\+?\\d{3,15}")],
            {
                "type": "object",
                "properties": {
                    "contact": {
                        "type": "object",
                        "properties": {"phone": {"type": "string", "pattern": "\\+?\\d{3,15}"}},
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "\\p{L}+")],
            {
                "type": "object",
                "properties": {"code": {"type": "string", "pattern": normalize_regex("\\p{L}+")}},
            },
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "\\A[A-Z]+\\Z")],
            {
                "type": "object",
                "properties": {"code": {"type": "string", "pattern": "^[A-Z]+$"}},
            },
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "\\A[a-z]+")],
            {"type": "object", "properties": {"code": {"type": "string", "pattern": "^[a-z]+"}}},
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "[a-z]+\\Z")],
            {"type": "object", "properties": {"code": {"type": "string", "pattern": "[a-z]+$"}}},
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [(("code",), "[A-Z(unbalanced")],
            {"type": "object", "properties": {"code": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"code": {"type": "string"}}},
            [((), "[A-Z]+")],
            {"type": "object", "properties": {"code": {"type": "string"}}},
        ),
    ],
    ids=[
        "string-property-pattern-injected",
        "existing-pattern-preserved",
        "non-string-property-skipped",
        "type-union-with-null-pattern-injected",
        "absent-property-not-synthesised",
        "bool-schema-passthrough",
        "non-object-root-passthrough",
        "oneof-applies-to-object-branch",
        "nested-path-pattern-injected",
        "pcre-unicode-property-translated",
        "python-anchors-translated-to-ecma",
        "python-start-anchor-translated",
        "python-end-anchor-translated",
        "invalid-untranslatable-pattern-skipped",
        "empty-path-observation-skipped",
    ],
)
def test_pattern_adjustment_applies_correctly(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(PatternAdjustment(), input_schema, _build_pattern_observations(*items), case_factory)
        == expected
    )


def _build_type_mismatch_observations(
    *items: tuple[tuple[str | int, ...], str],
) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.TYPE_MISMATCH,
            raw_message=f'Cannot deserialize value of type `{type_name}` from String "..."',
            payload=TypeMismatchPayload(type_name=type_name),
        )
        for path, type_name in items
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"hire_date": {"type": "string"}}},
            [(("hire_date",), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {"hire_date": {"type": "string", "format": "date"}},
            },
        ),
        (
            {"type": "object", "properties": {"started_at": {"type": "string"}}},
            [(("started_at",), "java.time.LocalDateTime")],
            {
                "type": "object",
                "properties": {"started_at": {"type": "string", "pattern": LOCAL_DATE_TIME_PATTERN}},
            },
        ),
        (
            {"type": "object", "properties": {"started_at": {"type": "string", "format": "date-time"}}},
            [(("started_at",), "java.time.LocalDateTime")],
            {
                "type": "object",
                "properties": {"started_at": {"type": "string", "pattern": LOCAL_DATE_TIME_PATTERN}},
            },
        ),
        (
            {"type": "object", "properties": {"started_at": {"type": "string", "pattern": "^2026"}}},
            [(("started_at",), "java.time.LocalDateTime")],
            {"type": "object", "properties": {"started_at": {"type": "string", "pattern": "^2026"}}},
        ),
        (
            {"type": "object", "properties": {"created_at": {"type": "string"}}},
            [(("created_at",), "java.time.Instant")],
            {
                "type": "object",
                "properties": {"created_at": {"type": "string", "format": "date-time"}},
            },
        ),
        (
            {"type": "object", "properties": {"token": {"type": "string"}}},
            [(("token",), "java.util.UUID")],
            {
                "type": "object",
                "properties": {"token": {"type": "string", "format": "uuid"}},
            },
        ),
        (
            {"type": "object", "properties": {"website": {"type": "string"}}},
            [(("website",), "java.net.URL")],
            {
                "type": "object",
                "properties": {"website": {"type": "string", "format": "uri"}},
            },
        ),
        (
            {"type": "object", "properties": {"hire_date": {"type": "string", "format": "date"}}},
            [(("hire_date",), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {"hire_date": {"type": "string", "format": "date"}},
            },
        ),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}},
            [(("x",), "com.example.Custom")],
            {"type": "object", "properties": {"x": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"x": {"type": "integer"}}},
            [(("x",), "java.time.LocalDate")],
            {"type": "object", "properties": {"x": {"type": "integer"}}},
        ),
        (
            {"type": "object", "properties": {"hire_date": {"type": ["string", "null"]}}},
            [(("hire_date",), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {"hire_date": {"type": ["string", "null"], "format": "date"}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("hire_date",), "java.time.LocalDate")],
            {"type": "object", "properties": {}},
        ),
        (True, [(("hire_date",), "java.time.LocalDate")], True),
        ({"type": "string"}, [(("hire_date",), "java.time.LocalDate")], {"type": "string"}),
        (
            {
                "type": "object",
                "properties": {
                    "owner": {
                        "type": "object",
                        "properties": {"hire_date": {"type": "string"}},
                    }
                },
            },
            [(("owner", "hire_date"), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {
                    "owner": {
                        "type": "object",
                        "properties": {"hire_date": {"type": "string", "format": "date"}},
                    }
                },
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "addresses": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"created_on": {"type": "string"}},
                        },
                    }
                },
            },
            [(("addresses", 0, "created_on"), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {
                    "addresses": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"created_on": {"type": "string", "format": "date"}},
                        },
                    }
                },
            },
        ),
        (
            {
                "type": "object",
                "properties": {"addresses": {"type": "array"}},
            },
            [(("addresses", 0, "created_on"), "java.time.LocalDate")],
            {
                "type": "object",
                "properties": {"addresses": {"type": "array"}},
            },
        ),
        (
            {"type": "object", "properties": {"age": {"type": "string"}}},
            [(("age",), "integer")],
            {"type": "object", "properties": {"age": {"type": "integer"}}},
        ),
        (
            {"type": "object", "properties": {"age": {"type": "integer"}}},
            [(("age",), "integer")],
            {"type": "object", "properties": {"age": {"type": "integer"}}},
        ),
        (
            {
                "type": "object",
                "properties": {"age": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
            },
            [(("age",), "integer")],
            {
                "type": "object",
                "properties": {"age": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
            },
        ),
        (
            {
                "type": "object",
                "properties": {"age": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
            },
            [(("age",), "integer")],
            {
                "type": "object",
                "properties": {"age": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
            },
        ),
        (
            {"type": "object", "properties": {"age": {"allOf": [{"type": "string"}]}}},
            [(("age",), "integer")],
            {"type": "object", "properties": {"age": {"allOf": [{"type": "string"}]}}},
        ),
        (
            {
                "type": "object",
                "properties": {"age": {"type": ["string", "integer"]}},
            },
            [(("age",), "integer")],
            {
                "type": "object",
                "properties": {"age": {"type": ["string", "integer"]}},
            },
        ),
        (
            {"type": "object", "properties": {"x": {"type": "string"}}},
            [(("x",), "boolean")],
            {"type": "object", "properties": {"x": {"type": "boolean"}}},
        ),
        (
            # Rewriting `type` to a scalar would orphan `properties`, so skip.
            {
                "type": "object",
                "properties": {"profile": {"type": "object", "properties": {"name": {"type": "string"}}}},
            },
            [(("profile",), "integer")],
            {
                "type": "object",
                "properties": {"profile": {"type": "object", "properties": {"name": {"type": "string"}}}},
            },
        ),
        (
            # Rewriting `type` to a scalar would orphan `items`, so skip.
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
            },
            [(("tags",), "integer")],
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
            },
        ),
    ],
    ids=[
        "localdate-to-date",
        "localdatetime-to-zoneless-pattern",
        "localdatetime-replaces-date-time",
        "localdatetime-keeps-existing-pattern",
        "instant-to-date-time",
        "uuid-to-uuid",
        "url-to-uri",
        "existing-format-preserved",
        "unmapped-type-passthrough",
        "non-string-property-skipped",
        "type-union-with-null-applies",
        "absent-property-not-synthesised",
        "bool-schema-passthrough",
        "non-object-root-passthrough",
        "nested-path-applies-format",
        "array-element-applies-format-via-items",
        "array-without-items-passes-through",
        "drf-token-rewrites-scalar-type",
        "drf-token-noop-when-matching",
        "composed-anyOf-skip",
        "composed-oneOf-skip",
        "composed-allOf-skip",
        "type-list-skip",
        "drf-token-boolean",
        "drf-token-skipped-when-existing-type-is-object",
        "drf-token-skipped-when-existing-type-is-array",
    ],
)
def test_type_mismatch_adjustment_applies_correctly(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(
            TypeMismatchAdjustment(), input_schema, _build_type_mismatch_observations(*items), case_factory
        )
        == expected
    )


def _build_date_time_shape_observation(shape: DateTimeShape) -> Observation:
    return Observation(
        operation_label="POST /api/users",
        location=ParameterLocation.BODY,
        parameter_path=("started_at",),
        kind=ObservationKind.DATE_TIME_SHAPE,
        raw_message="",
        payload=DateTimeShapePayload(shape=shape),
    )


@pytest.mark.parametrize(
    "shape, expected",
    [
        (DateTimeShape.DATE, {"format": "date"}),
        (DateTimeShape.ZONELESS, {"pattern": LOCAL_DATE_TIME_PATTERN}),
        (DateTimeShape.ZONELESS_SPACED, {"pattern": SPACED_LOCAL_DATE_TIME_PATTERN}),
        (DateTimeShape.DAY_FIRST_DATE, {"pattern": DAY_FIRST_DATE_PATTERN}),
        (DateTimeShape.DAY_FIRST_DATE_TIME, {"pattern": DAY_FIRST_DATE_TIME_PATTERN}),
    ],
    ids=["date", "zoneless", "spaced", "day-first", "day-first-with-time"],
)
@pytest.mark.parametrize(
    "declared, replaced_for",
    [
        ({}, set(DateTimeShape)),
        ({"format": "date-time"}, set(DateTimeShape)),
        # Written for a `LocalDateTime` before the server revealed more.
        ({"pattern": LOCAL_DATE_TIME_PATTERN}, set(DateTimeShape)),
        # Other shapes still allow an ISO date.
        ({"format": "date"}, {DateTimeShape.DAY_FIRST_DATE}),
        ({"format": "email"}, set()),
        ({"pattern": "^2026"}, set()),
        ({"type": "integer"}, set()),
    ],
    ids=["undeclared", "date-time", "default-pattern", "date", "other-format", "own-pattern", "not-a-string"],
)
def test_date_time_shape_adjustment(shape, expected, declared, replaced_for, case_factory):
    observation = _build_date_time_shape_observation(shape)
    schema = {"type": "object", "properties": {"started_at": {"type": "string", **declared}}}
    result = _apply_body_adjustment(DateTimeShapeAdjustment(), schema, (observation,), case_factory)
    assert result["properties"]["started_at"] == {"type": "string", **(expected if shape in replaced_for else declared)}


@pytest.mark.parametrize("schema", [True, {"type": "string"}], ids=["boolean", "not-an-object"])
def test_date_time_shape_adjustment_without_properties(schema, case_factory):
    observation = _build_date_time_shape_observation(DateTimeShape.DATE)
    assert _apply_body_adjustment(DateTimeShapeAdjustment(), schema, (observation,), case_factory) == schema


def _build_enum_observations(*items: tuple[tuple[str | int, ...], tuple[str, ...]]) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.ENUM,
            raw_message=f"not one of the values accepted for Enum class: [{', '.join(values)}]",
            payload=EnumPayload(values=values),
        )
        for path, values in items
    )


@pytest.mark.parametrize(
    "input_schema, items, expected",
    [
        (
            {"type": "object", "properties": {"role": {"type": "string"}}},
            [(("role",), ("USER", "ADMIN"))],
            {
                "type": "object",
                "properties": {"role": {"type": "string", "enum": ["USER", "ADMIN"]}},
            },
        ),
        (
            {
                "type": "object",
                "properties": {"role": {"type": "string", "enum": ["GUEST"]}},
            },
            [(("role",), ("USER", "ADMIN"))],
            {
                "type": "object",
                "properties": {"role": {"type": "string", "enum": ["GUEST"]}},
            },
        ),
        (
            {"type": "object", "properties": {"role": {"type": "integer"}}},
            [(("role",), ("USER", "ADMIN"))],
            {"type": "object", "properties": {"role": {"type": "integer"}}},
        ),
        (
            {"type": "object", "properties": {"role": {"type": ["string", "null"]}}},
            [(("role",), ("USER", "ADMIN"))],
            {
                "type": "object",
                "properties": {"role": {"type": ["string", "null"], "enum": ["USER", "ADMIN"]}},
            },
        ),
        (
            {"type": "object", "properties": {}},
            [(("role",), ("USER", "ADMIN"))],
            {"type": "object", "properties": {}},
        ),
        (True, [(("role",), ("USER", "ADMIN"))], True),
        ({"type": "string"}, [(("role",), ("USER", "ADMIN"))], {"type": "string"}),
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"role": {"type": "string"}}},
                    {"type": "string"},
                ]
            },
            [(("role",), ("USER", "ADMIN"))],
            {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {"role": {"type": "string", "enum": ["USER", "ADMIN"]}},
                    },
                    {"type": "string"},
                ]
            },
        ),
        (
            {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "object",
                        "properties": {"status": {"type": "string"}},
                    }
                },
            },
            [(("account", "status"), ("ACTIVE", "ARCHIVED"))],
            {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "object",
                        "properties": {"status": {"type": "string", "enum": ["ACTIVE", "ARCHIVED"]}},
                    }
                },
            },
        ),
        (
            {"type": "object", "properties": {"role": {"type": "string"}}},
            [((), ("USER",))],
            {"type": "object", "properties": {"role": {"type": "string"}}},
        ),
        (
            {"type": "object", "properties": {"role": {"anyOf": [{"type": "string"}, {"type": "null"}]}}},
            [(("role",), ("USER", "ADMIN"))],
            {
                "type": "object",
                "properties": {"role": {"anyOf": [{"type": "string"}, {"type": "null"}], "enum": ["USER", "ADMIN"]}},
            },
        ),
        (
            {
                "type": "object",
                "properties": {"role": {"allOf": [{"$ref": "#/x-bundled/schema1"}]}},
                BUNDLE_STORAGE_KEY: {"schema1": {"type": "object"}},
            },
            [(("role",), ("USER", "ADMIN"))],
            {
                "type": "object",
                "properties": {"role": {"allOf": [{"$ref": "#/x-bundled/schema1"}]}},
                BUNDLE_STORAGE_KEY: {"schema1": {"type": "object"}},
            },
        ),
    ],
    ids=[
        "string-property-enum-injected",
        "existing-enum-preserved",
        "non-string-property-skipped",
        "type-union-with-null-enum-injected",
        "absent-property-not-synthesised",
        "bool-schema-passthrough",
        "non-object-root-passthrough",
        "oneof-applies-to-object-branch",
        "nested-path-enum-injected",
        "empty-path-observation-skipped",
        "nullable-string-branches-enum-injected",
        "referenced-object-branch-skipped",
    ],
)
def test_enum_adjustment_applies_correctly(input_schema, items, expected, case_factory):
    assert (
        _apply_body_adjustment(EnumAdjustment(), input_schema, _build_enum_observations(*items), case_factory)
        == expected
    )


def test_apply_adjustments_does_not_mutate_caller_schema(case_factory):
    # Callers cache the input schema, so the dispatcher must clone before mutating.
    original = {
        "type": "object",
        "properties": {"username": {"type": "string"}},
    }
    snapshot = json.loads(json.dumps(original))

    case = case_factory()
    store = ErrorFeedbackStore()
    blank_observation = Observation(
        operation_label=case.operation.label,
        location=ParameterLocation.BODY,
        parameter_path=("username",),
        kind=ObservationKind.MUST_NOT_BE_BLANK,
        raw_message="must not be blank",
    )
    size_observation = Observation(
        operation_label=case.operation.label,
        location=ParameterLocation.BODY,
        parameter_path=("username",),
        kind=ObservationKind.SIZE_BOUND,
        raw_message="size must be between 3 and 8",
        payload=SizeBoundPayload(min=3, max=8),
    )
    for o in (blank_observation, blank_observation, size_observation, size_observation):
        store.record(o)

    out = apply_adjustments(
        operation=case.operation,
        location=ParameterLocation.BODY,
        schema=original,
        store=store,
    )
    _assert_valid_schema_object(original, out)
    assert original == snapshot
    assert out is not original
    assert out["properties"]["username"] == {"type": "string", "minLength": 3, "maxLength": 8}
    assert out["required"] == ["username"]


def test_apply_adjustments_bounds_an_untyped_property(case_factory):
    case = case_factory()
    store = ErrorFeedbackStore()
    for kind, payload in (
        (ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="integer")),
        (ObservationKind.NUMERIC_BOUND, NumericBoundPayload(bound=1.0, direction=BoundDirection.MIN, exclusive=False)),
        (ObservationKind.NUMERIC_BOUND, NumericBoundPayload(bound=5.0, direction=BoundDirection.MAX, exclusive=False)),
    ):
        store.record(
            Observation(
                operation_label=case.operation.label,
                location=ParameterLocation.BODY,
                parameter_path=("priority",),
                kind=kind,
                raw_message="Invalid value specified for `priority`",
                payload=payload,
            )
        )
    schema = {"type": "object", "properties": {"priority": {}}}
    out = apply_adjustments(operation=case.operation, location=ParameterLocation.BODY, schema=schema, store=store)
    _assert_valid_schema_object(schema, out)
    assert out == {"type": "object", "properties": {"priority": {"type": "integer", "minimum": 1, "maximum": 5}}}


@pytest.mark.parametrize(
    "input_schema, path, expected",
    [
        pytest.param(
            {"type": "object", "properties": {"a": {}}},
            (),
            {"type": "object", "properties": {"a": {}}, "additionalProperties": False},
            id="top-level-object",
        ),
        pytest.param(
            {"oneOf": [{"type": "object", "properties": {"a": {}}}, {"type": "object", "properties": {"b": {}}}]},
            (),
            {
                "oneOf": [
                    {"type": "object", "properties": {"a": {}}, "additionalProperties": False},
                    {"type": "object", "properties": {"b": {}}, "additionalProperties": False},
                ]
            },
            id="oneof-branches",
        ),
        # Closing each `allOf` branch would forbid the properties the other branches declare.
        pytest.param(
            {
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}, "required": ["b"]},
                ]
            },
            (),
            {
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}, "required": ["b"]},
                ]
            },
            id="allof-branches-untouched",
        ),
        pytest.param(
            {
                "type": "object",
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}},
                ],
            },
            (),
            {
                "type": "object",
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}},
                ],
                "properties": {"a": {}, "b": {}},
                "additionalProperties": False,
            },
            id="allof-root-keeps-branch-properties",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"c": {"type": "integer"}},
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}},
                ],
            },
            (),
            {
                "type": "object",
                "properties": {"c": {"type": "integer"}, "a": {}, "b": {}},
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "required": ["a"]},
                    {"type": "object", "properties": {"b": {}}},
                ],
                "additionalProperties": False,
            },
            id="allof-root-with-own-properties",
        ),
        pytest.param(
            {"type": "object", "allOf": [True, {"type": "object", "properties": {"b": {}}}]},
            (),
            {
                "type": "object",
                "allOf": [True, {"type": "object", "properties": {"b": {}}}],
                "properties": {"b": {}},
                "additionalProperties": False,
            },
            id="allof-boolean-branch",
        ),
        pytest.param(
            {"type": "object", "properties": [], "allOf": [{"type": "object", "properties": {"b": {}}}]},
            (),
            {
                "type": "object",
                "properties": [],
                "allOf": [{"type": "object", "properties": {"b": {}}}],
                "additionalProperties": False,
            },
            id="allof-root-with-non-object-properties",
        ),
        pytest.param(
            {"type": "object", "allOf": [{"type": "object", "properties": {"a": {}}}, {"required": ["a"]}]},
            (),
            {
                "type": "object",
                "properties": {"a": {}},
                "allOf": [{"type": "object", "properties": {"a": {}}}, {"required": ["a"]}],
                "additionalProperties": False,
            },
            id="allof-branch-without-properties",
        ),
        pytest.param(
            {"type": "object", "properties": {"address": {"type": "object", "properties": {"city": {}}}}},
            ("address",),
            {
                "type": "object",
                "properties": {
                    "address": {"type": "object", "properties": {"city": {}}, "additionalProperties": False}
                },
            },
            id="nested-object",
        ),
        pytest.param(
            {**_NAMED, "properties": {"item": {**_NAMED, **_COUNT}}, BUNDLE_STORAGE_KEY: _NAME},
            ("item",),
            {
                **_NAMED,
                "properties": {
                    "item": {
                        **_NAMED,
                        "properties": {"count": {"type": "integer"}, "name": {}},
                        "additionalProperties": False,
                    }
                },
                BUNDLE_STORAGE_KEY: _NAME,
            },
            id="properties-next-to-reference",
        ),
        pytest.param(
            {"type": "integer"},
            (),
            {"type": "integer"},
            id="non-object-noop",
        ),
    ],
)
def test_additional_properties_adjustment_forbids_extras(input_schema, path, expected, case_factory):
    assert (
        _apply_body_adjustment(
            AdditionalPropertiesAdjustment(),
            input_schema,
            (
                Observation(
                    operation_label="POST /api/users",
                    location=ParameterLocation.BODY,
                    parameter_path=path,
                    kind=ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES,
                    raw_message="Extra inputs are not permitted",
                ),
            ),
            case_factory,
        )
        == expected
    )


@pytest.mark.parametrize(
    "schemas",
    [
        {
            "Pet": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            "Dog": {
                "type": "object",
                "allOf": [
                    {"$ref": "#/components/schemas/Pet"},
                    {"type": "object", "properties": {"bark": {"type": "boolean"}}},
                ],
            },
        },
        {
            "Pet": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "allOf": [{"$ref": "#/components/schemas/Dog"}],
            },
            "Dog": {
                "type": "object",
                "allOf": [
                    {"$ref": "#/components/schemas/Pet"},
                    {"type": "object", "properties": {"bark": {"type": "boolean"}}},
                ],
            },
        },
    ],
    ids=["ref", "cycle"],
)
def test_additional_properties_adjustment_preserves_allof_ref_properties(ctx, case_factory, response_factory, schemas):
    operation = ctx.openapi.load_operation(
        "POST /api/pets",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Dog"}),
        },
        components={"schemas": schemas},
    )
    store = ErrorFeedbackStore()
    record_400(
        store,
        operation=operation,
        case=case_factory(operation=operation, body={"name": "rex", "zzz": 1}),
        body={"message": 'JSON parse error: Unrecognized field "zzz" (class com.x.Dog), not marked as ignorable'},
        response_factory=response_factory,
    )
    adjusted = apply_adjustments(
        operation=operation,
        location=ParameterLocation.BODY,
        schema=operation.body[0].optimized_schema,
        store=store,
    )
    validator = jsonschema_rs.validator_for(adjusted)
    assert validator.is_valid({"name": "rex"})
    assert not validator.is_valid({"name": "rex", "zzz": 1})


@pytest.mark.parametrize(
    "input_schema, path, expected",
    [
        pytest.param(True, (), True, id="boolean-schema"),
        pytest.param(
            {"type": "object", "properties": {"a": {}}},
            ("missing",),
            {"type": "object", "properties": {"a": {}}},
            id="unknown-nested-property",
        ),
    ],
)
def test_additional_properties_adjustment_skips_unreachable_targets(input_schema, path, expected, case_factory):
    observation = Observation(
        operation_label="POST /api/users",
        location=ParameterLocation.BODY,
        parameter_path=path,
        kind=ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES,
        raw_message="Extra inputs are not permitted",
    )
    assert (
        _apply_body_adjustment(AdditionalPropertiesAdjustment(), input_schema, (observation,), case_factory) == expected
    )


def _build_unexpected_property_observations(*paths: tuple[str | int, ...]) -> tuple[Observation, ...]:
    return tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=p,
            kind=ObservationKind.UNEXPECTED_PROPERTY,
            raw_message="unrecognized field",
        )
        for p in paths
    )


@pytest.mark.parametrize(
    "input_schema, paths, expected",
    [
        # Empty `required` violates the Open API meta-schema and crashes Hypothesis draws.
        pytest.param(
            {"type": "object", "properties": {"shadow": {}, "ok": {}}, "required": ["shadow"]},
            [("shadow",)],
            {"type": "object", "properties": {"ok": {}}},
            id="properties-and-required-both-cleared",
        ),
        pytest.param(
            {"type": "object", "properties": {"shadow": {}}},
            [("shadow",)],
            {"type": "object", "properties": {}},
            id="properties-only-cleared-when-not-required",
        ),
        pytest.param(
            {"type": "object", "properties": {"ok": {}}, "required": ["shadow"]},
            [("shadow",)],
            {"type": "object", "properties": {"ok": {}}},
            id="required-only-cleared-when-absent-from-properties",
        ),
        pytest.param(
            {"type": "object", "properties": {"a": {}}, "required": ["b"]},
            [("shadow",)],
            {"type": "object", "properties": {"a": {}}, "required": ["b"]},
            id="absent-from-both-noop",
        ),
        pytest.param(
            {"required": ["shadow"]},
            [("shadow",)],
            {},
            id="properties-key-absent",
        ),
        pytest.param(
            {"properties": {"shadow": {}}},
            [("shadow",)],
            {"properties": {}},
            id="required-key-absent",
        ),
        pytest.param(
            True,
            [("shadow",)],
            True,
            id="bool-schema-passthrough",
        ),
        pytest.param(
            {"type": "integer"},
            [("shadow",)],
            {"type": "integer"},
            id="non-object-root-no-targets-passthrough",
        ),
        pytest.param(
            {"type": "object", "properties": {"shadow": {"properties": {"deep": {}}}}, "required": ["shadow"]},
            [("shadow", "deep")],
            {"type": "object", "properties": {}},
            id="only-first-segment-applied",
        ),
        pytest.param(
            {
                "oneOf": [
                    {"type": "object", "properties": {"shadow": {}}, "required": ["shadow"]},
                    {"type": "object", "properties": {"keep": {}}},
                ]
            },
            [("shadow",)],
            {
                "oneOf": [
                    {"type": "object", "properties": {}},
                    {"type": "object", "properties": {"keep": {}}},
                ]
            },
            id="oneof-branches-cascaded",
        ),
        pytest.param(
            {
                "anyOf": [
                    {"type": "object", "properties": {"shadow": {}}},
                    {"type": "object", "properties": {"shadow": {}}, "required": ["shadow"]},
                ]
            },
            [("shadow",)],
            {
                "anyOf": [
                    {"type": "object", "properties": {}},
                    {"type": "object", "properties": {}},
                ]
            },
            id="anyof-branches-cascaded",
        ),
        pytest.param(
            {
                "allOf": [
                    {"type": "object", "properties": {"shadow": {}}, "required": ["shadow"]},
                    {"type": "object", "properties": {"other": {}}},
                ]
            },
            [("shadow",)],
            {
                "allOf": [
                    {"type": "object", "properties": {}},
                    {"type": "object", "properties": {"other": {}}},
                ]
            },
            id="allof-branches-cascaded",
        ),
        pytest.param(
            {"type": "object", "properties": {"a": {}, "b": {}, "ok": {}}, "required": ["a", "b"]},
            [("a",), ("b",)],
            {"type": "object", "properties": {"ok": {}}},
            id="multiple-observations",
        ),
        pytest.param(
            {**_NAMED, **_COUNT, "required": ["name"], BUNDLE_STORAGE_KEY: _NAME},
            [("name",), ("count",)],
            {**_NAMED, "properties": {}, BUNDLE_STORAGE_KEY: {"Name": {"type": "object", "properties": {}}}},
            id="next-to-reference",
        ),
    ],
)
def test_unexpected_property_adjustment_applies_correctly(input_schema, paths, expected, case_factory):
    assert (
        _apply_body_adjustment(
            UnexpectedPropertyAdjustment(), input_schema, _build_unexpected_property_observations(*paths), case_factory
        )
        == expected
    )


@pytest.mark.parametrize(
    ("rejected", "expected_properties"),
    [
        ("extra", {"a": {"type": "string"}, "b": {"type": "integer"}}),
        ("b", {"a": {"type": "string"}}),
    ],
    ids=["undeclared", "declared"],
)
def test_jackson_unrecognized_field_closes_body(ctx, case_factory, response_factory, rejected, expected_properties):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                    "required": ["a"],
                }
            ),
        },
    )
    store = ErrorFeedbackStore()
    record_400(
        store,
        operation=operation,
        case=case_factory(operation=operation),
        body={
            "message": f'JSON parse error: Unrecognized field "{rejected}" (class com.x.Item), not marked as ignorable'
        },
        response_factory=response_factory,
    )
    schema = operation.body[0].optimized_schema
    adjusted = apply_adjustments(operation=operation, location=ParameterLocation.BODY, schema=schema, store=store)
    _assert_valid_schema_object(schema, adjusted)
    assert adjusted == {
        "type": "object",
        "properties": expected_properties,
        "required": ["a"],
        "additionalProperties": False,
    }


def _record_body_observation(store, operation, *, kind, parameter_path):
    for _ in range(MAX_ENTRIES_PER_BUCKET):
        store.record(
            Observation(
                operation_label=operation.label,
                location=ParameterLocation.BODY,
                parameter_path=parameter_path,
                kind=kind,
                raw_message="must not be blank",
            )
        )


@pytest.mark.parametrize(
    "kind, parameter_path, expected",
    [
        pytest.param(ObservationKind.MUST_NOT_BE_BLANK, (), True, id="empty-path-must-not-be-blank"),
        pytest.param(ObservationKind.MUST_NOT_BE_BLANK, ("email",), True, id="field-path-must-not-be-blank"),
        pytest.param(ObservationKind.MUST_NOT_BE_BLANK, ("user", "email"), True, id="nested-path-must-not-be-blank"),
        pytest.param(ObservationKind.UNEXPECTED_PROPERTY, (), False, id="empty-path-unexpected-property"),
    ],
)
def test_body_required_per_feedback_with_store(ctx, kind, parameter_path, expected):
    operation = ctx.openapi.load_operation("POST /api/users")
    store = ErrorFeedbackStore()
    _record_body_observation(store, operation, kind=kind, parameter_path=parameter_path)
    assert _body_required_per_feedback(operation, store) is expected


def test_body_required_per_feedback_returns_false_with_no_store(ctx):
    assert _body_required_per_feedback(ctx.openapi.load_operation("POST /api/users"), None) is False


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {
                "message": "JSON parse error: Numeric value (99999999999999999999) out of range of long "
                'through reference chain: Order["quantity"]'
            },
            {"type": "integer", "minimum": -(2**63), "maximum": 2**63 - 1},
        ),
        (
            {"errors": [{"field": "quantity", "defaultMessage": "must be less than or equal to 9007199254740993"}]},
            {"type": "integer", "maximum": 9007199254740993},
        ),
    ],
    ids=["jackson-long", "spring-max"],
)
def test_integer_bounds_above_float_precision_stay_exact(ctx, case_factory, response_factory, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /orders",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"quantity": {"type": "integer"}}}
            ),
        },
    )
    adjusted = _adjust_after_error(operation, case_factory, response_factory, body)
    assert adjusted["properties"]["quantity"] == expected


def _nested_body(*, name=None, address=None):
    return {
        "type": "object",
        "properties": {
            "address": address or {"type": "object", "properties": {"street": {"type": "string"}}},
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"name": name or {"type": "string"}}},
            },
        },
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"errors": [{"field": "items[0].name", "defaultMessage": "size must be between 3 and 10"}]},
            _nested_body(name={"type": "string", "minLength": 3, "maxLength": 10}),
        ),
        (
            {
                "message": "The given data was invalid.",
                "errors": {"items.0.name": ["The items.0.name field must be at least 3 characters."]},
            },
            _nested_body(name={"type": "string", "minLength": 3}),
        ),
        (
            {"items.0.name": ["is too short (minimum is 3 characters)"]},
            _nested_body(name={"type": "string", "minLength": 3}),
        ),
        (
            {"title": "Bad Request", "status": 400, "errors": {"Address.Street": ["The Street field is required."]}},
            _nested_body(
                address={
                    "type": "object",
                    "properties": {"street": {"type": "string", "minLength": 1}},
                    "required": ["street"],
                }
            ),
        ),
        (
            {
                "title": "Bad Request",
                "status": 400,
                "errors": {
                    "Items[0].Name": [
                        "The field Name must be a string with a minimum length of 3 and a maximum length of 10."
                    ]
                },
            },
            _nested_body(name={"type": "string", "minLength": 3, "maxLength": 10}),
        ),
        (
            {
                "message": "The given data was invalid.",
                "errors": {"items.0.name": ["The items.0.name field is required."]},
            },
            {
                "type": "object",
                "properties": {
                    "address": {"type": "object", "properties": {"street": {"type": "string"}}},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string", "minLength": 1}},
                            "required": ["name"],
                        },
                    },
                },
            },
        ),
    ],
    ids=["spring-index", "laravel-index", "rails-index", "aspnet-nested", "aspnet-index", "laravel-index-required"],
)
def test_framework_field_paths_reach_nested_properties(ctx, case_factory, response_factory, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body(_nested_body()),
        },
    )
    adjusted = _adjust_after_error(operation, case_factory, response_factory, body)
    _assert_valid_schema_object(operation.body[0].optimized_schema, adjusted)
    assert adjusted == expected


_TOKEN_TOO_SHORT = ["Ensure this field has at least 3 characters."]
_TOKEN_BLANK = ["This field may not be blank."]
_OPEN_TOKEN_BODY = {"type": "object", "properties": {"token": {"type": "string"}}}
_CLOSED_ADDRESS_IN_ALL_OF_BODY = {
    "type": "object",
    "allOf": [{"type": "object", "properties": {"address": _CLOSED_TOKEN_BODY}, "required": ["address"]}],
}
_OPEN_ID_NAME_BODY = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
_OWNER_ID_REQUIRED_BODY = {
    "type": "object",
    "properties": {
        **_OPEN_ID_NAME_BODY["properties"],
        "owner": {"type": "object", "properties": {"id": {"type": "string", "minLength": 1}}, "required": ["id"]},
    },
}
_SENT_TOKEN = {"token": "ab"}
_SENT_ADDRESS = {"address": {"token": "ab"}}
_SENT_OWNER = {"id": "x", "owner": {"id": "y"}}
_SENT_ID_NAME = {"id": "x", "name": "y"}
# Constraint code of a violation list entry for a blank value.
_NOT_BLANK_CODE = "c1051bb4-d103-4f74-8988-acbcafc7fdc3"


@pytest.mark.parametrize(
    ("schema", "sent", "body", "expected"),
    [
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"error": "validation_failed", "details": {"token": _TOKEN_BLANK}},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 1}}, "required": ["token"]},
        ),
        (
            _OPEN_TOKEN_BODY,
            _SENT_TOKEN,
            {"error": "validation_failed", "details": {"token": _TOKEN_BLANK}},
            {**_OPEN_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 1}}, "required": ["token"]},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"error": "validation_failed", "details": {"token": _TOKEN_TOO_SHORT}},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 3}}},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"errors": {"token": _TOKEN_TOO_SHORT}},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 3}}},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"data": {"token": _TOKEN_TOO_SHORT}},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 3}}},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"error": {"code": "invalid", "details": {"token": _TOKEN_TOO_SHORT}}},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 3}}},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"status": "error", "errors": [{"token": _TOKEN_TOO_SHORT}]},
            {**_CLOSED_TOKEN_BODY, "properties": {"token": {"type": "string", "minLength": 3}}},
        ),
        (
            _CLOSED_TOKEN_BODY,
            _SENT_TOKEN,
            {"error": "validation_failed", "details": {"code": ["This field is required."]}},
            _CLOSED_TOKEN_BODY,
        ),
        (
            _CLOSED_ADDRESS_IN_ALL_OF_BODY,
            _SENT_ADDRESS,
            {"error": "validation_failed", "details": {"address": {"email": ["This field is required."]}}},
            _CLOSED_ADDRESS_IN_ALL_OF_BODY,
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_OWNER,
            {"owner": {"id": ["A valid integer is required."]}},
            _OPEN_ID_NAME_BODY,
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_OWNER,
            {"owner": {"name": ["This field is required."]}},
            {
                "type": "object",
                "properties": {
                    **_OPEN_ID_NAME_BODY["properties"],
                    "owner": {
                        "type": "object",
                        "properties": {"name": {"type": "string", "minLength": 1}},
                        "required": ["name"],
                    },
                },
            },
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_ID_NAME,
            {"message": "The owner.id field is required.", "errors": {"owner.id": ["The owner.id field is required."]}},
            _OWNER_ID_REQUIRED_BODY,
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_ID_NAME,
            {"errors": [{"field": "owner.id", "defaultMessage": "must not be blank"}]},
            _OWNER_ID_REQUIRED_BODY,
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_ID_NAME,
            {"owner.id": ["can't be blank"]},
            _OWNER_ID_REQUIRED_BODY,
        ),
        (
            _OPEN_ID_NAME_BODY,
            _SENT_ID_NAME,
            [{"propertyPath": "owner.id", "message": "This value should not be blank.", "code": _NOT_BLANK_CODE}],
            _OWNER_ID_REQUIRED_BODY,
        ),
    ],
    ids=[
        "details-required-closed",
        "details-required-open",
        "details-min-length",
        "errors",
        "data",
        "two-levels",
        "list-of-errors",
        "undeclared-field-in-closed-body",
        "undeclared-field-in-closed-nested-object-of-all-of-branch",
        "sent-key-is-no-envelope-for-type",
        "sent-key-is-no-envelope-for-required",
        "dotted-field-name-in-errors-map",
        "dotted-field-name-in-errors-list",
        "dotted-field-name-as-key",
        "dotted-property-path-in-violations",
    ],
)
def test_envelope_wrapped_field_errors_reach_declared_properties(ctx, response_factory, schema, sent, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /redeem",
        {
            "requestBody": ctx.openapi.request_body(schema),
        },
    )
    response = Response.from_any(response_factory.requests(content=json.dumps(body).encode(), status_code=400))
    store = ErrorFeedbackStore()
    record_response(store=store, operation=operation, case=operation.Case(body=sent), response=response)
    body_schema = operation.body[0].optimized_schema
    adjusted = apply_adjustments(operation=operation, location=ParameterLocation.BODY, schema=body_schema, store=store)
    _assert_valid_schema_object(body_schema, adjusted)
    assert adjusted == expected


def _object_of_kind(kind):
    return {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": [kind]}, "name": {"type": "string"}},
        "required": ["kind"],
    }


def _adjust_after_short_data_name(ctx, case_factory, response_factory, data, schemas):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body({"type": "object", "properties": {"data": data}}),
        },
        components={"schemas": schemas},
    )
    body = {
        "message": "The given data was invalid.",
        "errors": {"data.name": ["The data.name field must be at least 3 characters."]},
    }
    return _adjust_after_error(operation, case_factory, response_factory, body)


@pytest.mark.parametrize(
    "data",
    [
        {"allOf": [{"$ref": "#/components/schemas/A"}, {"type": "object", "properties": {"name": {"type": "string"}}}]},
        {"oneOf": [_object_of_kind("a"), _object_of_kind("b")]},
        {"anyOf": [_object_of_kind("a"), _object_of_kind("b")]},
        {"oneOf": [{"$ref": "#/components/schemas/A"}, {"$ref": "#/components/schemas/B"}]},
        {"oneOf": [{"allOf": [{"$ref": "#/components/schemas/A"}]}, {"anyOf": [{"$ref": "#/components/schemas/B"}]}]},
    ],
    ids=["all-of", "one-of", "any-of", "one-of-refs", "nested-composition"],
)
def test_framework_field_paths_reach_every_composition_branch(ctx, case_factory, response_factory, data):
    adjusted = _adjust_after_short_data_name(
        ctx, case_factory, response_factory, data, {"A": _object_of_kind("a"), "B": _object_of_kind("b")}
    )
    validator = make_validator(adjusted, jsonschema_rs.Draft4Validator)
    kinds = ["a"] if "allOf" in data else ["a", "b"]
    assert [validator.is_valid({"data": {"kind": kind, "name": "ab"}}) for kind in kinds] == [False] * len(kinds)
    assert [validator.is_valid({"data": {"kind": kind, "name": "abc"}}) for kind in kinds] == [True] * len(kinds)


def test_framework_field_paths_through_self_referencing_composition(ctx, case_factory, response_factory):
    node = {"anyOf": [_object_of_kind("a"), {"$ref": "#/components/schemas/Node"}, _object_of_kind("b")]}
    adjusted = _adjust_after_short_data_name(
        ctx, case_factory, response_factory, {"$ref": "#/components/schemas/Node"}, {"Node": node}
    )
    resolved = resolve_bundled_ref(adjusted["properties"]["data"], adjusted[BUNDLE_STORAGE_KEY])
    assert [branch["properties"]["name"] for branch in resolved["anyOf"] if "properties" in branch] == [
        {"type": "string", "minLength": 3},
        {"type": "string", "minLength": 3},
    ]
