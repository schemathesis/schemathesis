import base64
import re

import pytest
import requests
from google.protobuf import any_pb2
from google.rpc import error_details_pb2, status_pb2
from requests.structures import CaseInsensitiveDict

import schemathesis
from schemathesis.checks import not_a_server_error
from schemathesis.config import ChecksConfig, ConfigError
from schemathesis.core.error_feedback import Observation, ObservationKind
from schemathesis.core.error_feedback.collector import parse_observations
from schemathesis.core.failures import ServerError, Severity
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transport import CallOutcome
from schemathesis.grpc.checks import MalformedGrpcMessage, UndecodableGrpcRequest
from schemathesis.specs.openapi.checks import ignored_auth
from test.apps.catalog.grpc.descriptors import (
    all_types_descriptor_set,
    load,
    load_descriptor_set,
    users_descriptor_set,
)
from test.utils import check_context


@pytest.fixture(scope="module")
def operation(tmp_path_factory):
    return load_descriptor_set(tmp_path_factory.mktemp("grpc"), users_descriptor_set())["pkg.Users"]["GetUser"]


def server_error(operation, response_factory, status, status_line, headers=None, body=None):
    response = response_factory.grpc(status=status, headers=headers, status_line=status_line)
    with pytest.raises(AssertionError) as exc_info:
        not_a_server_error(check_context(), response, operation.Case(body={} if body is None else body))
    return exc_info.value


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ((2, "UNKNOWN: no user 1"), (2, "UNKNOWN: no user 2"), True),
        ((13, "INTERNAL: corrupt"), (15, "DATA_LOSS: corrupt"), False),
    ],
    ids=["same-status", "different-statuses"],
)
def test_server_errors_are_told_apart_by_status(operation, response_factory, first, second, same):
    assert (
        server_error(operation, response_factory, *first) == server_error(operation, response_factory, *second)
    ) is same


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (0, CallOutcome.ACCEPTED),
        (5, CallOutcome.UNREACHABLE),
        (6, CallOutcome.CONFLICT),
        (10, CallOutcome.CONFLICT),
        (9, CallOutcome.CONFLICT),
        (11, CallOutcome.CONFLICT),
        (3, CallOutcome.REJECTED),
        (13, CallOutcome.UNINFORMATIVE),
        (16, CallOutcome.UNINFORMATIVE),
        (12, CallOutcome.NOT_SERVED),
    ],
    ids=[
        "ok",
        "not-found",
        "already-exists",
        "aborted",
        "failed-precondition",
        "out-of-range",
        "invalid-argument",
        "internal",
        "unauthenticated",
        "unimplemented",
    ],
)
def test_call_outcome(operation, response_factory, status, outcome):
    case = operation.Case(body={})
    response = response_factory.grpc(status=status)
    assert operation.schema.classify_call_outcome(case, response) == outcome


@pytest.mark.parametrize(
    ("status", "status_line", "details"),
    [
        (13, "INTERNAL", "grpc: failed to unmarshal the received message: unmarshal: invalid SpanID length"),
        (13, "INTERNAL", "grpc: error unmarshalling request: unexpected EOF"),
        (13, "INTERNAL", "Exception deserializing request!"),
        (13, "INTERNAL", "Error deserializing request: index out of range"),
        (3, "INVALID_ARGUMENT", "unmarshal message: invalid wire-format data"),
    ],
    ids=["go", "go-legacy", "python", "node", "connect-go"],
)
def test_library_decode_error(operation, response_factory, status, status_line, details):
    failure = server_error(operation, response_factory, status, status_line, headers={"grpc-message": [details]})
    assert (failure, failure.severity) == (
        UndecodableGrpcRequest(
            operation=operation.label,
            status_code=status,
        ),
        Severity.CRITICAL,
    )


def test_library_decode_error_is_not_a_rejection(operation, response_factory):
    case = operation.Case(body={})
    response = response_factory.grpc(
        status=3,
        headers={"grpc-message": ["unmarshal message: invalid wire-format data"]},
    )
    assert operation.schema.classify_call_outcome(case, response) == CallOutcome.UNINFORMATIVE


