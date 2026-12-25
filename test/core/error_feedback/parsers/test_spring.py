from __future__ import annotations

import json

import pytest

from schemathesis.core.error_feedback import (
    BoundDirection,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    PatternPayload,
    SizeBoundPayload,
    TypeMismatchPayload,
)
from schemathesis.core.error_feedback.parsers.spring import SpringParser
from schemathesis.core.parameters import ParameterLocation
from test.core.error_feedback.parsers.helpers import SPRING_MESSAGES, parse_observations

SPRING_SUBERRORS = (
    b'{"time":"2026-04-30T04:48:07Z","httpStatus":"BAD_REQUEST",'
    b'"header":"VALIDATION ERROR","message":"Validation failed","isSuccess":false,'
    b'"subErrors":[{"message":"must not be blank","field":"password"}]}'
)


SPRING_PROBLEMDETAIL = (
    b'{"type":"http://localhost:8080/petclinic/api/owners",'
    b'"title":"MethodArgumentNotValidException","status":400,'
    b'"detail":"Validation failed for argument [0] in public ... '
    b"[Field error in object 'ownerFieldsDto' on field 'telephone': "
    b'rejected value [null]; codes [...]; default message [must not be null]] ",'
    b'"instance":"/petclinic/api/owners","timestamp":"..."}'
)


SPRING_ERRORS = b'{"errors":[{"field":"email","defaultMessage":"must not be blank"}]}'


SPRING_FIELDERRORS = b'{"fieldErrors":[{"property":"name","message":"must not be blank","code":"REQUIRED_NOT_BLANK"}]}'


SPRING_FIELDFIELD_PREFIX = b'{"subErrors":[{"message":"Name field cannot be empty","field":"name"}]}'


SPRING_FIELDERRORS_SHALL_NOT_BE_EMPTY = (
    b'{"message":"Argument validation error","description":"uri=/customer/contacts",'
    b'"entityName":"contactsDTO",'
    b'"fieldErrors":[{"field":"address","message":"The value shall not be empty"}]}'
)


@pytest.mark.parametrize(
    "body, expected_paths",
    [
        (SPRING_MESSAGES, [("zipcode",), ("city",)]),
        (SPRING_SUBERRORS, [("password",)]),
        (SPRING_PROBLEMDETAIL, [("telephone",)]),
        (SPRING_ERRORS, [("email",)]),
        (SPRING_FIELDERRORS, [("name",)]),
        (SPRING_FIELDFIELD_PREFIX, [("name",)]),
        (SPRING_FIELDERRORS_SHALL_NOT_BE_EMPTY, [("address",)]),
    ],
    ids=[
        "messages",
        "subErrors",
        "problemDetail",
        "errors",
        "fieldErrors",
        "subErrors-with-fieldname-prefix",
        "fieldErrors-shall-not-be-empty",
    ],
)
def test_spring_parser_extracts_observations(body, expected_paths, ctx, case_factory):
    observations = parse_observations(SpringParser(), json.loads(body), ctx, case_factory)
    assert [o.parameter_path for o in observations] == expected_paths
    assert all(o.kind is ObservationKind.MUST_NOT_BE_BLANK for o in observations)
    assert all(o.location is ParameterLocation.BODY for o in observations)


@pytest.mark.parametrize(
    "body",
    [
        {"messages": ["a - must not be blank"]},
        {"messages": []},
        {"subErrors": [{"field": "a", "message": "must not be blank"}]},
        {"subErrors": []},
        {"detail": "... [Field error in object 'X' on field 'y': default message [must not be null]]"},
        {"errors": [{"field": "a", "defaultMessage": "must not be blank"}]},
        {"fieldErrors": [{"property": "a", "message": "must not be blank"}]},
        {"fieldErrors": []},
    ],
    ids=[
        "messages",
        "messages-empty",
        "subErrors",
        "subErrors-empty",
        "detail-with-marker",
        "errors-dict-item",
        "fieldErrors",
        "fieldErrors-empty",
    ],
)
def test_spring_parser_can_parse_recognizes_spring_shapes(body):
    assert SpringParser().can_parse(body=body) is True


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"detail": "Some prose"},
        {"detail": 123},
        {"messages": [123]},
        {"messages": ["ok", 123]},
        {"messages": "not-a-list"},
        {"subErrors": "not-a-list"},
        {"errors": []},
        {"errors": "not-a-list"},
        {"errors": ["string-item", "another"]},
        {"fieldErrors": "not-a-list"},
        {"unrelated": "shape"},
        None,
        "",
        [],
        123,
    ],
    ids=[
        "empty-dict",
        "detail-without-marker",
        "detail-not-string",
        "messages-non-string-items",
        "messages-mixed-string-and-int",
        "messages-not-list",
        "subErrors-not-list",
        "errors-empty",
        "errors-not-list",
        "errors-non-dict-items",
        "fieldErrors-not-list",
        "unknown-keys-only",
        "none",
        "empty-string",
        "empty-list",
        "integer",
    ],
)
def test_spring_parser_can_parse_rejects_non_spring_bodies(body):
    assert SpringParser().can_parse(body=body) is False


