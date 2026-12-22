from __future__ import annotations

import pytest

from schemathesis.core.error_feedback import (
    Observation,
    ObservationKind,
    PatternPayload,
    SizeBoundPayload,
)
from schemathesis.core.error_feedback.parsers.confluent import ConfluentParser
from schemathesis.core.parameters import ParameterLocation

# Envelopes captured from a live cp-kafka-rest, plus older wordings so both arms of each regex stay covered.
_CONFLUENT_P4_ALTER_OPERATION = {
    "error_code": 400,
    "message": (
        'Cannot coerce empty String ("") to `AlterOperation` value '
        "(but could if coercion was enabled using `CoercionConfig`)"
    ),
}


_CONFLUENT_P4_PERMISSION = {
    "error_code": 400,
    "message": (
        'Cannot coerce empty String ("") to `Permission` value '
        "(but could if coercion was enabled using `CoercionConfig`)"
    ),
}


_CONFLUENT_P4_PATTERN_TYPE = {
    "error_code": 400,
    "message": (
        'Cannot coerce empty String ("") to `PatternType` value '
        "(but could if coercion was enabled using `CoercionConfig`)"
    ),
}


_CONFLUENT_P5_NULL_INPUT = {
    "error_code": 42206,
    "message": "Payload error. Null input provided. Data is required.",
}


_CONFLUENT_P5_EMPTY_INPUT = {
    "error_code": 42206,
    "message": "Payload error. Empty input provided. Data is required.",
}


_CONFLUENT_P5_EMPTY_BATCH = {
    "error_code": 42208,
    "message": "Empty batch.",
}


_CONFLUENT_P5_BATCH_ENTRY = {
    "error_code": 42208,
    "message": "Batch entry identifier is not a valid string.",
}


_CONFLUENT_P6_RESOURCE_TYPE_ANY = {
    "error_code": 400,
    "message": "resource_type cannot be ANY",
}


_CONFLUENT_P6_PATTERN_TYPE_ANY = {
    "error_code": 400,
    "message": "pattern_type cannot be ANY",
}


_CONFLUENT_P7_TOPIC_NAME_OLD = {
    "error_code": 40002,
    "message": (
        "Topic name is invalid: '[Å󠱑Q' contains one or more characters other than ASCII alphanumerics, '.', '_' and '-'"
    ),
}


_CONFLUENT_P7_TOPIC_NAME_NEW = {
    "error_code": 42206,
    "message": "Payload error. Invalid topic name.",
}


_CONFLUENT_ACCEPTED_BODIES = [
    pytest.param(_CONFLUENT_P4_ALTER_OPERATION, id="p4-alter-operation"),
    pytest.param(_CONFLUENT_P4_PERMISSION, id="p4-permission"),
    pytest.param(_CONFLUENT_P4_PATTERN_TYPE, id="p4-pattern-type"),
    pytest.param(_CONFLUENT_P5_NULL_INPUT, id="p5-null-input"),
    pytest.param(_CONFLUENT_P5_EMPTY_INPUT, id="p5-empty-input"),
    pytest.param(_CONFLUENT_P5_EMPTY_BATCH, id="p5-empty-batch"),
    pytest.param(_CONFLUENT_P5_BATCH_ENTRY, id="p5-batch-entry"),
    pytest.param(_CONFLUENT_P6_RESOURCE_TYPE_ANY, id="p6-resource-type-any"),
    pytest.param(_CONFLUENT_P6_PATTERN_TYPE_ANY, id="p6-pattern-type-any"),
    pytest.param(_CONFLUENT_P7_TOPIC_NAME_OLD, id="p7-topic-name-old"),
    pytest.param(_CONFLUENT_P7_TOPIC_NAME_NEW, id="p7-topic-name-new"),
]


@pytest.mark.parametrize("body", _CONFLUENT_ACCEPTED_BODIES)
def test_confluent_parser_can_parse_recognises_envelope(body):
    assert ConfluentParser().can_parse(body=body) is True


@pytest.mark.parametrize(
    "body",
    [
        {},
        None,
        "",
        [],
        {"error_code": 200, "message": "ok"},
        {"error_code": 500, "message": "Internal Server Error"},
        {"error_code": 50000, "message": "Internal Server Error"},
        {"error_code": "400", "message": "Cannot coerce empty String"},
        {"error_code": 400, "message": None},
        {"error_code": 400, "message": "the rest proxy is on fire"},
        {"error_code": True, "message": "bool error_code"},
        {"message": "no error_code"},
        {"error_code": 400},
        {"detail": "Spring style"},
        [{"propertyPath": "email", "code": "abc"}],
    ],
    ids=[
        "empty-dict",
        "none",
        "empty-string",
        "empty-list",
        "code-200",
        "code-500",
        "code-50000",
        "stringy-code",
        "non-string-message",
        "unrecognised-message",
        "boolean-error-code",
        "missing-error-code",
        "missing-message",
        "spring-shape",
        "symfony-shape",
    ],
)
def test_confluent_parser_can_parse_rejects_non_confluent_bodies(body):
    assert ConfluentParser().can_parse(body=body) is False


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [(400, True), (499, True), (500, False), (40000, True), (49999, True), (50000, False)],
)
def test_confluent_parser_accepts_client_error_codes_only(error_code, expected):
    assert ConfluentParser().can_parse(body={**_CONFLUENT_P5_EMPTY_BATCH, "error_code": error_code}) is expected