# Messages a client library produces when a response does not decode, so a handler may pass them on.
@pytest.mark.parametrize(
    ("status", "status_line", "details", "body"),
    [
        (13, "INTERNAL", "negative id", None),
        (2, "UNKNOWN", "Exception deserializing request!", None),
        (13, "INTERNAL", None, None),
        (13, "INTERNAL", "Invalid protobuf byte sequence", None),
        (13, "INTERNAL", "failed to decode Protobuf message: invalid varint", None),
        (13, "INTERNAL", "Exception deserializing request!", b"\xff"),
    ],
    ids=["handler-internal", "unknown", "no-message", "java-client", "rust-client", "raw-bytes-body"],
)
def test_handler_errors_stay_server_errors(operation, response_factory, status, status_line, details, body):
    headers = {} if details is None else {"grpc-message": [details]}
    assert server_error(operation, response_factory, status, status_line, headers=headers, body=body) == ServerError(
        operation=operation.label, status_code=status
    )


def test_decodable_responses_pass(operation, response_factory):
    details = base64.b64encode(status_pb2.Status(code=13, message="boom").SerializeToString()).decode()
    for response in (
        response_factory.grpc(status=0, content=b"\x0a\x02u7"),
        response_factory.grpc(status=13),
        response_factory.grpc(status=13, headers={"grpc-status-details-bin": [details]}),
    ):
        assert operation.validate_response(response, case=operation.Case(body={})) is None


def test_undecodable_ok_response(operation, response_factory):
    response = response_factory.grpc(status=0, content=b"\xff")
    with pytest.raises(MalformedGrpcMessage, match="Cannot decode the response as `pkg.User`"):
        operation.validate_response(response, case=operation.Case(body={}))


def test_bad_status_details(operation, response_factory):
    response = response_factory.grpc(status=13, headers={"grpc-status-details-bin": ["/w=="]})
    with pytest.raises(MalformedGrpcMessage, match="Cannot decode the status details as `google.rpc.Status`"):
        operation.validate_response(response, case=operation.Case(body={}))


# Outside a run, the schema remembers that the method rejected missing credentials, so it is probed once.
@pytest.mark.parametrize(
    "headers",
    [
        CaseInsensitiveDict({"authorization": "Bearer x", "x-trace": "1"}),
        # Auth providers written as the authentication guide shows set a plain dictionary.
        {"Authorization": "Bearer x", "x-trace": "1"},
    ],
    ids=["case-insensitive", "plain-dict"],
)
def test_ignored_auth_outside_a_run(ctx, headers):
    server = ctx.grpc.apps.users()
    operation = schemathesis.grpc.from_url(server.target)["pkg.Users"]["GetUser"]
    case = operation.Case(body={"userId": 403})
    case.headers = headers
    case.call_and_validate(checks=[ignored_auth])
    case.call_and_validate(checks=[ignored_auth])
    assert [(dict(call.metadata).get("authorization"), dict(call.metadata)["x-trace"]) for call in server.calls] == [
        ("Bearer x", "1"),
        (None, "1"),
        ("Bearer x", "1"),
    ]


def test_ignored_auth_with_public_context_probes_every_time(ctx):
    server = ctx.grpc.apps.users()
    case = schemathesis.grpc.from_url(server.target)["pkg.Users"]["GetUser"].Case(
        body={"userId": 403}, headers={"authorization": "Bearer x"}
    )
    response = case.call()
    context = schemathesis.CheckContext(
        override=None, auth=None, headers=None, config=ChecksConfig(), transport_kwargs=None
    )
    assert [ignored_auth(context, response, case) for _ in range(2)] == [None, None]
    assert [dict(call.metadata).get("authorization") for call in server.calls] == ["Bearer x", None, None]