@pytest.mark.parametrize(
    "message",
    [
        "must not be blank",
        "must not be null",
        "must not be empty",
        "cannot be empty",
        "is required",
        "MUST NOT BE BLANK",
        "Field cannot be empty for some reason",
        "This field is required",
        "First name can't be blank.",
        "can't be empty",
        "can't be null",
        "cannot be blank",
        "must be filled",
    ],
    ids=[
        "must-not-be-blank",
        "must-not-be-null",
        "must-not-be-empty",
        "cannot-be-empty",
        "is-required",
        "case-insensitive",
        "phrase-suffix",
        "phrase-prefix",
        "apostrophe-cant-be-blank",
        "apostrophe-cant-be-empty",
        "apostrophe-cant-be-null",
        "cannot-be-blank",
        "must-be-filled",
    ],
)
def test_spring_parser_recognizes_non_blank_message_variants(message, ctx, case_factory):
    body = {"subErrors": [{"field": "x", "message": message}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind) for o in observations] == [(("x",), ObservationKind.MUST_NOT_BE_BLANK)]


@pytest.mark.parametrize(
    "message",
    [
        "Some random validation error",
        "must match pattern '[A-Z]+'",
        "value out of range",
        "",
    ],
    ids=["random", "pattern", "range", "empty-string"],
)
def test_spring_parser_skips_unrecognized_messages(message, ctx, case_factory):
    body = {"subErrors": [{"field": "x", "message": message}]}
    assert parse_observations(SpringParser(), body, ctx, case_factory) == ()


@pytest.mark.parametrize(
    "message, expected_min, expected_max",
    [
        ("size must be between 0 and 15", 0, 15),
        ("size must be between 50 and 100", 50, 100),
        ("length must be between 5 and 64", 5, 64),
        ("SIZE MUST BE BETWEEN 1 AND 32", 1, 32),
    ],
    ids=["size-zero-min", "size-non-zero-min", "hibernate-length", "case-insensitive"],
)
def test_spring_parser_recognizes_size_bound_message_variants(message, expected_min, expected_max, ctx, case_factory):
    body = {"subErrors": [{"field": "username", "message": message}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (("username",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=expected_min, max=expected_max)),
    ]


def test_spring_parser_recognizes_hibernate_range_message(ctx, case_factory):
    # Hibernate's `@Range` reports a numeric interval; the `size`/`length` prefix marks a length one.
    body = {
        "errors": [
            {
                "field": "month",
                "defaultMessage": "must be between 1 and 12",
                "rejectedValue": [-2147483648],
            }
        ]
    }
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("month",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=1.0, direction=BoundDirection.MIN, exclusive=False),
        ),
        (
            ("month",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=12.0, direction=BoundDirection.MAX, exclusive=False),
        ),
    ]


