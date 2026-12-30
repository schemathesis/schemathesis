from __future__ import annotations

import json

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
from schemathesis.core.error_feedback.parsers.zod import ZodParser
from schemathesis.core.parameters import ParameterLocation
from test.core.error_feedback.parsers.helpers import located_signatures, observation_signatures, parse_observations


def _zod_envelope(*issues: dict) -> dict:
    return {"errors": list(issues)}


_ZOD_INVALID_STRING_EMAIL = _zod_envelope(
    {"validation": "email", "code": "invalid_string", "message": "Invalid email", "path": ["email"]}
)


_ZOD_INVALID_STRING_URL = _zod_envelope(
    {"validation": "url", "code": "invalid_string", "message": "Invalid url", "path": ["url"]}
)


_ZOD_INVALID_STRING_UUID = _zod_envelope(
    {"validation": "uuid", "code": "invalid_string", "message": "Invalid uuid", "path": ["token"]}
)


_ZOD_INVALID_STRING_DATETIME = _zod_envelope(
    {"validation": "datetime", "code": "invalid_string", "message": "Invalid datetime", "path": ["when"]}
)


_ZOD_INVALID_STRING_CUID = _zod_envelope(
    {"validation": "cuid", "code": "invalid_string", "message": "Invalid cuid", "path": ["id"]}
)


_ZOD_INVALID_STRING_REGEX = _zod_envelope(
    {"validation": "regex", "code": "invalid_string", "message": "Invalid", "path": ["code"]}
)


_ZOD_TOO_SMALL_STRING = _zod_envelope(
    {
        "code": "too_small",
        "minimum": 3,
        "type": "string",
        "inclusive": True,
        "exact": False,
        "message": "String must contain at least 3 character(s)",
        "path": ["name"],
    }
)


_ZOD_TOO_BIG_STRING = _zod_envelope(
    {
        "code": "too_big",
        "maximum": 5,
        "type": "string",
        "inclusive": True,
        "exact": False,
        "message": "String must contain at most 5 character(s)",
        "path": ["name"],
    }
)


_ZOD_TOO_SMALL_NUMBER_INCLUSIVE = _zod_envelope(
    {
        "code": "too_small",
        "minimum": 0,
        "type": "number",
        "inclusive": True,
        "exact": False,
        "message": "Number must be greater than or equal to 0",
        "path": ["age"],
    }
)


_ZOD_TOO_BIG_NUMBER_INCLUSIVE = _zod_envelope(
    {
        "code": "too_big",
        "maximum": 130,
        "type": "number",
        "inclusive": True,
        "exact": False,
        "message": "Number must be less than or equal to 130",
        "path": ["age"],
    }
)


_ZOD_TOO_SMALL_NUMBER_EXCLUSIVE = _zod_envelope(
    {
        "code": "too_small",
        "minimum": 0,
        "type": "number",
        "inclusive": False,
        "exact": False,
        "message": "Number must be greater than 0",
        "path": ["score"],
    }
)


_ZOD_TOO_BIG_NUMBER_EXCLUSIVE = _zod_envelope(
    {
        "code": "too_big",
        "maximum": 100,
        "type": "number",
        "inclusive": False,
        "exact": False,
        "message": "Number must be less than 100",
        "path": ["score"],
    }
)


_ZOD_TOO_SMALL_ARRAY = _zod_envelope(
    {
        "code": "too_small",
        "minimum": 1,
        "type": "array",
        "inclusive": True,
        "exact": False,
        "message": "Array must contain at least 1 element(s)",
        "path": ["tags"],
    }
)


_ZOD_TOO_BIG_ARRAY = _zod_envelope(
    {
        "code": "too_big",
        "maximum": 2,
        "type": "array",
        "inclusive": True,
        "exact": False,
        "message": "Array must contain at most 2 element(s)",
        "path": ["tags"],
    }
)


_ZOD_INVALID_TYPE_STRING = _zod_envelope(
    {
        "code": "invalid_type",
        "expected": "string",
        "received": "number",
        "path": ["name"],
        "message": "Expected string, received number",
    }
)