@pytest.mark.parametrize(
    ("auth", "headers", "expected"),
    [
        (("user", "pass"), {}, ["Basic dXNlcjpwYXNz", None]),
        (None, {"authorization": "Bearer s"}, ["Bearer s", None]),
    ],
    ids=["session-auth", "session-headers"],
)
def test_ignored_auth_probe_drops_session_credentials(ctx, auth, headers, expected):
    server = ctx.grpc.apps.users()
    operation = schemathesis.grpc.from_url(server.target)["pkg.Users"]["GetUser"]
    session = requests.Session()
    session.auth = auth
    session.headers = headers
    operation.Case(body={"userId": 403}).call_and_validate(session=session, checks=[ignored_auth])
    assert [dict(call.metadata).get("authorization") for call in server.calls] == expected


def test_failures_group_by_message(operation, response_factory):
    responses = [
        response_factory.grpc(status=0, content=b"\xff"),
        response_factory.grpc(status=0, content=b"\x0a"),
        response_factory.grpc(status=13, headers={"grpc-status-details-bin": ["/w=="]}),
    ]
    failures = set()
    for response in responses:
        with pytest.raises(MalformedGrpcMessage) as exc_info:
            operation.validate_response(response, case=operation.Case(body={}))
        failures.add(exc_info.value)
    assert sorted(failure.type_name for failure in failures) == ["google.rpc.Status", "pkg.User"]


def test_unknown_fields_pass_for_descriptor_sets(operation, response_factory):
    response = response_factory.grpc(status=0, content=b"\x0a\x02u7\x98\x06\x01")
    assert operation.validate_response(response, case=operation.Case(body={})) is None


def from_reflection(server):
    return schemathesis.grpc.from_url(server.target)


def length_delimited(number, value):
    return bytes([number << 3 | 2, len(value)]) + value


def packed_node(value):
    return any_pb2.Any(type_url="type.googleapis.com/types.Node", value=value).SerializeToString()


@pytest.mark.parametrize("loader", [from_reflection, load], ids=["reflection", "descriptor-set"])
@pytest.mark.parametrize(
    ("app", "service", "method", "content", "message"),
    [
        ("users", "pkg.Users", "GetUser", b"\x08\x05", "`pkg.User`: field `name` arrived with wire type 0"),
        (
            "users",
            "pkg.Users",
            "GetUser",
            b"\x12\x03\x0a\x01x",
            "`pkg.User`: field `created_at.seconds` arrived with wire type 2",
        ),
        ("envelope", "types.Types", "Legacy", b"\x08\x01", "`legacy.Legacy`: required fields missing: blob, label"),
        ("envelope", "types.Types", "Edition", b"\x12\x01a", "`editions.Edition`: required fields missing: id"),
    ],
    ids=["wire-type-top-level", "wire-type-nested", "proto2-required", "editions-required"],
)
def test_undecodable_responses(ctx, response_factory, loader, app, service, method, content, message):
    operation = loader(getattr(ctx.grpc.apps, app)())[service][method]
    response = response_factory.grpc(status=0, content=content)
    with pytest.raises(MalformedGrpcMessage) as exc_info:
        operation.validate_response(response, case=operation.Case(body={}))
    assert exc_info.value.message == f"Cannot decode the response as {message}"


@pytest.mark.parametrize("loader", [from_reflection, load], ids=["reflection", "descriptor-set"])
@pytest.mark.parametrize(
    ("method", "content"),
    [
        # A closed enum keeps the values it does not list as unknown fields, and stricter runtimes accept them.
        ("Legacy", b"\x08\x01\x10\x07\x1a\x00\x22\x00"),
        ("Maps", length_delimited(1, b"\x08\x01" + length_delimited(2, b"a"))),
        ("Envelope", length_delimited(3, length_delimited(1, b"k") + length_delimited(2, packed_node(b"\x0a\x01n")))),
    ],
    ids=["unlisted-closed-enum-value", "scalar-map", "packed-map-value"],
)
def test_well_formed_responses_pass(ctx, response_factory, loader, method, content):
    operation = loader(ctx.grpc.apps.envelope())["types.Types"][method]
    response = response_factory.grpc(status=0, content=content)
    assert operation.validate_response(response, case=operation.Case(body={})) is None