@pytest.mark.parametrize(
    "message, expected_name",
    [
        ("must be a well-formed email address", "email"),
        ("must be a valid email address", "email"),
        ("must be a valid email", "email"),
        ("MUST BE A WELL-FORMED EMAIL ADDRESS", "email"),
        ("Please enter a valid email address", "email"),
        ("Please enter a valid e-mail address", "email"),
        ("valid e-mail", "email"),
        ("must be a valid URL", "uri"),
        ("must be a valid URI", "uri"),
        ("must be a valid UUID", "uuid"),
        ("must be a well-formed UUID", "uuid"),
    ],
    ids=[
        "email-well-formed",
        "email-valid-address",
        "email-valid-bare",
        "email-case-insensitive",
        "email-no-must-be-prefix",
        "email-hyphenated-form",
        "email-bare-valid",
        "url",
        "uri",
        "uuid-valid",
        "uuid-well-formed",
    ],
)
def test_spring_parser_recognizes_format_message_variants(message, expected_name, ctx, case_factory):
    body = {"subErrors": [{"field": "contact", "message": message}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (("contact",), ObservationKind.FORMAT, FormatPayload(name=expected_name)),
    ]


def test_spring_parser_uuid_takes_precedence_over_uri_when_both_match(ctx, case_factory):
    # A message matching both the URI and UUID patterns classifies as the more specific UUID.
    body = {"subErrors": [{"field": "x", "message": "must be a valid UUID"}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert observations[0].payload == FormatPayload(name="uuid")


SPRING_UNHANDLED_VALIDATION_TEXT = (
    "Validation failed for argument [0] in public com.example.AuthResponse "
    "com.example.UserController.register(com.example.RegisterRequest) with 2 errors: "
    "[Field error in object 'registerRequest' on field 'username': rejected value []; "
    "codes [NotBlank.registerRequest.username,NotBlank.username,NotBlank.java.lang.String,NotBlank]; "
    "arguments [org.springframework.context.support.DefaultMessageSourceResolvable: "
    "codes [registerRequest.username,username]; arguments []; default message [username]]; "
    "default message [must not be blank]] "
    "[Field error in object 'registerRequest' on field 'email': rejected value [a]; "
    "codes [Email.registerRequest.email,Email.email,Email.java.lang.String,Email]; "
    "arguments [org.springframework.context.support.DefaultMessageSourceResolvable: "
    "codes [registerRequest.email,email]; arguments []; default message [email],[Ljavax.validation.constraints."
    "Pattern$Flag;@1b2c3d,.*]; default message [must be a well-formed email address]] "
)


@pytest.mark.parametrize(
    "body",
    [SPRING_UNHANDLED_VALIDATION_TEXT, {"detail": SPRING_UNHANDLED_VALIDATION_TEXT}],
    ids=["plain-text", "problemDetail"],
)
def test_spring_parser_reads_constraint_message_after_argument_messages(body, ctx, case_factory):
    parser = SpringParser()
    assert parser.can_parse(body=body) is True
    observations = parse_observations(parser, body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (("username",), ObservationKind.MUST_NOT_BE_BLANK, None),
        (("email",), ObservationKind.FORMAT, FormatPayload(name="email")),
    ]


@pytest.mark.parametrize(
    "message, expected_bound, expected_direction, expected_exclusive",
    [
        # `@Min` / `@Max` / `@DecimalMin` / `@DecimalMax` defaults.
        ("must be greater than or equal to 0", 0.0, BoundDirection.MIN, False),
        ("must be less than or equal to 100", 100.0, BoundDirection.MAX, False),
        ("must be greater than 0.5", 0.5, BoundDirection.MIN, True),
        ("must be less than 99.99", 99.99, BoundDirection.MAX, True),
        ("must be greater than -50", -50.0, BoundDirection.MIN, True),
        # `@Positive` / `@Negative` / `@PositiveOrZero` / `@NegativeOrZero` expand to "greater/less than 0".
        ("must be greater than 0", 0.0, BoundDirection.MIN, True),
        ("must be less than 0", 0.0, BoundDirection.MAX, True),
        ("Price must be greater than zero", 0.0, BoundDirection.MIN, True),
        ("must be greater than or equal to zero", 0.0, BoundDirection.MIN, False),
        ("must be less than or equal to 0", 0.0, BoundDirection.MAX, False),
        ("MUST BE GREATER THAN 5", 5.0, BoundDirection.MIN, True),
        ("Value shall be a positive number", 0.0, BoundDirection.MIN, True),
        ("Value shall be a non-negative number", 0.0, BoundDirection.MIN, False),
        ("Value shall be a non negative number", 0.0, BoundDirection.MIN, False),
        ("Value shall be a negative number", 0.0, BoundDirection.MAX, True),
        ("Value shall be a non-positive number", 0.0, BoundDirection.MAX, False),
        ("must be a positive value", 0.0, BoundDirection.MIN, True),
        ("VALUE SHALL BE A POSITIVE NUMBER", 0.0, BoundDirection.MIN, True),
    ],
    ids=[
        "min-inclusive",
        "max-inclusive",
        "decimal-min-exclusive",
        "decimal-max-exclusive",
        "negative-bound",
        "positive",
        "negative",
        "zero-in-words",
        "zero-in-words-inclusive",
        "negative-or-zero",
        "case-insensitive",
        "keyword-positive",
        "keyword-non-negative-hyphen",
        "keyword-non-negative-space",
        "keyword-negative",
        "keyword-non-positive",
        "keyword-must-be-positive-value",
        "keyword-case-insensitive",
    ],
)
def test_spring_parser_recognizes_numeric_bound_message_variants(
    message, expected_bound, expected_direction, expected_exclusive, ctx, case_factory
):
    body = {"subErrors": [{"field": "score", "message": message}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("score",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=expected_bound, direction=expected_direction, exclusive=expected_exclusive),
        ),
    ]


@pytest.mark.parametrize(
    "body",
    [
        {
            "errors": [
                {"field": "name", "defaultMessage": "must not be blank"},
                {"field": 5, "defaultMessage": "must not be blank"},
            ]
        },
        {
            "fieldErrors": [
                {"property": "name", "message": "must not be blank"},
                {"property": 5, "message": "must not be blank"},
            ]
        },
    ],
    ids=["errors", "field-errors"],
)
def test_spring_parser_ignores_non_string_field_names(ctx, case_factory, body):
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind) for o in observations] == [(("name",), ObservationKind.MUST_NOT_BE_BLANK)]


@pytest.mark.parametrize(
    "body, expected",
    [
        pytest.param(
            {"message": "Unrecognized field: 'extraField'"},
            [(("extraField",), ParameterLocation.BODY)],
            id="top-level-message-double-quotes",
        ),
        pytest.param(
            {"error": 'Unrecognized field: "manager"'},
            [(("manager",), ParameterLocation.BODY)],
            id="top-level-error-double-quotes",
        ),
        pytest.param(
            {"fieldErrors": [{"field": "x", "message": "Unrecognized field: 'shadow'"}]},
            [(("shadow",), ParameterLocation.BODY)],
            id="inside-fieldErrors-message",
        ),
        pytest.param(
            {"errors": [{"defaultMessage": "Unrecognized field: 'note'"}]},
            [(("note",), ParameterLocation.BODY)],
            id="inside-errors-defaultMessage",
        ),
        pytest.param(
            {"errors": ["junk", {"defaultMessage": "Unrecognized field: 'note'"}]},
            [(("note",), ParameterLocation.BODY)],
            id="after-a-non-dict-errors-item",
        ),
        pytest.param(
            {"message": "Unrecognized field: 'a' Unrecognized field: 'b'"},
            [(("a",), ParameterLocation.BODY), (("b",), ParameterLocation.BODY)],
            id="multiple-matches-in-one-string",
        ),
        pytest.param(
            {
                "message": 'JSON parse error: Unrecognized field "commitDate" (class com.x.Assignment), '
                "not marked as ignorable"
            },
            [(("commitDate",), ParameterLocation.BODY)],
            id="spring-boot-jackson-message",
        ),
        pytest.param(
            {
                "message": 'Unrecognized field "commitDate" (class com.x.Assignment), not marked as ignorable '
                '(2 known properties: "spender", "value"])'
            },
            [(("commitDate",), ParameterLocation.BODY)],
            id="raw-jackson-message",
        ),
        pytest.param(
            {
                "detail": 'JSON parse error: Unrecognized field "commitDate" (class com.x.Assignment), '
                "not marked as ignorable"
            },
            [(("commitDate",), ParameterLocation.BODY)],
            id="problem-detail-jackson-message",
        ),
    ],
)
def test_spring_parser_extracts_unrecognized_field(body, expected, ctx, case_factory):
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    actual = [(o.parameter_path, o.location) for o in observations if o.kind == ObservationKind.UNEXPECTED_PROPERTY]
    assert actual == expected
    for observation in observations:
        if observation.kind == ObservationKind.UNEXPECTED_PROPERTY:
            assert observation.payload is None


@pytest.mark.parametrize(
    "body, expected_name",
    [
        pytest.param(
            {"message": 'parameter name "page_size" is not allowed'},
            "page_size",
            id="double-quoted",
        ),
        pytest.param(
            {"message": "parameter name 'sort' is not allowed"},
            "sort",
            id="single-quoted",
        ),
        pytest.param(
            {"detail": 'parameter name "limit" is not allowed'},
            "limit",
            id="rfc7807-detail",
        ),
    ],
)
def test_spring_parser_extracts_unexpected_query_parameter(body, expected_name, ctx, case_factory):
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    actual = [
        (o.parameter_path, o.location, o.kind) for o in observations if o.kind == ObservationKind.UNEXPECTED_PROPERTY
    ]
    assert actual == [((expected_name,), ParameterLocation.QUERY, ObservationKind.UNEXPECTED_PROPERTY)]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {
                "message": (
                    "Required request body is missing: public com.example.demo.common.model.dto.response."
                    "CustomResponse<java.lang.String> com.example.demo.flight.controller.AirportController."
                    "createAirport(com.example.demo.flight.model.dto.request.airport.CreateAirportRequest)"
                ),
            },
            id="message-with-method-signature",
        ),
        pytest.param(
            {"message": "Required request body is missing"},
            id="bare-message",
        ),
        pytest.param(
            {"detail": "Required request body is missing for handler method"},
            id="rfc7807-detail",
        ),
    ],
)
def test_spring_parser_extracts_missing_request_body(body, ctx, case_factory):
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    blank_body_observations = [
        (o.operation_label, o.parameter_path, o.location, o.kind)
        for o in observations
        if o.kind == ObservationKind.MUST_NOT_BE_BLANK and o.location == ParameterLocation.BODY
    ]
    assert blank_body_observations == [
        ("POST /api/users", (), ParameterLocation.BODY, ObservationKind.MUST_NOT_BE_BLANK)
    ]