_ZOD_INVALID_TYPE_NUMBER = _zod_envelope(
    {
        "code": "invalid_type",
        "expected": "number",
        "received": "string",
        "path": ["age"],
        "message": "Expected number, received string",
    }
)


_ZOD_INVALID_TYPE_BOOLEAN = _zod_envelope(
    {
        "code": "invalid_type",
        "expected": "boolean",
        "received": "string",
        "path": ["flag"],
        "message": "Expected boolean, received string",
    }
)


_ZOD_INVALID_TYPE_REQUIRED = _zod_envelope(
    {
        "code": "invalid_type",
        "expected": "string",
        "received": "undefined",
        "path": ["name"],
        "message": "Required",
    }
)


_ZOD_ROOT_BODY_REQUIRED = _zod_envelope(
    {
        "code": "invalid_type",
        "expected": "object",
        "received": "undefined",
        "path": [],
        "message": "Required",
    }
)


_ZOD_INVALID_ENUM_VALUE = _zod_envelope(
    {
        "received": "superuser",
        "code": "invalid_enum_value",
        "options": ["admin", "user", "guest"],
        "path": ["role"],
        "message": "Invalid enum value. Expected 'admin' | 'user' | 'guest', received 'superuser'",
    }
)


_ZOD_INVALID_DATE = _zod_envelope({"code": "invalid_date", "path": ["when"], "message": "Invalid date"})


_ZOD_NESTED_PATH = _zod_envelope(
    {"validation": "email", "code": "invalid_string", "message": "Invalid email", "path": ["user", "email"]}
)


_ZOD_LIST_ELEMENT_PATH = _zod_envelope(
    {
        "code": "too_small",
        "minimum": 2,
        "type": "string",
        "inclusive": True,
        "exact": False,
        "message": "String must contain at least 2 character(s)",
        "path": ["tags", 0],
    }
)


_ZOD_CUSTOM_REFINEMENT = _zod_envelope({"code": "custom", "message": "too short", "path": ["password"]})


_ZOD_MULTI_FIELD = _zod_envelope(
    {"validation": "email", "code": "invalid_string", "message": "Invalid email", "path": ["email"]},
    {
        "code": "too_small",
        "minimum": 0,
        "type": "number",
        "inclusive": True,
        "exact": False,
        "message": "Number must be greater than or equal to 0",
        "path": ["age"],
    },
    {
        "code": "too_small",
        "minimum": 2,
        "type": "string",
        "inclusive": True,
        "exact": False,
        "message": "String must contain at least 2 character(s)",
        "path": ["name"],
    },
)


_ZOD_ALT_KEY = {"issues": _ZOD_INVALID_STRING_EMAIL["errors"]}


_ZOD_HONO_VALIDATOR = {
    "success": False,
    "error": {"issues": _ZOD_INVALID_STRING_EMAIL["errors"], "name": "ZodError"},
}


_ZOD_EXPRESS_MIDDLEWARE = [
    {"type": "Body", "errors": {"issues": _ZOD_INVALID_STRING_EMAIL["errors"], "name": "ZodError"}}
]


# Captured from a running Hono 5.0.1 app with @hono/zod-validator 0.9.1 and zod 4.6.7: issues arrive JSON-encoded.
def _hono_zod4(*issues: dict) -> dict:
    return {"success": False, "error": {"name": "ZodError", "message": json.dumps(list(issues), indent=2)}}


_HONO_ZOD4_MISSING_REQUIRED = _hono_zod4(
    {
        "expected": "string",
        "code": "invalid_type",
        "path": ["name"],
        "message": "Invalid input: expected string, received undefined",
    }
)


_HONO_ZOD4_WRONG_TYPE = _hono_zod4(
    {
        "expected": "number",
        "code": "invalid_type",
        "path": ["age"],
        "message": "Invalid input: expected number, received string",
    }
)


_HONO_ZOD4_OUT_OF_RANGE = _hono_zod4(
    {
        "origin": "number",
        "code": "too_big",
        "maximum": 150,
        "inclusive": True,
        "path": ["age"],
        "message": "Too big: expected number to be <=150",
    }
)


