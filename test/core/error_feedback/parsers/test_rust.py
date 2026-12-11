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
from schemathesis.core.error_feedback.parsers.rust import RustParser
from test.core.error_feedback.parsers.helpers import observation_signatures, parse_observations

# Captured from running axum 0.8.9 (`Json<T>`) and actix-web 4.22.0 (`web::Json`) apps.
_AXUM_MISSING_FIELD = (
    "Failed to deserialize the JSON body into the target type: missing field `name` at line 1 column 11"
)
_AXUM_WRONG_TYPE = (
    'Failed to deserialize the JSON body into the target type: age: invalid type: string "thirty", '
    "expected u8 at line 1 column 33"
)
_AXUM_UNKNOWN_VARIANT = (
    "Failed to deserialize the JSON body into the target type: role: unknown variant `boss`, "
    "expected `admin` or `user` at line 1 column 43"
)
_AXUM_UNKNOWN_FIELD = (
    "Failed to deserialize the JSON body into the target type: extra: unknown field `extra`, "
    "expected one of `name`, `age`, `role`, `code`, `email` at line 1 column 36"
)
# From axum's own test suite: the path names the object that lacks the field.
_AXUM_NESTED_MISSING_FIELD = (
    "Failed to deserialize the JSON body into the target type: b[0]: missing field `y` at line 1 column 23"
)
_ACTIX_MISSING_FIELD = "Json deserialize error: missing field `name` at line 1 column 11"
_ACTIX_WRONG_TYPE = 'Json deserialize error: invalid type: string "thirty", expected u8 at line 1 column 33'
_ACTIX_UNKNOWN_VARIANT = (
    "Json deserialize error: unknown variant `boss`, expected `admin` or `user` at line 1 column 43"
)
_ACTIX_UNKNOWN_FIELD = (
    "Json deserialize error: unknown field `extra`, expected one of `name`, `age`, `role`, `code`, `email` "
    "at line 1 column 36"
)
# Captured from an actix-web 4.22.0 app whose JSON error handler wraps the message the way Qdrant does.
_WRAPPED_MISSING_FIELD = {
    "status": {"error": "Json deserialize error: missing field `name` at line 1 column 11"},
    "time": 0.0,
}
# Captured from a running Qdrant v1.19.2.
_QDRANT_UNTAGGED_ENUM = {
    "status": {
        "error": "Format error in JSON body: data did not match any variant of untagged enum VectorsConfig "
        "at line 1 column 51"
    },
    "time": 0.0,
}
_QDRANT_VALIDATION = {
    "status": {"error": "Validation error in JSON body: [shard_number: value 0 invalid, must be 1 or larger]"},
    "time": 0.0,
}

# Captured from running axum-valid 0.25.0 apps with validator 0.20.0 and garde 0.23.0.
_VALIDATOR_RANGE = 'age: Validation error: range [{"min": Number(0), "value": Number(200), "max": Number(150)}]'
_VALIDATOR_CUSTOM = 'role: Validation error: role [{"value": String("boss")}]'
_VALIDATOR_REGEX = 'code: Validation error: regex [{"value": String("abc")}]'
_VALIDATOR_LENGTH = (
    'name: Validation error: length [{"max": Number(10), "min": Number(3), "value": String("aaaaaaaaaaaaaaaaaaaa")}]'
)
_VALIDATOR_EMAIL = 'email: Validation error: email [{"value": String("nope")}]'
_GARDE_RANGE = "age: greater than 150\n"
_GARDE_CUSTOM = "role: must be one of: admin, user\n"
_GARDE_PATTERN = "code: does not match pattern /^[A-Z]{3}$/\n"
_GARDE_LENGTH = "name: length is greater than 10\n"
_GARDE_EMAIL = "email: not a valid email: value is missing `@`\n"

