from __future__ import annotations

import pytest

from schemathesis.core.error_feedback import (
    BoundDirection,
    DateTimeShape,
    DateTimeShapePayload,
    EnumPayload,
    FormatPayload,
    NumericBoundPayload,
    Observation,
    ObservationKind,
    TypeMismatchPayload,
)
from schemathesis.core.error_feedback.parsers.jackson import JacksonParser
from schemathesis.core.error_feedback.parsers.spring import SpringParser
from schemathesis.core.parameters import ParameterLocation
from test.core.error_feedback.parsers.helpers import parse_observations


@pytest.mark.parametrize(
    "source",
    ["Object", "Array"],
    ids=["object-source", "array-source"],
)
def test_jackson_parser_extracts_type_mismatch_for_object_or_array_source(source, ctx, case_factory):
    body = {
        "message": (
            f"JSON parse error: Cannot deserialize value of type `java.lang.String` "
            f"from {source} value (token `JsonToken.START_{source.upper()}`) "
            f'(through reference chain: AirportRequest["cityName"])'
        ),
    }
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.location, o.kind, o.payload) for o in observations] == [
        (
            ("cityName",),
            ParameterLocation.BODY,
            ObservationKind.TYPE_MISMATCH,
            TypeMismatchPayload(type_name="java.lang.String"),
        ),
    ]


_DATE_TIME_FORMAT_OBSERVATIONS = [
    (("departureTime",), ParameterLocation.BODY, ObservationKind.FORMAT, FormatPayload(name="date-time")),
]


def _shape_observation(shape):
    payload = DateTimeShapePayload(shape=shape)
    return [(("departureTime",), ParameterLocation.BODY, ObservationKind.DATE_TIME_SHAPE, payload)]


@pytest.mark.parametrize(
    "rejected_value, reason, body, expected",
    [
        pytest.param(
            "tomorrow",
            " at index 0",
            {"departureTime": "tomorrow"},
            _DATE_TIME_FORMAT_OBSERVATIONS,
            id="not-a-date",
        ),
        pytest.param(
            "2000-01-01T00:00:00Z",
            ", unparsed text found at index 19",
            {"departureTime": "2000-01-01T00:00:00Z"},
            _shape_observation(DateTimeShape.ZONELESS),
            id="zone-refused",
        ),
        pytest.param(
            "2000-01-01T00:00:00.5+01:00",
            ", unparsed text found at index 21",
            {"departureTime": "2000-01-01T00:00:00.5+01:00"},
            _shape_observation(DateTimeShape.ZONELESS),
            id="zone-refused-after-fraction",
        ),
        pytest.param(
            "2000-01-01T00:00:00Z",
            " at index 10",
            {"departureTime": "2000-01-01T00:00:00Z"},
            _shape_observation(DateTimeShape.ZONELESS_SPACED),
            id="separator-refused",
        ),
        # The server appends midnight itself, so it expects a plain date.
        pytest.param(
            "2000-01-01T00:00:00ZT00:00:00",
            ", unparsed text found at index 19",
            {"departureTime": "2000-01-01T00:00:00Z"},
            _shape_observation(DateTimeShape.DATE),
            id="midnight-appended-to-date-time",
        ),
        pytest.param(
            "2000-13-01T00:00:00",
            ": Invalid value for MonthOfYear (valid values 1 - 12): 13",
            {"departureTime": "2000-13-01"},
            _shape_observation(DateTimeShape.DATE),
            id="midnight-appended-to-date",
        ),
        pytest.param(
            "9999-12-31",
            "",
            {"departureTime": "2000-01-01T00:00:00Z"},
            [],
            id="rejected-value-not-in-body-no-suffix",
        ),
        pytest.param(
            "9999-12-31T00:00:00",
            "",
            {"departureTime": "2000-01-01T00:00:00Z"},
            [],
            id="rejected-value-not-in-body-with-suffix",
        ),
    ],
)
def test_jackson_parser_extracts_date_parse_shape(rejected_value, reason, body, expected, ctx, case_factory):
    response_body = {"message": f"JSON parse error: Text '{rejected_value}' could not be parsed{reason}"}
    operation = ctx.openapi.load_operation("POST /api/v1/flights/search")
    case = case_factory(operation=operation, body=body)
    observations = JacksonParser().parse(operation=operation, body=response_body, case=case)
    assert [(o.parameter_path, o.location, o.kind, o.payload) for o in observations] == expected