_HONO_ZOD4_BAD_ENUM = _hono_zod4(
    {
        "code": "invalid_value",
        "values": ["admin", "user"],
        "path": ["role"],
        "message": 'Invalid option: expected one of "admin"|"user"',
    }
)


_HONO_ZOD4_BAD_PATTERN = _hono_zod4(
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "regex",
        "pattern": "/^[A-Z]{3}$/",
        "path": ["code"],
        "message": "Invalid string: must match pattern /^[A-Z]{3}$/",
    }
)


_HONO_ZOD4_UNKNOWN_FIELD = _hono_zod4(
    {"code": "unrecognized_keys", "keys": ["extra"], "path": [], "message": 'Unrecognized key: "extra"'}
)

_HONO_ZOD4_NESTED_UNKNOWN_FIELD = _hono_zod4(
    {"code": "unrecognized_keys", "keys": ["extra"], "path": ["address"], "message": 'Unrecognized key: "extra"'}
)


_HONO_ZOD4_TOO_LONG = _hono_zod4(
    {
        "origin": "string",
        "code": "too_big",
        "maximum": 10,
        "inclusive": True,
        "path": ["name"],
        "message": "Too big: expected string to have <=10 characters",
    }
)


_HONO_ZOD4_BAD_FORMAT = _hono_zod4(
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "email",
        "pattern": "/^(?:[A-Za-z0-9_'+\\-]+\\.)*[A-Za-z0-9_'+\\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\\-]*\\.)+[A-Za-z]{2,}$/",
        "path": ["email"],
        "message": "Invalid email address",
    }
)


_HONO_ZOD4_BAD_STANDARD_FORMATS = _hono_zod4(
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "date",
        "pattern": "/^(?:(?:\\d\\d[2468][048]|\\d\\d[13579][26]|\\d\\d0[48]|[02468][048]00|[13579][26]00)-02-29|\\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\\d|30)|(?:02)-(?:0[1-9]|1\\d|2[0-8])))$/",
        "path": ["arrival"],
        "message": "Invalid ISO date",
    },
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "duration",
        "pattern": "/^P(?:(\\d+W)|(?!.*W)(?=\\d|T\\d)(\\d+Y)?(\\d+M)?(\\d+D)?(T(?=\\d)(\\d+H)?(\\d+M)?(\\d+([.,]\\d+)?S)?)?)$/",
        "path": ["duration"],
        "message": "Invalid ISO duration",
    },
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "ipv4",
        "pattern": "/^(?:(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])$/",
        "path": ["ipv4"],
        "message": "Invalid IPv4 address",
    },
    {"code": "invalid_format", "format": "ipv6", "path": ["ipv6"], "message": "Invalid IPv6 address"},
    {
        "origin": "string",
        "code": "invalid_format",
        "format": "guid",
        "pattern": "/^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/",
        "path": ["guid"],
        "message": "Invalid GUID",
    },
    {"code": "invalid_format", "format": "base64", "path": ["base64"], "message": "Invalid base64-encoded string"},
    {"code": "invalid_format", "format": "hostname", "path": ["hostname"], "message": "Invalid hostname"},
)


_HONO_ZOD4_BODIES = [
    pytest.param(_HONO_ZOD4_MISSING_REQUIRED, id="hono-zod4-missing-required"),
    pytest.param(_HONO_ZOD4_WRONG_TYPE, id="hono-zod4-wrong-type"),
    pytest.param(_HONO_ZOD4_OUT_OF_RANGE, id="hono-zod4-out-of-range"),
    pytest.param(_HONO_ZOD4_BAD_ENUM, id="hono-zod4-bad-enum"),
    pytest.param(_HONO_ZOD4_BAD_PATTERN, id="hono-zod4-bad-pattern"),
    pytest.param(_HONO_ZOD4_UNKNOWN_FIELD, id="hono-zod4-unknown-field"),
    pytest.param(_HONO_ZOD4_TOO_LONG, id="hono-zod4-too-long"),
    pytest.param(_HONO_ZOD4_BAD_FORMAT, id="hono-zod4-bad-format"),
]