_RUST_ACCEPTED_BODIES = [
    pytest.param(_VALIDATOR_RANGE, id="validator-range"),
    pytest.param(_VALIDATOR_CUSTOM, id="validator-custom"),
    pytest.param(_VALIDATOR_REGEX, id="validator-regex"),
    pytest.param(_VALIDATOR_LENGTH, id="validator-length"),
    pytest.param(_VALIDATOR_EMAIL, id="validator-email"),
    pytest.param(_GARDE_RANGE, id="garde-range"),
    pytest.param(_GARDE_PATTERN, id="garde-pattern"),
    pytest.param(_GARDE_LENGTH, id="garde-length"),
    pytest.param(_GARDE_EMAIL, id="garde-email"),
    pytest.param(_AXUM_MISSING_FIELD, id="axum-missing-field"),
    pytest.param(_AXUM_WRONG_TYPE, id="axum-wrong-type"),
    pytest.param(_AXUM_UNKNOWN_VARIANT, id="axum-unknown-variant"),
    pytest.param(_AXUM_UNKNOWN_FIELD, id="axum-unknown-field"),
    pytest.param(_ACTIX_MISSING_FIELD, id="actix-missing-field"),
    pytest.param(_ACTIX_WRONG_TYPE, id="actix-wrong-type"),
    pytest.param(_ACTIX_UNKNOWN_VARIANT, id="actix-unknown-variant"),
    pytest.param(_ACTIX_UNKNOWN_FIELD, id="actix-unknown-field"),
    pytest.param(_WRAPPED_MISSING_FIELD, id="wrapped-missing-field"),
    pytest.param(_QDRANT_UNTAGGED_ENUM, id="qdrant-untagged-enum"),
]

# Text bodies of other frameworks, some quoting serde-like phrases such as "unknown field".
_OTHER_TEXT_BODIES = [
    pytest.param(
        "request body has an error: doesn't match schema #/components/schemas/User: "
        'Error at "/age": number must be at most 150\n',
        id="kin-openapi-bound",
    ),
    pytest.param(
        'request body has an error: doesn\'t match schema #/components/schemas/User: property "extra" is unsupported\n',
        id="kin-openapi-unknown-field",
    ),
    pytest.param('parse request payload error: failed to parse "User": unknown field `extra`.', id="poem-openapi"),
    pytest.param(
        'parse request payload error: Expected input type "integer_int64", found "thirty". '
        '(occurred while parsing "User")',
        id="poem-openapi-type",
    ),
    pytest.param('json: unknown field "extra"', id="go-unknown-field"),
    pytest.param("json: cannot unmarshal string into Go struct field User.age of type int", id="go-type"),
    pytest.param(
        "Validation failed for argument [0]: [Field error in object 'user' on field 'name': "
        "rejected value [null]; codes [NotBlank]; arguments []; default message [must not be blank]]",
        id="spring-field-error",
    ),
    pytest.param("Payload error: Json deserialize error: missing field `name` at line 1 column 11", id="embedded"),
    pytest.param("Internal Server Error", id="plain"),
]


@pytest.mark.parametrize("body", _RUST_ACCEPTED_BODIES)
def test_rust_parser_can_parse_recognises_body(body):
    assert RustParser().can_parse(body=body) is True


@pytest.mark.parametrize(
    "body",
    [
        *_OTHER_TEXT_BODIES,
        pytest.param({}, id="empty-dict"),
        pytest.param(None, id="none"),
        pytest.param("", id="empty-string"),
        pytest.param({"status": "ok", "result": True}, id="qdrant-success"),
        pytest.param({"status": {"error": "Not found: Collection `x` doesn't exist!"}}, id="qdrant-not-found"),
        pytest.param({"error": "Json deserialize error: missing field `name`"}, id="other-wrapper"),
    ],
)
def test_rust_parser_can_parse_rejects_other_bodies(body):
    assert RustParser().can_parse(body=body) is False


@pytest.mark.parametrize("body", _OTHER_TEXT_BODIES)
def test_rust_parser_yields_nothing_for_other_text_bodies(ctx, case_factory, body):
    assert parse_observations(RustParser(), body, ctx, case_factory, case_kwargs={"body": {"age": "thirty"}}) == ()