@pytest.mark.parametrize(
    "type_name, expected_bound",
    [
        pytest.param("Integer", 2147483647, id="integer-int32-max"),
        pytest.param("Long", 9223372036854775807, id="long-int64-max"),
    ],
)
def test_spring_parser_extracts_pagination_type_hint(type_name, expected_bound, ctx, case_factory):
    body = {
        "error": "Bad Request",
        "status": 400,
        "messages": [f"Parameter 'page' must be '{type_name}'", "name - must not be blank"],
        "timestamp": "2026-05-02T21:47:10.769780Z",
    }
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.operation_label, o.parameter_path, o.location, o.kind, o.payload) for o in observations] == [
        (
            "POST /api/users",
            ("page",),
            ParameterLocation.QUERY,
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=expected_bound, direction=BoundDirection.MAX, exclusive=False),
        ),
        ("POST /api/users", ("name",), ParameterLocation.BODY, ObservationKind.MUST_NOT_BE_BLANK, None),
    ]


def test_spring_parser_emits_path_location_when_field_is_a_path_parameter(ctx, case_factory):
    body = {
        "message": "Constraint violation",
        "subErrors": [{"field": "id", "message": "must be a valid UUID", "value": "0", "type": "String"}],
    }
    operation = ctx.openapi.load_operation("GET /airports/{id}")
    observations = SpringParser().parse(operation=operation, body=body, case=case_factory())
    assert [(o.parameter_path, o.location, o.kind, o.payload) for o in observations] == [
        (("id",), ParameterLocation.PATH, ObservationKind.FORMAT, FormatPayload(name="uuid")),
    ]