_ZOD_ACCEPTED_BODIES = [
    pytest.param(_ZOD_INVALID_STRING_EMAIL, id="invalid-string-email"),
    pytest.param(_ZOD_INVALID_STRING_URL, id="invalid-string-url"),
    pytest.param(_ZOD_INVALID_STRING_UUID, id="invalid-string-uuid"),
    pytest.param(_ZOD_INVALID_STRING_DATETIME, id="invalid-string-datetime"),
    pytest.param(_ZOD_INVALID_STRING_CUID, id="invalid-string-cuid"),
    pytest.param(_ZOD_INVALID_STRING_REGEX, id="invalid-string-regex"),
    pytest.param(_ZOD_TOO_SMALL_STRING, id="too-small-string"),
    pytest.param(_ZOD_TOO_BIG_STRING, id="too-big-string"),
    pytest.param(_ZOD_TOO_SMALL_NUMBER_INCLUSIVE, id="too-small-number-inclusive"),
    pytest.param(_ZOD_TOO_BIG_NUMBER_INCLUSIVE, id="too-big-number-inclusive"),
    pytest.param(_ZOD_TOO_SMALL_NUMBER_EXCLUSIVE, id="too-small-number-exclusive"),
    pytest.param(_ZOD_TOO_BIG_NUMBER_EXCLUSIVE, id="too-big-number-exclusive"),
    pytest.param(_ZOD_TOO_SMALL_ARRAY, id="too-small-array"),
    pytest.param(_ZOD_TOO_BIG_ARRAY, id="too-big-array"),
    pytest.param(_ZOD_INVALID_TYPE_STRING, id="invalid-type-string"),
    pytest.param(_ZOD_INVALID_TYPE_NUMBER, id="invalid-type-number"),
    pytest.param(_ZOD_INVALID_TYPE_BOOLEAN, id="invalid-type-boolean"),
    pytest.param(_ZOD_INVALID_TYPE_REQUIRED, id="invalid-type-required"),
    pytest.param(_ZOD_ROOT_BODY_REQUIRED, id="root-body-required"),
    pytest.param(_ZOD_INVALID_ENUM_VALUE, id="invalid-enum-value"),
    pytest.param(_ZOD_INVALID_DATE, id="invalid-date"),
    pytest.param(_ZOD_NESTED_PATH, id="nested-path"),
    pytest.param(_ZOD_LIST_ELEMENT_PATH, id="list-element-path"),
    pytest.param(_ZOD_CUSTOM_REFINEMENT, id="custom-refinement"),
    pytest.param(_ZOD_MULTI_FIELD, id="multi-field"),
    pytest.param(_ZOD_ALT_KEY, id="alt-issues-key"),
    pytest.param(_ZOD_HONO_VALIDATOR, id="hono-zod-validator"),
    pytest.param(_ZOD_EXPRESS_MIDDLEWARE, id="zod-express-middleware"),
    *_HONO_ZOD4_BODIES,
]


@pytest.mark.parametrize("body", _ZOD_ACCEPTED_BODIES)
def test_zod_parser_can_parse_recognises_envelope(body):
    assert ZodParser().can_parse(body=body) is True


@pytest.mark.parametrize(
    "body",
    [
        {},
        None,
        "",
        [],
        {"errors": []},
        {"errors": "not a list"},
        {"errors": [{"field": "x", "defaultMessage": "must not be null"}]},
        {"errors": [{"path": ["email"]}]},
        {"errors": [{"code": "invalid_string"}]},
        {"name": ["This field is required."]},
        {"detail": [{"loc": ["body", "email"], "msg": "field required"}]},
        {"message": "The given data was invalid.", "errors": {"email": ["The email field is required."]}},
        {
            "type": "https://tools.ietf.org/html/rfc9110#section-15.5.1",
            "title": "validation",
            "status": 400,
            "errors": {"Email": ["The Email field is required."]},
        },
        {"success": False, "error": {"name": "ZodError", "message": "Validation failed"}},
        {"success": False, "error": {"name": "ZodError", "message": "[body] Validation failed"}},
        {"success": False, "error": {"name": "Error", "message": _HONO_ZOD4_WRONG_TYPE["error"]["message"]}},
    ],
    ids=[
        "empty-dict",
        "none",
        "empty-string",
        "empty-list",
        "errors-empty-list",
        "errors-not-a-list",
        "spring-field-default-message",
        "issue-without-code",
        "issue-without-path",
        "drf",
        "pydantic",
        "laravel",
        "aspnet",
        "error-message-not-json",
        "error-message-opens-like-json",
        "error-message-not-zod-error",
    ],
)
def test_zod_parser_can_parse_rejects_non_zod_bodies(body):
    assert ZodParser().can_parse(body=body) is False


