from __future__ import annotations

import pytest

from schemathesis.core.error_feedback import (
    BoundDirection,
    EnumPayload,
    FormatPayload,
    NumericBoundPayload,
    ObservationKind,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.error_feedback.parsers.kin_openapi import KinOpenApiParser
from schemathesis.core.parameters import ParameterLocation
from test.core.error_feedback.parsers.helpers import observation_signatures, parse_observations

_SCHEMA_ERROR = "request body has an error: doesn't match schema #/components/schemas/User: "


def _net_http_body(message: str) -> str:
    # Captured from a running kin-openapi 0.154.0 app behind oapi-codegen's net/http middleware 1.3.1.
    return f"{_SCHEMA_ERROR}{message}\n"


def _echo_body(message: str) -> dict[str, str]:
    # Captured from a running kin-openapi 0.152.0 app behind oapi-codegen's Echo middleware 1.2.1.
    return {"message": f"{_SCHEMA_ERROR}{message}"}


_MISSING_REQUIRED = 'Error at "/name": property "name" is missing'
_WRONG_TYPE = 'Error at "/age": value must be an integer'
_OUT_OF_RANGE = 'Error at "/age": number must be at most 150'
_BAD_ENUM = 'Error at "/role": value is not one of the allowed values ["admin","user"]'
_BAD_PATTERN = 'Error at "/code": string doesn\'t match the regular expression "^[A-Z]{3}$"'
_UNKNOWN_FIELD = 'property "extra" is unsupported'
_TOO_LONG = 'Error at "/name": maximum string length is 10'
_BAD_FORMAT = (
    'Error at "/email": string doesn\'t match the format "email": string doesn\'t match pattern "^[^@]+@[^@<>",\\s]+$"'
)

_CELLS = [
    pytest.param(_MISSING_REQUIRED, [(("name",), ObservationKind.MUST_NOT_BE_BLANK, None)], id="missing-required"),
    pytest.param(
        _WRONG_TYPE,
        [(("age",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="integer"))],
        id="wrong-type",
    ),
    pytest.param(
        _OUT_OF_RANGE,
        [
            (
                ("age",),
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=150, direction=BoundDirection.MAX, exclusive=False),
            )
        ],
        id="out-of-range",
    ),
    pytest.param(_BAD_ENUM, [(("role",), ObservationKind.ENUM, EnumPayload(values=("admin", "user")))], id="bad-enum"),
    pytest.param(
        _BAD_PATTERN, [(("code",), ObservationKind.PATTERN, PatternPayload(regex="^[A-Z]{3}$"))], id="bad-pattern"
    ),
    pytest.param(
        _UNKNOWN_FIELD,
        [
            ((), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None),
            (("extra",), ObservationKind.UNEXPECTED_PROPERTY, None),
        ],
        id="unknown-field",
    ),
    pytest.param(
        _TOO_LONG, [(("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=10))], id="too-long"
    ),
    pytest.param(_BAD_FORMAT, [(("email",), ObservationKind.FORMAT, FormatPayload(name="email"))], id="bad-format"),
]

# Captured from the same net/http app with nested, array, exclusive-bound, boolean and pattern properties added.
_EXTRA_CELLS = [
    pytest.param(
        'Error at "/name": minimum string length is 3',
        [(("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=3, max=None))],
        id="too-short",
    ),
    pytest.param(
        'Error at "/age": number must be at least 0',
        [
            (
                ("age",),
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=0, direction=BoundDirection.MIN, exclusive=False),
            )
        ],
        id="below-range",
    ),
    pytest.param(
        'Error at "/score": number must be less than 10',
        [
            (
                ("score",),
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=10, direction=BoundDirection.MAX, exclusive=True),
            )
        ],
        id="exclusive-above",
    ),
    pytest.param(
        'Error at "/score": number must be more than 0',
        [
            (
                ("score",),
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=0, direction=BoundDirection.MIN, exclusive=True),
            )
        ],
        id="exclusive-below",
    ),
    pytest.param(
        'Error at "/score": value must be a number',
        [(("score",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="number"))],
        id="wrong-type-number",
    ),
    pytest.param(
        'Error at "/active": value must be a boolean',
        [(("active",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="boolean"))],
        id="wrong-type-boolean",
    ),
    pytest.param(
        'Error at "/address/street": minimum string length is 2',
        [(("address", "street"), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=2, max=None))],
        id="nested-too-short",
    ),
    pytest.param(
        'Error at "/address/street": property "street" is missing',
        [(("address", "street"), ObservationKind.MUST_NOT_BE_BLANK, None)],
        id="nested-missing",
    ),
    pytest.param(
        'Error at "/address": property "foo" is unsupported',
        [(("address",), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None)],
        id="nested-unknown-field",
    ),
    pytest.param(
        'Error at "/tags/1": value must be a string',
        [(("tags", 1), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="string"))],
        id="array-item-wrong-type",
    ),
    pytest.param(
        'Error at "/tags/1": minimum string length is 2',
        [(("tags", 1), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=2, max=None))],
        id="array-item-too-short",
    ),
    pytest.param(
        'Error at "/tags": maximum number of items is 3',
        [(("tags",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=3))],
        id="too-many-items",
    ),
    pytest.param(
        'Error at "/zip": string doesn\'t match the regular expression "^\\d{5}"?$"',
        [(("zip",), ObservationKind.PATTERN, PatternPayload(regex='^\\d{5}"?$'))],
        id="pattern-with-escapes",
    ),
    pytest.param(
        'Error at "/tags": minimum number of items is 1',
        [(("tags",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=1, max=None))],
        id="too-few-items",
    ),
]