def test_unimplemented_is_not_a_server_error(ctx):
    operation = schemathesis.grpc.from_url(ctx.grpc.apps.users().target)["pkg.Users"]["GetUser"]
    assert operation.Case(body={"userId": 501}).call_and_validate().status_line == "UNIMPLEMENTED"


@pytest.mark.parametrize(
    ("expected_status", "user_id"),
    [("UNAVAILABLE", 503), ("INTERNAL", -1)],
    ids=["unavailable", "internal"],
)
def test_expected_grpc_status_name(ctx, expected_status, user_id):
    operation = schemathesis.grpc.from_url(ctx.grpc.apps.users().target)["pkg.Users"]["GetUser"]
    case = operation.Case(body={"userId": user_id})
    response = case.call()
    config = ChecksConfig.from_dict({"not_a_server_error": {"expected-statuses": [expected_status]}})
    assert not_a_server_error(check_context(config), response, case) is None


@pytest.mark.parametrize(
    ("user_id", "status"),
    [(502, 2), (505, 15)],
    ids=["unknown", "data-loss"],
)
def test_expected_internal_does_not_allow_other_grpc_statuses(ctx, user_id, status):
    operation = schemathesis.grpc.from_url(ctx.grpc.apps.users().target)["pkg.Users"]["GetUser"]
    case = operation.Case(body={"userId": user_id})
    response = case.call()
    config = ChecksConfig.from_dict({"not_a_server_error": {"expected-statuses": ["INTERNAL"]}})
    with pytest.raises(ServerError) as exc_info:
        not_a_server_error(check_context(config), response, case)
    assert exc_info.value == ServerError(operation=operation.label, status_code=status)


@pytest.mark.parametrize("expected_status", ["NOT_A_STATUS", "503"], ids=["unknown-name", "http-status"])
def test_unknown_expected_grpc_status_name(ctx, expected_status):
    operation = schemathesis.grpc.from_url(ctx.grpc.apps.users().target)["pkg.Users"]["GetUser"]
    case = operation.Case(body={"userId": 503})
    response = case.call()
    with pytest.raises(ConfigError, match=f"Invalid status value `{expected_status}` for gRPC"):
        config = ChecksConfig.from_dict({"not_a_server_error": {"expected-statuses": [expected_status]}})
        not_a_server_error(check_context(config), response, case)


def rejection(response_factory, *fields):
    details = status_pb2.Status(code=3)
    details.details.append(any_pb2.Any(type_url="type.googleapis.com/example.Unknown", value=b"\x08\x01"))
    details.details.add().Pack(
        error_details_pb2.BadRequest(
            field_violations=[
                error_details_pb2.BadRequest.FieldViolation(field=field, description="invalid") for field in fields
            ]
        )
    )
    encoded = base64.b64encode(details.SerializeToString()).decode()
    return response_factory.grpc(
        status=3,
        content=b"",
        headers={"grpc-status-details-bin": [encoded]},
    )


def test_unknown_status_detail_types_pass(operation, response_factory):
    assert operation.validate_response(rejection(response_factory, "user_id"), case=operation.Case(body={})) is None


@pytest.fixture(scope="module")
def types(tmp_path_factory):
    return load_descriptor_set(tmp_path_factory.mktemp("grpc"), all_types_descriptor_set())["types.Types"]


@pytest.mark.parametrize(
    ("method", "body", "field", "path"),
    [
        ("Scalars", {}, "string", ("string",)),
        ("Scalars", {}, "tags", ("tags",)),
        ("Choice", {}, "note", ("note",)),
        ("Envelope", {}, "first.extra", ("first", "extra")),
        ("Envelope", {}, "first.title", ("first", "title")),
        ("Envelope", {"payload": {"@type": "type.googleapis.com/types.Node", "name": "a"}}, "id", ("id",)),
        ("Node", {}, "name", ("name",)),
    ],
    ids=["implicit-presence", "repeated", "explicit-presence", "nested", "custom-json-name", "packed-any", "recursive"],
)
def test_violations_on_missing_fields_are_observed(types, response_factory, method, body, field, path):
    operation = types[method]
    case = operation.Case(body=body)
    assert parse_observations(operation, case, rejection(response_factory, field)) == (
        Observation(
            operation_label=operation.label,
            location=ParameterLocation.BODY,
            parameter_path=path,
            kind=ObservationKind.MUST_NOT_BE_BLANK,
            raw_message="invalid",
        ),
    )