def test_spring_parser_scans_msg_key_for_existing_patterns(ctx, case_factory):
    # Custom Spring envelopes hold the user-facing text in `msg` instead of `message`.
    body = {
        "msg": "Required Integer parameter 'page' is not present",
        "throwable": None,
        "status": "BAD_REQUEST",
    }
    operation = ctx.openapi.load_operation("GET /items")
    observations = SpringParser().parse(operation=operation, body=body, case=case_factory())
    assert [(o.parameter_path, o.location, o.kind) for o in observations] == [
        (("page",), ParameterLocation.QUERY, ObservationKind.MUST_NOT_BE_BLANK),
    ]


def test_spring_parser_extracts_positive_gate_from_market_cart_body(ctx, case_factory):
    # Verbatim wire sample: each `Value shall be a positive number` becomes an exclusive lower bound at 0.
    body = {
        "message": "Argument validation error",
        "description": "uri=/customer/cart",
        "entityName": "cartItemDTO",
        "fieldErrors": [
            {"field": "quantity", "message": "Value shall be a positive number"},
            {"field": "productId", "message": "Value shall be a positive number"},
        ],
    }
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("quantity",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=True),
        ),
        (
            ("productId",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=True),
        ),
    ]


@pytest.mark.parametrize(
    "message, expected_regex",
    [
        ('must match "[A-Z]+"', "[A-Z]+"),
        ('must match "^\\d{3,4}$"', "^\\d{3,4}$"),
        ('must match "[A-Za-z][A-Za-z0-9_-]{2,15}"', "[A-Za-z][A-Za-z0-9_-]{2,15}"),
        ('must match "\\p{L}+"', "\\p{L}+"),
    ],
    ids=["simple-charclass", "anchored-quantifier", "username-style", "pcre-unicode-property"],
)
def test_spring_parser_recognizes_pattern_message_variants(message, expected_regex, ctx, case_factory):
    body = {"subErrors": [{"field": "code", "message": message}]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (("code",), ObservationKind.PATTERN, PatternPayload(regex=expected_regex)),
    ]