# Captured from the same net/http app with an integer `limit` query parameter, `maximum: 100`.
_QUERY_OUT_OF_RANGE = 'parameter "limit" in query has an error: number must be at most 100\n'
_QUERY_WRONG_TYPE = 'parameter "limit" in query has an error: value abc: an invalid integer: invalid syntax\n'

# Captured from the same net/http app with the validator's `MultiError` option, which adds schema and value dumps.
_MULTI_ERROR = (
    'request body has an error: doesn\'t match schema #/components/schemas/User: Error at "/age": number must be at most 150\n'
    "Schema:\n"
    "  {\n"
    '    "maximum": 150,\n'
    '    "minimum": 0,\n'
    '    "type": "integer"\n'
    "  }\n"
    "\n"
    "Value:\n"
    "  200\n"
    ' | Error at "/name": minimum string length is 3\n'
    "Schema:\n"
    "  {\n"
    '    "maxLength": 10,\n'
    '    "minLength": 3,\n'
    '    "type": "string"\n'
    "  }\n"
    "\n"
    "Value:\n"
    '  "al"\n'
    "\n"
)

_KIN_OPENAPI_ACCEPTED_BODIES = [
    *(pytest.param(_net_http_body(cell.values[0]), id=f"text-{cell.id}") for cell in _CELLS + _EXTRA_CELLS),
    *(pytest.param(_echo_body(cell.values[0]), id=f"echo-{cell.id}") for cell in _CELLS),
    pytest.param(_QUERY_OUT_OF_RANGE, id="query-out-of-range"),
    pytest.param(_QUERY_WRONG_TYPE, id="query-wrong-type"),
    pytest.param(_MULTI_ERROR, id="multi-error"),
]


@pytest.mark.parametrize("body", _KIN_OPENAPI_ACCEPTED_BODIES)
def test_kin_openapi_parser_can_parse_recognises_body(body):
    assert KinOpenApiParser().can_parse(body=body) is True


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "Bad Request",
        {"message": "Bad Request"},
        {"error": _net_http_body(_OUT_OF_RANGE)},
        ["request body has an error"],
        "Validation failed for argument [0]: Field error in object 'user' on field 'age'",
    ],
    ids=["none", "empty-text", "plain-text", "echo-default", "other-key", "list", "spring-text"],
)
def test_kin_openapi_parser_can_parse_rejects_other_bodies(body):
    assert KinOpenApiParser().can_parse(body=body) is False


@pytest.mark.parametrize(("message", "expected"), _CELLS + _EXTRA_CELLS)
def test_kin_openapi_parser_reads_text_body(ctx, case_factory, message, expected):
    assert (
        observation_signatures(parse_observations(KinOpenApiParser(), _net_http_body(message), ctx, case_factory))
        == expected
    )


@pytest.mark.parametrize(("message", "expected"), _CELLS)
def test_kin_openapi_parser_reads_echo_envelope(ctx, case_factory, message, expected):
    assert (
        observation_signatures(parse_observations(KinOpenApiParser(), _echo_body(message), ctx, case_factory))
        == expected
    )


def test_kin_openapi_parser_reads_every_error_of_a_multi_error_body(ctx, case_factory):
    assert observation_signatures(parse_observations(KinOpenApiParser(), _MULTI_ERROR, ctx, case_factory)) == [
        (
            ("age",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=150, direction=BoundDirection.MAX, exclusive=False),
        ),
        (("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=3, max=None)),
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            _QUERY_OUT_OF_RANGE,
            NumericBoundPayload(bound=100, direction=BoundDirection.MAX, exclusive=False),
            id="out-of-range",
        ),
        pytest.param(_QUERY_WRONG_TYPE, TypeMismatchPayload(type_name="integer"), id="wrong-type"),
    ],
)
def test_kin_openapi_parser_reads_query_parameter_error(ctx, case_factory, body, expected):
    [observation] = parse_observations(KinOpenApiParser(), body, ctx, case_factory)
    assert (observation.location, observation.parameter_path, observation.payload) == (
        ParameterLocation.QUERY,
        ("limit",),
        expected,
    )


@pytest.mark.parametrize(
    "message",
    [
        'Error at "/age": doesn\'t match all schemas from "allOf"',
        'Error at "/role": value is not one of the allowed values [1,2]',
        'Error at "/tags": maximum number of items is many',
        'Error at "/role": value is not one of the allowed values ["admin",user]',
        'Error at "/role": value is not one of the allowed values ["admin",1]',
        "value must be an object",
    ],
    ids=["unknown-message", "non-string-enum", "non-numeric-size", "malformed-enum", "mixed-enum", "whole-body"],
)
def test_kin_openapi_parser_skips_messages_without_constraint(ctx, case_factory, message):
    assert parse_observations(KinOpenApiParser(), _net_http_body(message), ctx, case_factory) == ()