@pytest.mark.parametrize("field", ["user_id", "userId"], ids=["proto-name", "json-name"])
def test_violation_field_names_map_to_json_names(operation, response_factory, field):
    case = operation.Case()
    assert [
        observation.parameter_path
        for observation in parse_observations(operation, case, rejection(response_factory, field))
    ] == [("userId",)]


@pytest.mark.parametrize(
    ("method", "body", "field"),
    [
        ("Scalars", {"string": "a"}, "string"),
        ("Scalars", {"tags": [1]}, "tags"),
        ("Choice", {"note": ""}, "note"),
        ("Scalars", b"\x08\x05", "int32"),
        ("Scalars", b"\xff", "int32"),
        ("Scalars", {}, "unknown"),
        ("Scalars", {}, "tags[0]"),
        ("Scalars", {}, "string.value"),
        ("Node", {}, "children.name"),
    ],
    ids=[
        "implicit-presence",
        "repeated",
        "explicit-presence",
        "binary-body",
        "undecodable-body",
        "unknown-field",
        "indexed",
        "scalar-parent",
        "repeated-parent",
    ],
)
def test_violations_without_a_missing_field_are_ignored(types, response_factory, method, body, field):
    operation = types[method]
    case = operation.Case(body=body)
    assert parse_observations(operation, case, rejection(response_factory, field)) == ()


def corrupt_bad_request():
    details = status_pb2.Status(code=3)
    details.details.append(any_pb2.Any(type_url="type.googleapis.com/google.rpc.BadRequest", value=b"\xff"))
    return base64.b64encode(details.SerializeToString()).decode()


@pytest.mark.parametrize(
    ("body", "details"),
    [({}, ["/w=="]), ({}, [corrupt_bad_request()]), ({"unknown": 1}, [])],
    ids=["malformed-status", "malformed-bad-request", "no-details"],
)
def test_rejections_without_field_violations_teach_nothing(operation, response_factory, body, details):
    response = response_factory.grpc(
        status=3,
        content=b"",
        headers={"grpc-status-details-bin": details},
    )
    assert parse_observations(operation, operation.Case(body=body), response) == ()


MALFORMED_NODE = "Cannot decode the `google.protobuf.Any` value in the response as `types.Node`: "


# `types.Envelope` holds packed values in `payload` and as `extras` values.
@pytest.mark.parametrize("loader", [from_reflection, load], ids=["reflection", "descriptor-set"])
@pytest.mark.parametrize(
    ("status", "content", "details", "message"),
    [
        (0, length_delimited(2, packed_node(b"\xff")), [], MALFORMED_NODE),
        (
            0,
            length_delimited(3, length_delimited(1, b"k") + length_delimited(2, packed_node(b"\xff"))),
            [],
            MALFORMED_NODE,
        ),
        (
            3,
            b"",
            [corrupt_bad_request()],
            "Cannot decode the `google.protobuf.Any` value in the status details as `google.rpc.BadRequest`: ",
        ),
    ],
    ids=["field", "map-value", "status-details"],
)
def test_malformed_packed_messages_do_not_decode(ctx, response_factory, loader, status, content, details, message):
    operation = loader(ctx.grpc.apps.envelope())["types.Types"]["Envelope"]
    response = response_factory.grpc(status=status, content=content, headers={"grpc-status-details-bin": details})
    with pytest.raises(MalformedGrpcMessage, match=re.escape(message)):
        operation.validate_response(response, case=operation.Case(body={}))