@pytest.mark.parametrize(
    ("body", "case_kwargs", "expected"),
    [
        pytest.param(
            _CONFLUENT_P4_ALTER_OPERATION,
            {"body": {"data": [{"name": "compression.type", "operation": "", "value": "gzip"}]}},
            ((("data", 0, "operation"), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=1, max=None)),),
            id="p4-alter-operation-attributes-empty-string-field",
        ),
        pytest.param(
            _CONFLUENT_P4_PERMISSION,
            {
                "body": {
                    "resource_type": "TOPIC",
                    "resource_name": "t",
                    "pattern_type": "LITERAL",
                    "principal": "User:bob",
                    "host": "*",
                    "operation": "READ",
                    "permission": "",
                }
            },
            ((("permission",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=1, max=None)),),
            id="p4-permission-attributes-empty-string-field",
        ),
        pytest.param(
            _CONFLUENT_P5_EMPTY_BATCH,
            {"body": {"data": []}},
            ((("data",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=1, max=None)),),
            id="p5-empty-batch-narrows-data-array",
        ),
        pytest.param(
            _CONFLUENT_P7_TOPIC_NAME_OLD,
            {"body": {"topic_name": "[Å󠱑Q", "partitions_count": 1, "replication_factor": 1}},
            ((("topic_name",), ObservationKind.PATTERN, PatternPayload(regex="^[a-zA-Z0-9._-]+$")),),
            id="p7-topic-name-old-pins-pattern",
        ),
        pytest.param(
            _CONFLUENT_P7_TOPIC_NAME_NEW,
            {"body": {"topic_name": "foo!bar", "partitions_count": 1, "replication_factor": 1}},
            ((("topic_name",), ObservationKind.PATTERN, PatternPayload(regex="^[a-zA-Z0-9._-]+$")),),
            id="p7-topic-name-new-pins-pattern",
        ),
    ],
)
def test_confluent_parser_parse(ctx, case_factory, body, case_kwargs, expected):
    operation = ctx.openapi.load_operation("POST /api/users")
    case = case_factory(**case_kwargs)
    assert ConfluentParser().parse(operation=operation, body=body, case=case) == tuple(
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=kind,
            raw_message=body["message"],
            payload=payload,
        )
        for path, kind, payload in expected
    )


@pytest.mark.parametrize(
    "body",
    [
        _CONFLUENT_P5_NULL_INPUT,
        _CONFLUENT_P5_EMPTY_INPUT,
        _CONFLUENT_P5_BATCH_ENTRY,
        _CONFLUENT_P6_RESOURCE_TYPE_ANY,
        _CONFLUENT_P6_PATTERN_TYPE_ANY,
    ],
    ids=[
        "p5-null-input",
        "p5-empty-input",
        "p5-batch-entry",
        "p6-resource-type",
        "p6-pattern-type",
    ],
)
def test_confluent_parser_recognises_unattributable_envelope_without_observations(ctx, case_factory, body):
    actual = ConfluentParser().parse(
        operation=ctx.openapi.load_operation("POST /api/users"), body=body, case=case_factory(body={})
    )
    assert actual == ()


def test_confluent_parser_p4_drops_when_multiple_empty_strings_match(ctx, case_factory):
    body_with_two_empty_fields = {"data": [{"name": "compression.type", "operation": "", "value": ""}]}
    actual = ConfluentParser().parse(
        operation=ctx.openapi.load_operation("POST /api/users"),
        body=_CONFLUENT_P4_ALTER_OPERATION,
        case=case_factory(body=body_with_two_empty_fields),
    )
    assert actual == ()


@pytest.mark.parametrize("body", [{"data": [{"operation": "SET"}]}, {1: ""}], ids=["no-empty-string", "non-string-key"])
def test_confluent_parser_p4_drops_when_no_named_field_is_empty(ctx, case_factory, body):
    actual = ConfluentParser().parse(
        operation=ctx.openapi.load_operation("POST /api/users"),
        body=_CONFLUENT_P4_ALTER_OPERATION,
        case=case_factory(body=body),
    )
    assert actual == ()


def test_confluent_parser_get_routes_to_query_location(ctx, case_factory):
    obs = ConfluentParser().parse(
        operation=ctx.openapi.load_operation("GET /api/topics"),
        body=_CONFLUENT_P7_TOPIC_NAME_OLD,
        case=case_factory(query={"topic_name": "foo!bar"}),
    )
    assert obs and obs[0].location == ParameterLocation.QUERY