_EXTRA_FIELD = [
    ((), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None),
    (("extra",), ObservationKind.UNEXPECTED_PROPERTY, None),
]


@pytest.mark.parametrize(
    ("body", "sent", "expected"),
    [
        pytest.param(
            _AXUM_MISSING_FIELD,
            {"age": 30},
            [(("name",), ObservationKind.MUST_NOT_BE_BLANK, None)],
            id="axum-missing-field",
        ),
        pytest.param(
            _AXUM_WRONG_TYPE,
            {"name": "alice", "age": "thirty"},
            [(("age",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="integer"))],
            id="axum-wrong-type",
        ),
        pytest.param(
            _AXUM_UNKNOWN_VARIANT,
            {"name": "alice", "age": 30, "role": "boss"},
            [(("role",), ObservationKind.ENUM, EnumPayload(values=("admin", "user")))],
            id="axum-unknown-variant",
        ),
        pytest.param(_AXUM_UNKNOWN_FIELD, {"name": "alice", "age": 30, "extra": 1}, _EXTRA_FIELD, id="axum-extra"),
        pytest.param(
            _AXUM_NESTED_MISSING_FIELD,
            {"b": [{"x": 1}]},
            [(("b", 0, "y"), ObservationKind.MUST_NOT_BE_BLANK, None)],
            id="axum-nested-missing-field",
        ),
        pytest.param(
            "Failed to deserialize the JSON body into the target type: address.extra: unknown field `extra`, "
            "expected `street` at line 1 column 30",
            {"address": {"street": "x", "extra": 1}},
            [(("address",), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None)],
            id="axum-nested-extra",
        ),
        pytest.param(
            _ACTIX_MISSING_FIELD,
            {"age": 30},
            [(("name",), ObservationKind.MUST_NOT_BE_BLANK, None)],
            id="actix-missing-field",
        ),
        pytest.param(
            _ACTIX_WRONG_TYPE,
            {"name": "alice", "age": "thirty"},
            [(("age",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="integer"))],
            id="actix-wrong-type",
        ),
        pytest.param(
            _ACTIX_UNKNOWN_VARIANT,
            {"name": "alice", "age": 30, "role": "boss"},
            [(("role",), ObservationKind.ENUM, EnumPayload(values=("admin", "user")))],
            id="actix-unknown-variant",
        ),
        pytest.param(_ACTIX_UNKNOWN_FIELD, {"name": "alice", "age": 30, "extra": 1}, _EXTRA_FIELD, id="actix-extra"),
        # `null` cannot be traced back to one field.
        pytest.param(
            "Json deserialize error: invalid type: null, expected a string at line 1 column 12",
            {"name": None},
            [],
            id="actix-null",
        ),
        # The rejected value appears twice in the request, so no field can be named.
        pytest.param(_ACTIX_WRONG_TYPE, {"name": "thirty", "age": "thirty"}, [], id="actix-ambiguous-value"),
        pytest.param(
            _WRAPPED_MISSING_FIELD,
            {"age": 30},
            [(("name",), ObservationKind.MUST_NOT_BE_BLANK, None)],
            id="wrapped-missing-field",
        ),
        # Neither message names the failing field and constraint in serde's wording.
        pytest.param(_QDRANT_UNTAGGED_ENUM, {"vectors": {"size": "four"}}, [], id="qdrant-untagged-enum"),
        pytest.param(_QDRANT_VALIDATION, {"shard_number": 0}, [], id="qdrant-validation"),
    ],
)
def test_rust_parser_parse(ctx, case_factory, body, sent, expected):
    assert (
        observation_signatures(parse_observations(RustParser(), body, ctx, case_factory, case_kwargs={"body": sent}))
        == expected
    )