_SPRING_MISSING_PARAMETER_BODY = {
    "timestamp": "2026-05-01T01:00:40.560+0000",
    "status": 400,
    "error": "Bad Request",
    "message": "Required Double parameter 'lat' is not present",
    "path": "/v1/locations/nearest",
}


# Spring 6 / RFC 7807 Problem Detail.
_SPRING_TYPE_COERCION_PROBLEM_DETAIL = {
    "type": "http://localhost:8080/api/owners/null%2Cnull/pets",
    "title": "MethodArgumentTypeMismatchException",
    "status": 500,
    "detail": (
        "Method parameter 'ownerId': Failed to convert value of type "
        "'java.lang.String' to required type 'java.lang.Integer'; "
        'For input string: "null"'
    ),
}


def test_spring_parser_recognizes_missing_request_parameter(ctx, case_factory):
    observations = SpringParser().parse(
        operation=ctx.openapi.load_operation("GET /v1/locations/nearest"),
        body=_SPRING_MISSING_PARAMETER_BODY,
        case=case_factory(),
    )
    assert [(o.operation_label, o.parameter_path, o.kind, o.location) for o in observations] == [
        ("GET /v1/locations/nearest", ("lat",), ObservationKind.MUST_NOT_BE_BLANK, ParameterLocation.QUERY),
    ]


def test_spring_parser_can_parse_recognizes_missing_parameter_envelope():
    assert SpringParser().can_parse(body=_SPRING_MISSING_PARAMETER_BODY) is True


def test_spring_parser_recognizes_method_argument_type_mismatch(ctx, case_factory):
    # `Method parameter 'ownerId':` names the field but not its location, so PATH and QUERY both get it.
    observations = SpringParser().parse(
        operation=ctx.openapi.load_operation("GET /api/owners/{ownerId}/pets"),
        body=_SPRING_TYPE_COERCION_PROBLEM_DETAIL,
        case=case_factory(),
    )
    assert [(o.parameter_path, o.kind, o.location, o.payload) for o in observations] == [
        (
            ("ownerId",),
            ObservationKind.TYPE_MISMATCH,
            ParameterLocation.PATH,
            TypeMismatchPayload(type_name="java.lang.Integer"),
        ),
        (
            ("ownerId",),
            ObservationKind.TYPE_MISMATCH,
            ParameterLocation.QUERY,
            TypeMismatchPayload(type_name="java.lang.Integer"),
        ),
    ]


def test_spring_parser_can_parse_recognizes_type_coercion_envelope():
    assert SpringParser().can_parse(body=_SPRING_TYPE_COERCION_PROBLEM_DETAIL) is True


def test_spring_parser_skips_type_coercion_without_method_parameter_prefix(ctx, case_factory):
    # Older Spring envelopes omit the `Method parameter 'X':` prefix, leaving no field to attribute.
    body = {
        "timestamp": "2026-05-01T01:54:33.490+0000",
        "status": 400,
        "error": "Bad Request",
        "message": (
            "Failed to convert value of type 'java.lang.String' to required type 'java.lang.Double'; "
            'nested exception is java.lang.NumberFormatException: For input string: "x"'
        ),
        "path": "/v1/locations/nearest",
    }
    assert (
        SpringParser().parse(
            operation=ctx.openapi.load_operation("GET /v1/locations/nearest"), body=body, case=case_factory()
        )
        == ()
    )


_HEX_PATTERN = PatternPayload(regex="^[0-9a-fA-F]+$")
_OBJECT_ID_PATTERN = PatternPayload(regex="^[0-9a-f]{24}$")