@pytest.mark.parametrize(
    "type_name, sent, reason, shape",
    [
        ("LocalDateTime", "2000-01-01T00:00:00Z", ", unparsed text found at index 19", DateTimeShape.ZONELESS),
        ("LocalDateTime", "2000-01-01T00:00:00Z", " at index 10", DateTimeShape.ZONELESS_SPACED),
        # The value ends there, so nothing says which separator is right.
        ("LocalDateTime", "2000-01-01", " at index 10", None),
        ("LocalDateTime", "abc", " at index 0", None),
        ("LocalDate", "2000-01-01", " at index 2", DateTimeShape.DAY_FIRST_DATE),
        ("LocalDate", "2000-01-01T00:00:00Z", " at index 2", DateTimeShape.DAY_FIRST_DATE),
        ("LocalDateTime", "2000-01-01T00:00:00Z", " at index 2", DateTimeShape.DAY_FIRST_DATE_TIME),
        # Two digits came first already, so the separators or the order are wrong.
        ("LocalDate", "01/01/2000", " at index 2", None),
    ],
    ids=[
        "zone-refused",
        "separator-refused",
        "date-only",
        "not-a-date",
        "day-first",
        "day-first-sent-with-time",
        "day-first-with-time",
        "day-first-sent",
    ],
)
def test_jackson_parser_reads_date_shape_from_plain_text(type_name, sent, reason, shape, ctx, case_factory):
    # Every date field holds the same value, so only the reference chain tells them apart.
    body = (
        f'JSON parse error: Cannot deserialize value of type `java.time.{type_name}` from String "{sent}": '
        f"Failed to deserialize java.time.{type_name}: (java.time.format.DateTimeParseException) "
        f"Text '{sent}' could not be parsed{reason}\n"
        " at [Source: (org.springframework.util.StreamUtils$NonClosingInputStream); line: 1, column: 43] "
        '(through reference chain: web.request.CreateReservationRequest["reservationFrom"])'
    )
    operation = ctx.openapi.load_operation("POST /api/reservation")
    case = case_factory(operation=operation, body={"reservationFrom": sent, "reservationTo": sent})
    parser = JacksonParser()
    assert parser.can_parse(body=body)
    expected = [(ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=f"java.time.{type_name}"))]
    if shape is not None:
        expected.append((ObservationKind.DATE_TIME_SHAPE, DateTimeShapePayload(shape=shape)))
    observations = parser.parse(operation=operation, body=body, case=case)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (("reservationFrom",), kind, payload) for kind, payload in expected
    ]


def test_pipeline_falls_through_to_jackson_for_empty_field_errors_envelope(ctx, case_factory):
    # Spring yields nothing for an empty `fieldErrors`, so the pipeline falls through to Jackson's top-level `message`.
    body = {
        "message": (
            "JSON parse error: Cannot deserialize instance of `java.lang.String` "
            'out of START_OBJECT token; (through reference chain: market.dto.CreditCardDTO["ccNumber"])'
        ),
        "description": "uri=/customer/cart/pay",
        "entityName": None,
        "fieldErrors": [],
    }
    operation = ctx.openapi.load_operation("POST /api/users")
    case = case_factory()
    spring_observations = SpringParser().parse(operation=operation, body=body, case=case)
    jackson_observations = JacksonParser().parse(operation=operation, body=body, case=case)
    assert spring_observations == ()
    assert [(o.parameter_path, o.kind, o.payload) for o in jackson_observations] == [
        (("ccNumber",), ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name="java.lang.String")),
    ]


_JACKSON_LOCAL_DATE = (
    'JSON parse error: Cannot deserialize value of type `java.time.LocalDate` from String "dd-MM-yyyy" '
    'through reference chain: User["hire_date"]'
)


_JACKSON_LOCAL_DATETIME = (
    'Cannot deserialize value of type `java.time.LocalDateTime` from String "now" '
    'through reference chain: Event["startedAt"]'
)


_JACKSON_UUID = (
    'Cannot deserialize value of type `java.util.UUID` from String "abc" through reference chain: Token["id"]'
)


_JACKSON_NESTED_CHAIN = (
    'Cannot deserialize value of type `java.time.LocalDate` from String "x" '
    'through reference chain: Owner["address"]->Address["created_on"]'
)


_JACKSON_INNER_CLASS = (
    'Cannot deserialize value of type `java.util.Map$Entry` from String "x" through reference chain: User["meta"]'
)