@pytest.mark.parametrize(
    ("method", "path", "body", "expected"),
    [
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_STRING_EMAIL,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("email",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="invalid-string-email",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_STRING_URL,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("url",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="uri"),
                ),
            ),
            id="invalid-string-url",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_STRING_UUID,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("token",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="uuid"),
                ),
            ),
            id="invalid-string-uuid",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_STRING_DATETIME,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("when",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="date-time"),
                ),
            ),
            id="invalid-string-datetime",
        ),
        pytest.param("post", "/api/users", _ZOD_INVALID_STRING_CUID, (), id="invalid-string-cuid-dropped"),
        pytest.param("post", "/api/users", _ZOD_INVALID_STRING_REGEX, (), id="invalid-string-regex-dropped"),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_SMALL_STRING,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("name",),
                    ObservationKind.SIZE_BOUND,
                    SizeBoundPayload(min=3, max=None),
                ),
            ),
            id="too-small-string",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_BIG_STRING,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("name",),
                    ObservationKind.SIZE_BOUND,
                    SizeBoundPayload(min=None, max=5),
                ),
            ),
            id="too-big-string",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_SMALL_NUMBER_INCLUSIVE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=False),
                ),
            ),
            id="too-small-number-inclusive",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_BIG_NUMBER_INCLUSIVE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=130.0, direction=BoundDirection.MAX, exclusive=False),
                ),
            ),
            id="too-big-number-inclusive",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_SMALL_NUMBER_EXCLUSIVE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("score",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=True),
                ),
            ),
            id="too-small-number-exclusive",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_BIG_NUMBER_EXCLUSIVE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("score",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=100.0, direction=BoundDirection.MAX, exclusive=True),
                ),
            ),
            id="too-big-number-exclusive",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_SMALL_ARRAY,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("tags",),
                    ObservationKind.SIZE_BOUND,
                    SizeBoundPayload(min=1, max=None),
                ),
            ),
            id="too-small-array",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_TOO_BIG_ARRAY,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("tags",),
                    ObservationKind.SIZE_BOUND,
                    SizeBoundPayload(min=None, max=2),
                ),
            ),
            id="too-big-array",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_TYPE_STRING,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("name",),
                    ObservationKind.TYPE_MISMATCH,
                    TypeMismatchPayload(type_name="string"),
                ),
            ),
            id="invalid-type-string",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_TYPE_NUMBER,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("age",),
                    ObservationKind.TYPE_MISMATCH,
                    TypeMismatchPayload(type_name="number"),
                ),
            ),
            id="invalid-type-number",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_TYPE_BOOLEAN,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("flag",),
                    ObservationKind.TYPE_MISMATCH,
                    TypeMismatchPayload(type_name="boolean"),
                ),
            ),
            id="invalid-type-boolean",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_TYPE_REQUIRED,
            (("POST /api/users", ParameterLocation.BODY, ("name",), ObservationKind.MUST_NOT_BE_BLANK, None),),
            id="invalid-type-required",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_ROOT_BODY_REQUIRED,
            (("POST /api/users", ParameterLocation.BODY, (), ObservationKind.MUST_NOT_BE_BLANK, None),),
            id="root-body-required",
        ),
        pytest.param(
            "get",
            "/api/users",
            _ZOD_ROOT_BODY_REQUIRED,
            (),
            id="root-body-required-get-dropped",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_ENUM_VALUE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("role",),
                    ObservationKind.ENUM,
                    EnumPayload(values=("admin", "user", "guest")),
                ),
            ),
            id="invalid-enum-value",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_INVALID_DATE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("when",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="date-time"),
                ),
            ),
            id="invalid-date",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_NESTED_PATH,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("user", "email"),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="nested-path",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_LIST_ELEMENT_PATH,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("tags", 0),
                    ObservationKind.SIZE_BOUND,
                    SizeBoundPayload(min=2, max=None),
                ),
            ),
            id="list-element-path",
        ),
        pytest.param("post", "/api/users", _ZOD_CUSTOM_REFINEMENT, (), id="custom-refinement-dropped"),
        pytest.param(
            "get",
            "/api/users",
            _ZOD_INVALID_STRING_EMAIL,
            (
                (
                    "GET /api/users",
                    ParameterLocation.QUERY,
                    ("email",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="get-routes-to-query-location",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_ALT_KEY,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("email",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="alt-issues-key",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_HONO_VALIDATOR,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("email",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="hono-zod-validator",
        ),
        pytest.param(
            "post",
            "/api/users",
            _ZOD_EXPRESS_MIDDLEWARE,
            (
                (
                    "POST /api/users",
                    ParameterLocation.BODY,
                    ("email",),
                    ObservationKind.FORMAT,
                    FormatPayload(name="email"),
                ),
            ),
            id="zod-express-middleware",
        ),
    ],
)
def test_zod_parser_parse(ctx, method, path, body, expected, case_factory):
    observations = parse_observations(ZodParser(), body, ctx, case_factory, method=method, path=path)
    assert located_signatures(observations) == expected


def test_zod_parser_parse_multi_field(ctx, case_factory):
    observations = parse_observations(ZodParser(), _ZOD_MULTI_FIELD, ctx, case_factory)
    assert observation_signatures(observations) == sorted(
        [
            (("email",), ObservationKind.FORMAT, FormatPayload(name="email")),
            (
                ("age",),
                ObservationKind.NUMERIC_BOUND,
                NumericBoundPayload(bound=0.0, direction=BoundDirection.MIN, exclusive=False),
            ),
            (("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=2, max=None)),
        ]
    )


def test_zod_parser_skips_issue_with_non_list_path(ctx, case_factory):
    body = _zod_envelope(
        {"validation": "email", "code": "invalid_string", "message": "Invalid email", "path": ["email"]},
        {"validation": "url", "code": "invalid_string", "message": "Invalid url", "path": "url"},
    )

    observations = parse_observations(ZodParser(), body, ctx, case_factory)

    assert observation_signatures(observations) == [(("email",), ObservationKind.FORMAT, FormatPayload(name="email"))]


@pytest.mark.parametrize(
    "issue",
    [
        {"code": "too_small", "type": "string", "minimum": "three", "path": ["name"]},
        {"code": "too_small", "type": "object", "minimum": 1, "path": ["meta"]},
        {"code": "too_small", "type": "string", "minimum": True, "path": ["name"]},
        {"code": "too_big", "type": "string", "maximum": "five", "path": ["name"]},
        {"code": "too_big", "type": "object", "maximum": 1, "path": ["meta"]},
        {"code": "invalid_type", "received": "string", "path": ["x"]},
        {"code": "invalid_enum_value", "options": [], "path": ["role"]},
        {"code": "invalid_enum_value", "options": [1, 2], "path": ["role"]},
        {"code": "invalid_string", "validation": "ip", "path": ["addr"]},
        {"code": "completely_unknown", "path": ["x"]},
        {"code": "invalid_type", "received": "string", "expected": True, "path": ["x"]},
        {"code": "invalid_string", "validation": "email", "path": []},
        {"code": "invalid_string", "validation": "email", "path": [True]},
        {"code": "invalid_string", "validation": "email", "path": [None]},
        {"code": "invalid_value", "values": [1, 2], "path": ["level"]},
        {"code": "invalid_format", "format": "regex", "path": ["code"]},
        {"code": "invalid_format", "format": "time", "path": ["opens_at"]},
        {"code": "unrecognized_keys", "keys": [], "path": []},
    ],
    ids=[
        "too-small-non-numeric-minimum",
        "too-small-unknown-type",
        "too-small-bool-minimum",
        "too-big-non-numeric-maximum",
        "too-big-unknown-type",
        "invalid-type-without-expected",
        "invalid-enum-empty-options",
        "invalid-enum-non-string-options",
        "invalid-string-unmapped-validation",
        "unknown-code",
        "invalid-type-non-string-expected",
        "empty-path",
        "bool-path-segment",
        "none-path-segment",
        "invalid-value-non-string-values",
        "invalid-format-regex-without-pattern",
        "invalid-format-unmapped",
        "unrecognized-keys-empty",
    ],
)
def test_zod_parser_parse_drops_malformed_issue(ctx, issue, case_factory):
    body = {"errors": [issue, {"code": "invalid_string", "validation": "email", "path": ["seed"]}]}
    actual = parse_observations(ZodParser(), body, ctx, case_factory)
    actual_paths = tuple(o.parameter_path for o in actual)
    assert actual_paths == (("seed",),)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            _HONO_ZOD4_MISSING_REQUIRED, [(("name",), ObservationKind.MUST_NOT_BE_BLANK, None)], id="missing-required"
        ),
        pytest.param(
            _HONO_ZOD4_WRONG_TYPE,
            [(("age",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="number"))],
            id="wrong-type",
        ),
        pytest.param(
            _HONO_ZOD4_OUT_OF_RANGE,
            [
                (
                    ("age",),
                    ObservationKind.NUMERIC_BOUND,
                    NumericBoundPayload(bound=150, direction=BoundDirection.MAX, exclusive=False),
                )
            ],
            id="out-of-range",
        ),
        pytest.param(
            _HONO_ZOD4_BAD_ENUM,
            [(("role",), ObservationKind.ENUM, EnumPayload(values=("admin", "user")))],
            id="bad-enum",
        ),
        pytest.param(
            _HONO_ZOD4_BAD_PATTERN,
            [(("code",), ObservationKind.PATTERN, PatternPayload(regex="^[A-Z]{3}$"))],
            id="bad-pattern",
        ),
        pytest.param(
            _HONO_ZOD4_UNKNOWN_FIELD,
            [
                ((), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None),
                (("extra",), ObservationKind.UNEXPECTED_PROPERTY, None),
            ],
            id="unknown-field",
        ),
        pytest.param(
            _HONO_ZOD4_NESTED_UNKNOWN_FIELD,
            [(("address",), ObservationKind.FORBIDS_ADDITIONAL_PROPERTIES, None)],
            id="nested-unknown-field",
        ),
        pytest.param(
            _HONO_ZOD4_TOO_LONG,
            [(("name",), ObservationKind.SIZE_BOUND, SizeBoundPayload(min=None, max=10))],
            id="too-long",
        ),
        pytest.param(
            _HONO_ZOD4_BAD_FORMAT,
            [(("email",), ObservationKind.FORMAT, FormatPayload(name="email"))],
            id="bad-format",
        ),
        pytest.param(
            _HONO_ZOD4_BAD_STANDARD_FORMATS,
            [
                (("arrival",), ObservationKind.FORMAT, FormatPayload(name="date")),
                (("base64",), ObservationKind.FORMAT, FormatPayload(name="byte")),
                (("duration",), ObservationKind.FORMAT, FormatPayload(name="duration")),
                (("guid",), ObservationKind.FORMAT, FormatPayload(name="uuid")),
                (("hostname",), ObservationKind.FORMAT, FormatPayload(name="hostname")),
                (("ipv4",), ObservationKind.FORMAT, FormatPayload(name="ipv4")),
                (("ipv6",), ObservationKind.FORMAT, FormatPayload(name="ipv6")),
            ],
            id="bad-standard-formats",
        ),
    ],
)
def test_zod_parser_reads_hono_zod4_rejections(ctx, case_factory, body, expected):
    assert observation_signatures(parse_observations(ZodParser(), body, ctx, case_factory)) == expected


def test_zod_parser_skips_regex_with_flags(ctx, case_factory):
    body = _hono_zod4(
        {"origin": "string", "code": "invalid_format", "format": "regex", "pattern": "/^[a-z]+$/i", "path": ["code"]}
    )
    assert parse_observations(ZodParser(), body, ctx, case_factory) == ()