@pytest.mark.parametrize(
    ("message", "case_kwargs", "expected"),
    [
        (
            'For input string: "zq7w" under radix 16',
            {"body": {"spender": "zq7w", "amount": "100"}},
            [(("spender",), ParameterLocation.BODY, ObservationKind.PATTERN, _HEX_PATTERN)],
        ),
        (
            'For input string: "abcd"',
            {"path_parameters": {"id": "abcd"}},
            [
                (
                    ("id",),
                    ParameterLocation.PATH,
                    ObservationKind.TYPE_MISMATCH,
                    TypeMismatchPayload(type_name="integer"),
                )
            ],
        ),
        (
            "invalid hexadecimal representation of an ObjectId: [zq7wUx]",
            {"path_parameters": {"id": "zq7wUx"}},
            [(("id",), ParameterLocation.PATH, ObservationKind.PATTERN, _OBJECT_ID_PATTERN)],
        ),
        ('For input string: "zq7w" under radix 8', {"query": {"mode": "zq7w"}}, []),
        ('For input string: "zq7w" under radix 16', {"query": {"mode": "other"}}, []),
    ],
    ids=["hex-body-field", "decimal-path-parameter", "object-id-path-parameter", "octal-skipped", "value-not-sent"],
)
def test_spring_parser_attributes_number_and_object_id_parse_errors_by_value(
    message, case_kwargs, expected, ctx, case_factory
):
    body = {
        "timestamp": "2026-05-12T10:14:03.112+00:00",
        "status": 400,
        "error": "Bad Request",
        "message": message,
        "path": "/api/v1/resource",
    }
    parser = SpringParser()
    assert parser.can_parse(body=body) is True
    assert [
        (o.parameter_path, o.location, o.kind, o.payload)
        for o in parse_observations(parser, body, ctx, case_factory, case_kwargs=case_kwargs)
    ] == expected


SPRING_MESSAGES_MULTI = b'{"messages":["email - must not be blank","username - must not be null","age - is required"]}'


SPRING_SUBERRORS_MULTI = (
    b'{"subErrors":[{"field":"email","message":"must not be blank"},{"field":"username","message":"is required"}]}'
)


SPRING_PROBLEMDETAIL_MULTI = (
    b'{"detail":"Validation failed: '
    b"[Field error in object 'X' on field 'email': rejected value [null]; "
    b"codes [...]; default message [must not be null]] "
    b"[Field error in object 'X' on field 'name': rejected value []; "
    b'codes [...]; default message [must not be blank]]"}'
)


SPRING_ERRORS_MULTI = (
    b'{"errors":['
    b'{"field":"email","defaultMessage":"must not be blank"},'
    b'{"field":"username","defaultMessage":"is required"}'
    b"]}"
)


SPRING_FIELDERRORS_MULTI = (
    b'{"fieldErrors":['
    b'{"property":"email","message":"must not be blank"},'
    b'{"property":"username","message":"is required"}'
    b"]}"
)


@pytest.mark.parametrize(
    "body, expected_paths",
    [
        (SPRING_MESSAGES_MULTI, [("email",), ("username",), ("age",)]),
        (SPRING_SUBERRORS_MULTI, [("email",), ("username",)]),
        (SPRING_PROBLEMDETAIL_MULTI, [("email",), ("name",)]),
        (SPRING_ERRORS_MULTI, [("email",), ("username",)]),
        (SPRING_FIELDERRORS_MULTI, [("email",), ("username",)]),
    ],
    ids=["messages", "subErrors", "problemDetail", "errors", "fieldErrors"],
)
def test_spring_parser_extracts_multiple_entries_per_shape(body, expected_paths, ctx, case_factory):
    observations = parse_observations(SpringParser(), json.loads(body), ctx, case_factory)
    assert [o.parameter_path for o in observations] == expected_paths


@pytest.mark.parametrize(
    "body, expected_path",
    [
        (
            {"subErrors": [{"field": "address.street", "message": "must not be blank"}]},
            ("address", "street"),
        ),
        (
            {"messages": ["address.city.zip - must not be blank"]},
            ("address", "city", "zip"),
        ),
        (
            {"errors": [{"field": "user.email", "defaultMessage": "must not be blank"}]},
            ("user", "email"),
        ),
        (
            {"fieldErrors": [{"property": "owner.contact.phone", "message": "must not be null"}]},
            ("owner", "contact", "phone"),
        ),
    ],
    ids=["subErrors-2-deep", "messages-3-deep", "errors-2-deep", "fieldErrors-3-deep"],
)
def test_spring_parser_splits_dotted_paths_into_tuples(body, expected_path, ctx, case_factory):
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [o.parameter_path for o in observations] == [expected_path]