_JACKSON_GENERIC_TYPE = (
    'Cannot deserialize value of type `java.util.List<java.lang.Integer>` from String "x" '
    'through reference chain: User["scores"]'
)


# Pre-2.10 wording: bare type, no backticks, "Can not" verb form.
_JACKSON_LEGACY_LOCAL_DATE = (
    "Can not deserialize instance of java.time.LocalDate out of VALUE_STRING token "
    'through reference chain: User["hire_date"]'
)


_JACKSON_LEGACY_UUID = (
    'Can not deserialize instance of java.util.UUID out of VALUE_STRING token through reference chain: Token["id"]'
)


# A bare `[N]` in the chain marks a list element; the walker needs it to take the `items` branch.
_JACKSON_ARRAY_ELEMENT = (
    'Cannot deserialize value of type `java.time.LocalDate` from String "x" '
    'through reference chain: User["addresses"]->java.util.ArrayList[0]->Address["created_on"]'
)


# Non-String sources use "instance of" and name the source token in place of a quoted String.
_JACKSON_NON_STRING_SOURCE = (
    "JSON parse error: Cannot deserialize instance of `java.util.Date` out of START_OBJECT token; "
    "nested exception is com.fasterxml.jackson.databind.exc.MismatchedInputException: "
    "Cannot deserialize instance of `java.util.Date` out of START_OBJECT token "
    'through reference chain: Patient["checkin"]'
)


_JACKSON_NON_STRING_ARRAY_SOURCE = (
    "Cannot deserialize instance of `java.lang.Integer` out of START_ARRAY token "
    'through reference chain: Order["quantity"]'
)


# An enum failure names the Java type and the accepted values, so the parser emits both observations.
_JACKSON_ENUM_USERTYPE = (
    "JSON parse error: Cannot deserialize value of type "
    '`com.example.demo.auth.model.enums.UserType` from String "AAA": '
    "not one of the values accepted for Enum class: [USER, ADMIN] "
    'through reference chain: RegisterRequest["userType"]'
)


_JACKSON_ENUM_BARE = (
    "not one of the values accepted for Enum class: [PENDING, ACTIVE, ARCHIVED] "
    'through reference chain: Subscription["status"]'
)


@pytest.mark.parametrize(
    "carrier_key, message, expected_path, expected_type",
    [
        ("msg", _JACKSON_LOCAL_DATE, ("hire_date",), "java.time.LocalDate"),
        ("message", _JACKSON_LOCAL_DATETIME, ("startedAt",), "java.time.LocalDateTime"),
        ("error", _JACKSON_UUID, ("id",), "java.util.UUID"),
        ("detail", _JACKSON_NESTED_CHAIN, ("address", "created_on"), "java.time.LocalDate"),
        ("msg", _JACKSON_INNER_CLASS, ("meta",), "java.util.Map$Entry"),
        ("msg", _JACKSON_GENERIC_TYPE, ("scores",), "java.util.List<java.lang.Integer>"),
        ("msg", _JACKSON_LEGACY_LOCAL_DATE, ("hire_date",), "java.time.LocalDate"),
        ("detail", _JACKSON_LEGACY_UUID, ("id",), "java.util.UUID"),
        ("msg", _JACKSON_ARRAY_ELEMENT, ("addresses", 0, "created_on"), "java.time.LocalDate"),
        ("message", _JACKSON_NON_STRING_SOURCE, ("checkin",), "java.util.Date"),
        ("message", _JACKSON_NON_STRING_ARRAY_SOURCE, ("quantity",), "java.lang.Integer"),
    ],
    ids=[
        "msg-localdate",
        "message-localdatetime",
        "error-uuid",
        "detail-nested-chain",
        "inner-class-name",
        "generic-type-name",
        "legacy-pre-2.10-localdate",
        "legacy-pre-2.10-uuid",
        "array-element-failure",
        "non-string-object-source",
        "non-string-array-source",
    ],
)
def test_jackson_parser_extracts_observations(carrier_key, message, expected_path, expected_type, ctx, case_factory):
    body = {carrier_key: message}
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (expected_path, ObservationKind.TYPE_MISMATCH, TypeMismatchPayload(type_name=expected_type)),
    ]