@pytest.mark.parametrize(
    ("expected_type", "type_name"),
    [
        ("i64", "integer"),
        ("f64", "number"),
        ("a string", "string"),
        ("a boolean", "boolean"),
        ("a sequence", "array"),
        ("struct Address", "object"),
    ],
)
def test_rust_parser_maps_serde_expected_type(ctx, case_factory, expected_type, type_name):
    body = (
        "Failed to deserialize the JSON body into the target type: "
        f"field: invalid type: integer `12345`, expected {expected_type} at line 1 column 15"
    )
    assert observation_signatures(parse_observations(RustParser(), body, ctx, case_factory)) == [
        (("field",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=type_name))
    ]


def test_rust_parser_ignores_unknown_expected_type(ctx, case_factory):
    body = 'Json deserialize error: invalid type: string "thirty", expected a valid date at line 1 column 33'
    assert parse_observations(RustParser(), body, ctx, case_factory, case_kwargs={"body": {"age": "thirty"}}) == ()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            _VALIDATOR_RANGE,
            [
                (
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=0, direction=BoundDirection.MIN, exclusive=False),
                ),
                (
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=150, direction=BoundDirection.MAX, exclusive=False),
                ),
            ],
            id="validator-range",
        ),
        # A custom validator's code carries no constraint.
        pytest.param(_VALIDATOR_CUSTOM, [], id="validator-custom"),
        # The `regex` code omits the regex itself.
        pytest.param(_VALIDATOR_REGEX, [], id="validator-regex"),
        pytest.param(
            _VALIDATOR_LENGTH,
            [(("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=3, max=10))],
            id="validator-length",
        ),
        pytest.param(
            _VALIDATOR_EMAIL,
            [(("email",), ObservationKind.FORMAT, FormatPayload(name="email"))],
            id="validator-email",
        ),
        pytest.param(
            _GARDE_RANGE,
            [
                (
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=150, direction=BoundDirection.MAX, exclusive=False),
                )
            ],
            id="garde-range",
        ),
        # The application wrote this message, not garde.
        pytest.param(_GARDE_CUSTOM, [], id="garde-custom"),
        pytest.param(
            _GARDE_PATTERN,
            [(("code",), ObservationKind.PATTERN, PatternPayload(regex="^[A-Z]{3}$"))],
            id="garde-pattern",
        ),
        pytest.param(
            _GARDE_LENGTH,
            [(("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=10))],
            id="garde-length",
        ),
        pytest.param(
            _GARDE_EMAIL,
            [(("email",), ObservationKind.FORMAT, FormatPayload(name="email"))],
            id="garde-email",
        ),
        pytest.param(
            'tags[1]: Validation error: length [{"min": Number(2), "value": String("a")}]\n'
            'address.zip: Validation error: range [{"exclusive_max": Number(99.5), "value": Number(100)}], '
            'Validation error: url [{"value": Number(100)}]',
            [
                (("tags", 1), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=2, max=None)),
                (
                    ("address", "zip"),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=99.5, direction=BoundDirection.MAX, exclusive=True),
                ),
                (("address", "zip"), ObservationKind.FORMAT, FormatPayload(name="uri")),
            ],
            id="validator-nested-and-multiple",
        ),
        pytest.param(
            'nickname: Validation error: required [{"value": Null}]\n'
            'code: Validation error: length [{"equal": Number(3), "value": String("ab")}]',
            [
                (("nickname",), ObservationKind.MUST_NOT_BE_BLANK, None),
                (("code",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=3, max=3)),
            ],
            id="validator-required-and-exact-length",
        ),
        pytest.param(
            "tags[0]: length is lower than 2\naddress.zip: lower than -1.5\nnickname: not set\n",
            [
                (("tags", 0), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=2, max=None)),
                (
                    ("address", "zip"),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=-1.5, direction=BoundDirection.MIN, exclusive=False),
                ),
                (("nickname",), ObservationKind.MUST_NOT_BE_BLANK, None),
            ],
            id="garde-nested-and-multiple",
        ),
    ],
)
def test_rust_parser_parse_validation_lines(ctx, case_factory, body, expected):
    assert [
        (observation.parameter_path, observation.kind, observation.payload)
        for observation in parse_observations(RustParser(), body, ctx, case_factory)
    ] == expected