@pytest.mark.parametrize(
    "entry, expected",
    [
        (
            {"field": "x", "defaultMessage": "must not be blank", "message": "Some random text"},
            [("x",)],
        ),
        (
            {"field": "x", "message": "must not be blank"},
            [("x",)],
        ),
        (
            {"field": "x", "defaultMessage": "Some random text", "message": "must not be blank"},
            [],
        ),
        (
            {"field": "x", "code": "REQUIRED"},
            [],
        ),
        (
            {"defaultMessage": "must not be blank"},
            [],
        ),
    ],
    ids=[
        "default-message-takes-priority",
        "message-fallback-when-no-default",
        "default-message-shadows-message",
        "no-message-skipped",
        "no-field-skipped",
    ],
)
def test_spring_parser_errors_field_and_message_priority(entry, expected, ctx, case_factory):
    body = {"errors": [entry]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [o.parameter_path for o in observations] == expected


@pytest.mark.parametrize(
    "entry, expected",
    [
        (
            {"property": "p", "field": "f", "path": "h", "message": "must not be blank"},
            [("p",)],
        ),
        (
            {"field": "f", "path": "h", "message": "must not be blank"},
            [("f",)],
        ),
        (
            {"path": "h", "message": "must not be blank"},
            [("h",)],
        ),
        (
            {"property": "p", "defaultMessage": "must not be blank"},
            [("p",)],
        ),
        (
            {"property": "p", "message": "must not be blank", "defaultMessage": "Some random text"},
            [("p",)],
        ),
        (
            {"message": "must not be blank"},
            [],
        ),
    ],
    ids=[
        "property-shadows-all",
        "field-when-no-property",
        "path-when-no-property-or-field",
        "default-message-fallback",
        "message-takes-priority-over-default",
        "no-locator-skipped",
    ],
)
def test_spring_parser_field_errors_locator_and_message_priority(entry, expected, ctx, case_factory):
    body = {"fieldErrors": [entry]}
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [o.parameter_path for o in observations] == expected


@pytest.mark.parametrize(
    "body",
    [
        {"messages": ["just some text without a dash"]},
        {"messages": ["x - some random message"]},
        {"messages": [123, None, []]},
        {"subErrors": ["string-item", 123]},
        {"subErrors": [{"field": 123, "message": "must not be blank"}]},
        {"subErrors": [{"field": "x", "message": 123}]},
        {"subErrors": [{}]},
        {
            "detail": "no field/message pairs here, just prose with the marker Field error in object 'X' but no on-field clause"
        },
        {"errors": [123, None, "string"]},
        {"errors": [{"field": "x", "message": "Some random message"}]},
        {"fieldErrors": [123, None]},
        {"fieldErrors": [{"property": "x", "message": "Some random text"}]},
    ],
    ids=[
        "messages-no-dash",
        "messages-unknown-message",
        "messages-non-string-items",
        "subErrors-non-dict-items",
        "subErrors-non-string-field",
        "subErrors-non-string-message",
        "subErrors-empty-dict",
        "detail-no-on-field",
        "errors-non-dict-items",
        "errors-unknown-message",
        "fieldErrors-non-dict-items",
        "fieldErrors-unknown-message",
    ],
)
def test_spring_parser_skips_invalid_or_unrecognized_entries(body, ctx, case_factory):
    assert parse_observations(SpringParser(), body, ctx, case_factory) == ()


@pytest.mark.parametrize(
    "body",
    [
        {"subErrors": ["junk", {"message": "must not be blank"}, {"field": "name", "message": "must not be blank"}]},
        {
            "errors": [
                1,
                {"defaultMessage": "must not be blank"},
                {"field": "name", "defaultMessage": "must not be blank"},
            ]
        },
        {"fieldErrors": [None, {"message": "must not be blank"}, {"property": "name", "message": "must not be blank"}]},
    ],
    ids=["subErrors", "errors", "fieldErrors"],
)
def test_spring_parser_skips_entries_without_a_field_before_valid_ones(body, ctx, case_factory):
    assert parse_observations(SpringParser(), body, ctx, case_factory) == (
        Observation(
            operation_label="POST /api/users",
            location=ParameterLocation.BODY,
            parameter_path=("name",),
            kind=ObservationKind.MUST_NOT_BE_BLANK,
            raw_message="must not be blank",
        ),
    )


def test_spring_parser_mixes_valid_and_invalid_messages(ctx, case_factory):
    body = {
        "messages": [
            "valid - must not be blank",
            123,
            "no_dash_here",
            "another - is required",
            "x - just some prose",
        ]
    }
    observations = parse_observations(SpringParser(), body, ctx, case_factory)
    assert [o.parameter_path for o in observations] == [("valid",), ("another",)]


@pytest.mark.parametrize(
    "body",
    [[1, 2, 3], "not a dict", None, 42, 1.5, True],
    ids=["list", "string", "none", "int", "float", "bool"],
)
def test_spring_parser_returns_empty_for_non_dict_body(body, ctx, case_factory):
    assert parse_observations(SpringParser(), body, ctx, case_factory) == ()