def test_jackson_parser_emits_both_type_and_enum_for_enum_message(ctx, case_factory):
    body = {"msg": _JACKSON_ENUM_USERTYPE}
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [(o.kind, o.payload) for o in observations] == [
        (
            ObservationKind.TYPE_MISMATCH,
            TypeMismatchPayload(type_name="com.example.demo.auth.model.enums.UserType"),
        ),
        (ObservationKind.ENUM, EnumPayload(values=("USER", "ADMIN"))),
    ]
    assert all(o.parameter_path == ("userType",) for o in observations)


def test_jackson_parser_emits_enum_only_when_type_clause_is_absent(ctx, case_factory):
    body = {"msg": _JACKSON_ENUM_BARE}
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("status",),
            ObservationKind.ENUM,
            EnumPayload(values=("PENDING", "ACTIVE", "ARCHIVED")),
        ),
    ]


@pytest.mark.parametrize(
    "values_blob, expected",
    [
        ("USER, ADMIN", ("USER", "ADMIN")),
        ("USER,ADMIN", ("USER", "ADMIN")),
        ("ONE", ("ONE",)),
        ("  USER ,  ADMIN  ", ("USER", "ADMIN")),
        ("LOW, MEDIUM, HIGH, CRITICAL", ("LOW", "MEDIUM", "HIGH", "CRITICAL")),
    ],
    ids=["space-separated", "no-spaces", "single-value", "extra-whitespace", "many-values"],
)
def test_jackson_parser_enum_value_list_variants(values_blob, expected, ctx, case_factory):
    message = (
        f'Cannot deserialize value of type `Status` from String "x": '
        f"not one of the values accepted for Enum class: [{values_blob}] "
        f'through reference chain: Order["status"]'
    )
    observations = parse_observations(JacksonParser(), {"msg": message}, ctx, case_factory)
    enum_payloads = [o.payload for o in observations if o.kind is ObservationKind.ENUM]
    assert enum_payloads == [EnumPayload(values=expected)]


@pytest.mark.parametrize(
    "body",
    [
        {},
        None,
        "",
        [],
        {"detail": "validation failed"},
        {"msg": 123},
    ],
    ids=[
        "empty-dict",
        "none",
        "empty-string",
        "empty-list",
        "wrong-text-in-detail",
        "non-string-msg",
    ],
)
def test_jackson_parser_can_parse_rejects_non_jackson_bodies(body):
    assert JacksonParser().can_parse(body=body) is False


@pytest.mark.parametrize(
    "message",
    [
        'Cannot deserialize value of type `Status` from String "x"',
        "Cannot deserialize instance of `java.util.ArrayList` out of START_OBJECT token",
        "Can not deserialize instance of java.util.ArrayList out of START_OBJECT token",
        "not one of the values accepted for Enum class: [A, B]",
        "Numeric value (99999999999) out of range of int",
        "Text 'x' could not be parsed at index 0",
    ],
    ids=["value-of-type", "instance-of", "jackson-2.9-instance-of", "enum", "out-of-range", "date-parse"],
)
def test_jackson_parser_can_parse_recognises_envelope(message):
    assert JacksonParser().can_parse(body={"msg": message}) is True


def test_jackson_parser_skips_message_without_reference_chain(ctx, case_factory):
    # Without request context, no field can be attributed; message is dropped.
    body = {"msg": 'Cannot deserialize value of type `java.time.LocalDate` from String "x"'}
    assert JacksonParser().can_parse(body=body) is True
    assert parse_observations(JacksonParser(), body, ctx, case_factory) == ()


@pytest.mark.parametrize(
    "body",
    [
        None,
        "not a dict",
        [1, 2, 3],
        {"msg": "no Jackson text here"},
    ],
    ids=["none", "string", "list", "no-jackson-text"],
)
def test_jackson_parser_parse_returns_empty_for_unparsable_bodies(body, ctx, case_factory):
    assert parse_observations(JacksonParser(), body, ctx, case_factory) == ()


@pytest.mark.parametrize(
    "array_key, item_key",
    [
        ("errors", "message"),
        ("errors", "defaultMessage"),
        ("subErrors", "message"),
        ("fieldErrors", "message"),
    ],
    ids=[
        "errors-message",
        "errors-defaultMessage",
        "subErrors-message",
        "fieldErrors-message",
    ],
)
def test_jackson_parser_walks_into_array_shape_envelopes(array_key, item_key, ctx, case_factory):
    # Custom `@ControllerAdvice` handlers may put Jackson errors and Bean-validation results in one `errors[]`.
    body = {array_key: [{item_key: _JACKSON_LOCAL_DATE}]}
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [o.payload for o in observations] == [TypeMismatchPayload(type_name="java.time.LocalDate")]


def test_jackson_parser_skips_non_dict_array_items(ctx, case_factory):
    body = {"errors": ["string-item", 123, None, {"message": _JACKSON_LOCAL_DATE}]}
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [o.payload for o in observations] == [TypeMismatchPayload(type_name="java.time.LocalDate")]


def test_jackson_parser_extracts_one_observation_per_message_key(ctx, case_factory):
    # Each message key may hold its own Jackson error; each match emits one observation, in key order.
    body = {
        "msg": _JACKSON_LOCAL_DATE,
        "detail": _JACKSON_UUID,
    }
    observations = parse_observations(JacksonParser(), body, ctx, case_factory)
    assert [(o.parameter_path, o.payload) for o in observations] == [
        (("hire_date",), TypeMismatchPayload(type_name="java.time.LocalDate")),
        (("id",), TypeMismatchPayload(type_name="java.util.UUID")),
    ]


_JACKSON_OVERFLOW_INT = (
    "JSON parse error: Numeric value (-8805630315124945371) out of range of int;\n"
    "  nested exception is com.fasterxml.jackson.databind.JsonMappingException:\n"
    "  Numeric value (-8805630315124945371) out of range of int\n"
    " at [Source: (PushbackInputStream); line: 1, column: 557]\n"
    ' (through reference chain: br.com.codenation.hospital.dto.HospitalDTO["availableBeds"])'
)


def test_jackson_numeric_overflow_int(ctx, case_factory):
    observations = parse_observations(JacksonParser(), {"msg": _JACKSON_OVERFLOW_INT}, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("availableBeds",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=-2_147_483_648.0, direction=BoundDirection.MIN, exclusive=False),
        ),
        (
            ("availableBeds",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=2_147_483_647.0, direction=BoundDirection.MAX, exclusive=False),
        ),
    ]


def test_jackson_numeric_overflow_long(ctx, case_factory):
    message = (
        "JSON parse error: Numeric value (99999999999999999999) out of range of long "
        'through reference chain: Order["quantity"]'
    )
    observations = parse_observations(JacksonParser(), {"msg": message}, ctx, case_factory)
    assert [(o.parameter_path, o.kind, o.payload) for o in observations] == [
        (
            ("quantity",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=-9_223_372_036_854_775_808, direction=BoundDirection.MIN, exclusive=False),
        ),
        (
            ("quantity",),
            ObservationKind.NUMERIC_BOUND,
            NumericBoundPayload(bound=9_223_372_036_854_775_807, direction=BoundDirection.MAX, exclusive=False),
        ),
    ]


@pytest.mark.parametrize(
    ("response_message", "request_body", "expected_path"),
    [
        (
            'JSON parse error: Cannot deserialize value of type `java.time.LocalDate` from String "dd-MM-yyyy"',
            {"employeeId": 7, "commitDate": "dd-MM-yyyy", "comment": "team standup"},
            ("commitDate",),
        ),
        (
            'Cannot deserialize value of type `java.time.LocalDate` from String "dd-MM-yyyy" '
            '(through reference chain: com.example.Employee["hireDate"])',
            {"hireDate": "dd-MM-yyyy"},
            ("hireDate",),
        ),
        # `instance of X out of <token>` captures no value and has no reference chain, so the message is dropped.
        (
            "Cannot deserialize instance of `java.util.Map` out of START_ARRAY token",
            {"name": "alice"},
            None,
        ),
    ],
    ids=["recovered-via-request-walk", "reference-chain-wins", "non-string-source-dropped"],
)
def test_jackson_field_attribution(ctx, case_factory, response_message, request_body, expected_path):
    operation = ctx.openapi.load_operation("POST /api/records")
    case = case_factory(operation=operation, body=request_body)
    body = {"message": response_message}
    observations = JacksonParser().parse(operation=operation, body=body, case=case)
    if expected_path is None:
        assert observations == ()
    else:
        assert observations == (
            Observation(
                operation_label=operation.label,
                location=ParameterLocation.BODY,
                parameter_path=expected_path,
                kind=ObservationKind.TYPE_MISMATCH,
                raw_message=response_message,
                payload=TypeMismatchPayload(type_name="java.time.LocalDate"),
            ),
        )
