import csv
import dataclasses
import json
import platform
import re
import shlex
import string
import subprocess
import sys
from datetime import date
from decimal import Decimal
from email.parser import BytesParser
from email.policy import HTTP
from io import BytesIO, StringIO
from urllib.parse import parse_qsl, unquote, urlencode
from xml.etree import ElementTree

import pytest
from flask import jsonify, request
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

import schemathesis
from schemathesis.core import NOT_SET
from schemathesis.core.errors import (
    SERIALIZATION_FOR_TYPE_IS_NOT_POSSIBLE_MESSAGE,
    SerializationError,
    SerializationNotPossible,
)
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, EncodedPath
from schemathesis.core.transforms import deepclone
from schemathesis.transport.asgi import ASGI_TRANSPORT
from schemathesis.transport.requests import REQUESTS_TRANSPORT, RequestsTransport
from schemathesis.transport.serialization import Binary, contains_binary, quote_all
from schemathesis.transport.wsgi import WSGI_TRANSPORT, WSGITransport
from test.utils import assert_requests_call, run_given


def to_csv(data):
    if not data:
        return ""
    output = StringIO()
    field_names = sorted(data[0].keys())
    writer = csv.DictWriter(output, field_names)
    writer.writeheader()
    writer.writerows(data)
    return output.getvalue()


def _load_schema(ctx, app, transport):
    if transport == "wsgi":
        return schemathesis.openapi.from_wsgi("/openapi.json", app)
    return ctx.openapi.load_app_schema(app)


@pytest.fixture
def csv_serializer():
    @schemathesis.serializer("text/csv")
    def serialize_csv(ctx, value):
        return to_csv(value)


@pytest.mark.hypothesis_nested
@pytest.mark.usefixtures("csv_serializer")
def test_text_csv(ctx):
    api = ctx.openapi.apps.csv_payload()
    # When API expects `text/csv`
    # And the user registers a custom serializer for it
    schema = schemathesis.openapi.from_url(api.schema_url)

    @run_given(case=schema["/api/csv"]["POST"].as_strategy(), max_examples=5)
    def test(case):
        # Then this serializer should be used
        response = case.call_and_validate()
        # And data should be successfully sent to the API as CSV
        assert response.json() == case.body


@pytest.fixture
def tsv_setup(ctx):
    api = ctx.openapi.apps.csv_payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    definition = schema.raw_schema["paths"]["/api/csv"]["post"]
    definition["requestBody"]["content"]["application/x-tsv"] = definition["requestBody"]["content"].pop("text/csv")
    return api, schema


@pytest.mark.hypothesis_nested
def test_no_serialization_possible(tsv_setup):
    _, tsv_schema = tsv_setup
    # When API expects `application/x-tsv`
    # And there is no registered serializer for this media type

    # Then there should be an error indicating this
    with pytest.raises(
        SerializationNotPossible,
        match="No supported serializers for media types: application/x-tsv",
    ):

        @run_given(case=tsv_schema["/api/csv"]["POST"].as_strategy(), max_examples=5)
        def test(case):
            pass


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_in_cli(ctx, cli, tsv_setup, snapshot_cli):
    api, tsv_schema = tsv_setup
    schema_path = ctx.openapi.write_schema(tsv_schema.raw_schema["paths"])
    assert cli.run(str(schema_path), f"--url={api.base_url}") == snapshot_cli


@pytest.fixture
def open_api_3_schema_with_yaml_payload(ctx):
    return ctx.openapi.load_schema(
        {
            "/yaml": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "array", "items": {"enum": [42]}, "minItems": 1, "maxItems": 1}, media_type="text/yaml"
                    ),
                },
            },
        }
    )


@pytest.mark.parametrize("transport", [RequestsTransport, WSGITransport])
def test_serialize_yaml(open_api_3_schema_with_yaml_payload, transport):
    # See GH-1010
    # When API expects `text/yaml`
    schema = open_api_3_schema_with_yaml_payload

    if transport is WSGITransport:
        schema.app = 42

    @run_given(case=schema["/yaml"]["POST"].as_strategy(), max_examples=1)
    def test(case):
        # Then Schemathesis should generate valid YAML, not JSON with `application/json` media type
        kwargs = case.as_transport_kwargs()
        assert kwargs["headers"]["Content-Type"] == "text/yaml"
        assert kwargs["data"] == "- 42\n"


YAML_WITHOUT_LIBYAML = """
import sys

sys.modules["yaml._yaml"] = None

import schemathesis

schema = schemathesis.openapi.from_path(sys.argv[1])
body = schema.raw_schema["info"]
schema["/events"]["POST"].Case(body=body, media_type="application/yaml").call(base_url=sys.argv[2])
"""


def test_yaml_schema_and_body_without_libyaml(ctx, tmp_path):
    app = ctx.openapi.make_flask_app({"/events": {"post": {}}})

    @app.route("/events", methods=["POST"])
    def create_event():
        return ""

    api = ctx.openapi.serve(app)
    path = tmp_path / "openapi.yaml"
    path.write_text(
        """
openapi: 3.0.2
info:
  title: Events
  version: 2020-01-01
paths:
  /events:
    post:
      requestBody:
        content:
          application/yaml:
            schema: {}
      responses:
        200:
          description: OK
"""
    )
    result = subprocess.run(
        [sys.executable, "-c", YAML_WITHOUT_LIBYAML, str(path), api.base_url], capture_output=True, text=True
    )
    assert [captured.body for captured in api.requests] == [b"title: Events\nversion: '2020-01-01'\n"], result.stderr


def test_serialize_any(ctx):
    # See GH-1526
    # When API expects `*/*`
    operation = ctx.openapi.load_operation(
        "POST /any",
        {
            "requestBody": ctx.openapi.request_body({"type": "array"}, media_type="*/*"),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        # Then Schemathesis should generate valid data of any supported type
        assert case.as_transport_kwargs()["headers"]["Content-Type"] in REQUESTS_TRANSPORT._serializers


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("*/*", "application/json"),
        ("application/*", "application/json"),
        ("application/*+json", "application/json"),
        ("text/*", "text/json"),
        ("application/vnd.aipportal+json", "application/vnd.aipportal+json"),
    ],
)
def test_media_range_sent_as_concrete_content_type(ctx, declared, expected):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}, media_type=declared),
        },
    )
    case = operation.Case(body={"key": "value"}, media_type=declared)
    for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
        assert transport.serialize_case(case)["headers"]["Content-Type"] == expected


def test_explicit_content_type_overrides_payload_media_type(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}),
        },
    )
    case = operation.Case(
        body={"key": "value"}, headers={"Content-Type": "multipart/form-data"}, media_type="application/json"
    )

    assert {
        transport.serialize_case(case)["headers"]["Content-Type"] for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT)
    } == {"multipart/form-data"}


def test_exact_media_type_wins_over_earlier_media_range(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "*/*": {"schema": {"type": "object"}},
                    "application/xml": {"schema": {"type": "object", "xml": {"name": "item"}}},
                },
            },
        },
    )
    case = operation.Case(body={"x": 1}, media_type="application/xml")
    assert {transport.serialize_case(case)["data"] for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT)} == {
        b"<item><x>1</x></item>"
    }


def test_custom_serializer_returning_none_omits_body(ctx):
    @schemathesis.serializer("application/x-empty")
    def serialize_empty(ctx, value):
        return None

    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}, media_type="application/x-empty"),
        },
    )
    case = operation.Case(body={"key": "value"}, media_type="application/x-empty")
    for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
        serialized = transport.serialize_case(case)
        assert serialized["headers"]["Content-Type"] == "application/x-empty"
        assert "data" not in serialized


def test_unregister_serializer_is_idempotent():
    @schemathesis.serializer("application/x-empty")
    def serialize_empty(ctx, value):
        return None

    REQUESTS_TRANSPORT.unregister_serializer("application/x-empty")
    REQUESTS_TRANSPORT.unregister_serializer("application/x-empty")
    assert REQUESTS_TRANSPORT.get_first_matching_media_type("application/x-empty") is None


def test_custom_serializer_for_multipart_part_receives_the_case(ctx, case_factory):
    received = []

    @schemathesis.serializer("application/x-empty")
    def serialize_empty(ctx, value):
        received.append((ctx.case.media_type, value))

    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {"type": "object", "properties": {"meta": {"type": "object"}}},
                        "encoding": {"meta": {"contentType": "application/x-empty"}},
                    }
                },
            },
        },
    )
    case = case_factory(operation=operation, body={"meta": {"a": 1}}, media_type="multipart/form-data")
    REQUESTS_TRANSPORT.serialize_case(case)
    assert received == [("multipart/form-data", {"a": 1})]


@pytest.mark.parametrize(
    ("media_range", "expected"),
    [
        ("application/*+json", ["application/json"]),
        ("application/*+yaml", ["application/yaml", "application/x-yaml"]),
    ],
    ids=["json", "yaml"],
)
def test_media_range_matches_only_its_own_main_type(media_range, expected):
    assert [media_type for media_type, _ in REQUESTS_TRANSPORT.get_matching_media_types(media_range)] == expected


@pytest.mark.parametrize("media_type", ["text/html", "text/csv", "text/markdown", "text/powershell"])
def test_unknown_text_subtype_sent_as_plain_text(ctx, media_type):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "string", "enum": ["hello"]}, media_type=media_type),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        kwargs = case.as_transport_kwargs()
        assert (kwargs["headers"]["Content-Type"], kwargs["data"]) == (media_type, b"hello")


def test_unknown_text_subtype_needs_a_plain_text_serializer(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/html"),
        },
    )
    case = operation.Case(body="hello", media_type="text/html")
    with pytest.raises(SerializationNotPossible, match=r"Cannot serialize to 'text/html' \(unsupported media type\)"):
        RequestsTransport().serialize_case(case)
    assert REQUESTS_TRANSPORT.serialize_case(case)["data"] == b"hello"


def test_multipart_content_type_left_to_requests(ctx):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"key": {"type": "string"}}}, media_type="multipart/form-data"
            ),
        },
    )
    case = operation.Case(body={"key": "value"}, media_type="multipart/form-data")
    assert "Content-Type" not in REQUESTS_TRANSPORT.serialize_case(case)["headers"]


def test_serialization_not_possible_manual(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"type": "integer"}),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        case.media_type = "application/whatever"
        with pytest.raises(
            SerializationNotPossible,
            match=re.escape(SERIALIZATION_FOR_TYPE_IS_NOT_POSSIBLE_MESSAGE.format(case.media_type)),
        ):
            case.as_transport_kwargs()


@pytest.mark.parametrize(
    "media_type",
    [
        "application/json",
        "text/yaml",
        "application/x-www-form-urlencoded",
        "text/plain",
        "multipart/form-data",
        "application/jsonl",
        "application/json-seq",
        "text/event-stream",
    ],
)
def test_binary_data(ctx, media_type):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": {
                "required": True,
                "content": {
                    media_type: {
                        "schema": {},
                        "examples": {"answer": {"externalValue": "http://127.0.0.1:1/answer.json"}},
                    }
                },
            },
        },
    )
    # When an explicit bytes value is passed as body (it happens with `externalValue`)
    body = b"\x92\x42"
    case = operation.Case(body=body, media_type=media_type)
    # Then it should be used as is
    for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
        kwargs = transport.serialize_case(case)
        assert kwargs["data"] == body
        if media_type != "multipart/form-data":
            # Don't know the proper header for raw multipart content
            assert kwargs["headers"]["Content-Type"] == media_type
    # And it is OK to send it over the network
    assert_requests_call(case)


@pytest.mark.parametrize(
    ("media_type", "body", "expected"),
    [
        ("application/jsonl", [{"id": 1}, {"id": 2}], b'{"id":1}\n{"id":2}\n'),
        ("application/x-ndjson", [{"id": 1}, {"id": 2}], b'{"id":1}\n{"id":2}\n'),
        ("application/json-seq", [{"id": 1}, {"id": 2}], b'\x1e{"id":1}\n\x1e{"id":2}\n'),
        ("application/geo+json-seq", [{"id": 1}], b'\x1e{"id":1}\n'),
        ("application/jsonl", [], b""),
        ("application/jsonl", {"id": 1}, b'{"id":1}\n'),
        ("application/json-seq", "a\nb", b'\x1e"a\\nb"\n'),
        (
            "text/event-stream",
            [{"event": "add", "data": "a\nb", "id": "1", "retry": 5}, {"data": {"foo": 42}}],
            b'event: add\ndata: a\ndata: b\nid: 1\nretry: 5\n\ndata: {"foo": 42}\n\n',
        ),
        ("text/event-stream", {"data": "a\r\nb\r"}, b"data: a\ndata: b\ndata: \n\n"),
        ("text/event-stream", [5, None], b"data: 5\n\ndata: null\n\n"),
        ("text/event-stream", "data: a\n\n", b"data: a\n\n"),
    ],
    ids=[
        "jsonl",
        "ndjson",
        "json-seq",
        "json-seq-suffix",
        "empty",
        "jsonl-non-list",
        "json-seq-non-list",
        "event-stream",
        "event-stream-non-list",
        "event-stream-non-object-items",
        "event-stream-text",
    ],
)
def test_sequential_body(ctx, media_type, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {media_type: {"itemSchema": {"type": "object"}}}},
        },
        version="3.2.0",
    )
    case = operation.Case(body=body, media_type=media_type)
    transports = (REQUESTS_TRANSPORT, WSGI_TRANSPORT, ASGI_TRANSPORT)

    assert [
        (kwargs["data"], kwargs["headers"]["Content-Type"])
        for kwargs in (transport.serialize_case(case) for transport in transports)
    ] == [(expected, media_type)] * 3


@pytest.mark.parametrize(
    ("media_type", "schema", "body", "expected"),
    [
        (
            "application/json",
            {"type": "string", "format": "binary"},
            Binary(b"\x00\x01"),
            {"json": "", "data": None, "Content-Type": "application/json"},
        ),
        (
            "application/json",
            {"type": "object", "properties": {"f": {"type": "string", "format": "binary"}}, "required": ["f"]},
            {"f": Binary(b"\x00\x01")},
            {"json": {"f": ""}, "data": None, "Content-Type": "application/json"},
        ),
        (
            "application/octet-stream",
            {"type": "string", "format": "binary"},
            Binary(b"\x00\x01"),
            {"json": None, "data": b"\x00\x01", "Content-Type": "application/octet-stream"},
        ),
        (
            "application/yaml",
            {"type": "string", "format": "binary"},
            Binary(b"\x00\x01"),
            {"json": None, "data": b"\x00\x01", "Content-Type": "application/yaml"},
        ),
        (
            "application/yaml",
            {"type": "object", "properties": {"f": {"type": "string", "format": "binary"}}, "required": ["f"]},
            {"f": Binary(b"\x00\x01")},
            {"json": None, "data": "f: !!binary |\n  AAE=\n", "Content-Type": "application/yaml"},
        ),
        (
            "application/xml",
            {"type": "string", "format": "binary"},
            Binary(b"\x00\x01"),
            {"json": None, "data": b"\x00\x01", "Content-Type": "application/xml"},
        ),
    ],
    ids=["json-top-level", "json-nested", "octet-stream", "yaml-top-level", "yaml-nested", "xml-top-level"],
)
def test_generated_binary_body(ctx, media_type, schema, body, expected):
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "post": {
                    "requestBody": ctx.openapi.request_body(schema, media_type=media_type),
                },
            },
        }
    )
    case = schema["/test"]["POST"].Case(body=body, media_type=media_type)
    for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
        kwargs = transport.serialize_case(case)
        assert {
            "json": kwargs.get("json"),
            "data": kwargs.get("data"),
            "Content-Type": kwargs["headers"]["Content-Type"],
        } == expected
    assert_requests_call(case)


@pytest.mark.parametrize(("value", "expected"), [(True, b"true"), (False, b"false"), (None, b"null")])
def test_text_plain_boolean_and_null_use_json_text(ctx, value, expected):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({}, media_type="text/plain"),
        },
    )

    case = operation.Case(body=value, media_type="text/plain")

    assert (REQUESTS_TRANSPORT.serialize_case(case)["data"], WSGI_TRANSPORT.serialize_case(case)["data"]) == (
        expected,
        expected.decode(),
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, b"true"),
        (False, b"false"),
        (None, b"null"),
        ({"a": None}, b'{"a": null}'),
        # Not JSON-encodable, so sent as before
        ([b"x"], b"[b'x']"),
        ("a\ud800", b"a"),
    ],
    ids=["true", "false", "null", "object", "bytes-in-list", "unencodable-character-dropped"],
)
def test_octet_stream_non_bytes_use_json_text(ctx, value, expected):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "string", "format": "binary"}, media_type="application/octet-stream"
            ),
        },
    )

    case = operation.Case(body=value, media_type="application/octet-stream")

    assert [transport.serialize_case(case)["data"] for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT)] == [
        expected,
        expected,
    ]


def multipart_echo_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"key": {"type": "string"}}}, media_type="multipart/form-data"
                    ),
                },
            },
        }
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify(
            {
                "mimetype": request.mimetype,
                "has_boundary": "boundary=" in (request.headers.get("Content-Type") or ""),
                "form": dict(request.form),
                "fields": {
                    name: request.form.getlist(name) + [part.read().decode() for part in request.files.getlist(name)]
                    for name in {*request.form, *request.files}
                },
                "raw": request.get_data().decode("latin-1"),
            }
        )

    return app


def multipart_echo_schema(ctx):
    return schemathesis.openapi.from_wsgi("/openapi.json", multipart_echo_app(ctx))


def test_wsgi_multipart_form_fields_reach_the_app(ctx):
    operation = multipart_echo_schema(ctx)["/upload"]["POST"]
    received = operation.Case(body={"key": "value"}, media_type="multipart/form-data").call().json()
    # The raw body contains a randomly generated boundary, so only the parsed view is comparable.
    assert (received["mimetype"], received["has_boundary"], received["form"]) == (
        "multipart/form-data",
        True,
        {"key": "value"},
    )


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, ["true"]),
        (False, ["false"]),
        (None, ["null"]),
        (1.5, ["1.5"]),
        ({"b": 1}, ['{"b": 1}']),
        (["x", {"b": None}], ["x", '{"b": null}']),
    ],
    ids=["true", "false", "null", "float", "object", "list-with-object"],
)
def test_multipart_plain_fields_use_json_text(ctx, transport, value, expected):
    app = multipart_echo_app(ctx)
    schema = _load_schema(ctx, app, transport)
    case = schema["/upload"]["POST"].Case(body={"key": value}, media_type="multipart/form-data")
    assert case.call().json()["fields"] == {"key": expected}


def test_explicit_multipart_content_type_header_contains_the_boundary(ctx):
    schema = ctx.openapi.load_app_schema(multipart_echo_app(ctx))
    case = schema["/upload"]["POST"].Case(body={"key": "value"}, media_type="multipart/form-data")
    received = case.call(headers={"Content-Type": "multipart/form-data"}).json()
    assert (received["mimetype"], received["has_boundary"], received["form"]) == (
        "multipart/form-data",
        True,
        {"key": "value"},
    )


def test_wsgi_raw_multipart_body_reaches_the_app(ctx):
    operation = multipart_echo_schema(ctx)["/upload"]["POST"]
    case = operation.Case(body=b"\x92\x42", media_type="multipart/form-data")
    assert case.call().json() == {"mimetype": "", "has_boundary": False, "form": {}, "fields": {}, "raw": "\x92B"}


URLENCODED_NESTED_SCHEMA = {
    "type": "object",
    "properties": {
        "o": {"$ref": "#/components/schemas/Nested"},
        "arr": {"type": "array", "items": {"type": "integer"}},
        "s": {"type": "string"},
    },
}
URLENCODED_COMPONENTS = {
    "schemas": {
        "Form": URLENCODED_NESTED_SCHEMA,
        "Nested": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "boolean"}}},
    }
}


@pytest.mark.parametrize(
    ("encoding", "expected"),
    [
        (None, [("a", "1"), ("b", "true"), ("arr", "1"), ("arr", "2"), ("s", "x")]),
        (
            {"o": {"style": "deepObject"}, "arr": {"style": "form", "explode": False}},
            [("o[a]", "1"), ("o[b]", "true"), ("arr", "1,2"), ("s", "x")],
        ),
    ],
    ids=["no-encoding", "deep-object-and-unexploded-array"],
)
@pytest.mark.parametrize(
    "body_schema", [URLENCODED_NESTED_SCHEMA, {"$ref": "#/components/schemas/Form"}], ids=["inline", "referenced"]
)
@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_urlencoded_body_follows_encoding(ctx, body_schema, encoding, expected, transport):
    media_type_object = {"schema": body_schema}
    if encoding is not None:
        media_type_object["encoding"] = encoding
    app = ctx.openapi.make_flask_app(
        {
            "/form": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/x-www-form-urlencoded": media_type_object},
                    },
                },
            },
        },
        components=URLENCODED_COMPONENTS,
    )

    @app.route("/form", methods=["POST"])
    def form():
        return request.get_data()

    schema = _load_schema(ctx, app, transport)
    case = schema["/form"]["POST"].Case(
        body={"o": {"a": 1, "b": True}, "arr": [1, 2], "s": "x"},
        media_type="application/x-www-form-urlencoded",
    )
    assert sorted(parse_qsl(case.call().text)) == sorted(expected)


# Open API 3.0 ignores keywords next to `$ref`.
@pytest.mark.parametrize(
    ("version", "expected_text", "expected_filenames"),
    [
        ("3.1.0", "name=n&ids=1%7C2&f%5Ba%5D=1", {"file": "file", "photo": "photo", "scan": "scan"}),
        ("3.0.2", "name=n&f=a&ids=1&ids=2", {"file": "file", "photo": None, "scan": None}),
    ],
    ids=["applied", "ignored"],
)
def test_form_fields_next_to_reference(ctx, version, expected_text, expected_filenames):
    fields = {"f": {"type": "object"}, "ids": {"$ref": "#/components/schemas/Ids", "maxItems": 2}}
    url_encoded = {
        "schema": {"allOf": [{"$ref": "#/components/schemas/Named", "properties": fields}]},
        "encoding": {"f": {"style": "deepObject"}, "ids": {"style": "pipeDelimited", "explode": False}},
    }
    scan = {"$ref": "#/components/schemas/Text", "format": "binary"}
    upload = {
        "schema": {
            "$ref": "#/components/schemas/Upload",
            "properties": {"photo": {"type": "string", "format": "binary"}},
            "allOf": [{"$ref": "#/components/schemas/Any", "properties": {"scan": scan}}],
        }
    }
    operation = ctx.openapi.load_operation(
        "POST /form",
        {"requestBody": {"content": {"application/x-www-form-urlencoded": url_encoded, "multipart/form-data": upload}}},
        version=version,
        components={
            "schemas": {
                "Named": {"type": "object", "properties": {"name": {"type": "string"}}},
                "Any": {},
                "Ids": {"$ref": "#/components/schemas/Any", "type": "array"},
                "Text": {"type": "string"},
                "Upload": {"allOf": [{"properties": {"file": {"type": "string", "format": "binary"}}}]},
            }
        },
    )
    text = operation.Case(
        body={"name": "n", "f": {"a": 1}, "ids": [1, 2]}, media_type="application/x-www-form-urlencoded"
    )
    files = operation.Case(body=dict.fromkeys(expected_filenames, b"x"), media_type="multipart/form-data")
    assert urlencode(text.as_transport_kwargs(base_url="http://127.0.0.1")["data"], doseq=True) == expected_text
    sent = files.as_transport_kwargs(base_url="http://127.0.0.1")["files"]
    assert {name: part[0] for name, part in sent} == expected_filenames


UPLOAD = {"$ref": "#/components/schemas/Upload"}
DESCRIBED = {"properties": {"photo": {"description": "Avatar"}, "filter": {"description": "Search filter"}}}
DESCRIBED_BY_REFERENCE = {"properties": dict.fromkeys(DESCRIBED["properties"], {"$ref": "#/components/schemas/Notes"})}
BINARY = {"type": "string", "format": "binary"}


@pytest.mark.parametrize(
    ("version", "photo", "filename"),
    [
        ("3.0.2", BINARY, "photo"),
        ("3.0.2", {"$ref": "#/components/schemas/File"}, "photo"),
        # Open API 3.0 ignores keywords next to `$ref`.
        ("3.0.2", {"$ref": "#/components/schemas/Text", "format": "binary"}, None),
        ("3.1.0", BINARY, "photo"),
        ("3.1.0", {"$ref": "#/components/schemas/File"}, "photo"),
        ("3.1.0", {"$ref": "#/components/schemas/Text", "format": "binary"}, "photo"),
    ],
    ids=["3.0-inline", "3.0-ref", "3.0-next-to-ref", "3.1-inline", "3.1-ref", "3.1-next-to-ref"],
)
@pytest.mark.parametrize(
    "schema",
    [
        {**UPLOAD, **DESCRIBED},
        {"allOf": [{**UPLOAD, **DESCRIBED}]},
        {"allOf": [DESCRIBED, UPLOAD]},
        {"allOf": [UPLOAD, DESCRIBED_BY_REFERENCE]},
    ],
    ids=["next-to-ref", "next-to-ref-in-all-of", "before-ref", "by-ref"],
)
def test_form_fields_described_apart_from_their_type(ctx, schema, version, photo, filename):
    media_types = {
        "application/x-www-form-urlencoded": {"schema": schema, "encoding": {"filter": {"style": "deepObject"}}},
        "multipart/form-data": {"schema": schema},
    }
    operation = ctx.openapi.load_operation(
        "POST /form",
        {"requestBody": {"content": media_types}},
        version=version,
        components={
            "schemas": {
                "File": BINARY,
                "Text": {"type": "string"},
                "Notes": {"description": "See the guide"},
                "Upload": {"type": "object", "properties": {"photo": photo, "filter": {"type": "object"}}},
            }
        },
    )
    text = operation.Case(body={"filter": {"a": 1}}, media_type="application/x-www-form-urlencoded")
    files = operation.Case(body={"photo": b"x"}, media_type="multipart/form-data")
    assert text.as_transport_kwargs(base_url="http://127.0.0.1")["data"] == {"filter[a]": 1}
    assert [part[0] for _, part in files.as_transport_kwargs(base_url="http://127.0.0.1")["files"]] == [filename]


@pytest.mark.parametrize("body", [[1, 2], 5], ids=["array", "scalar"])
@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_urlencoded_non_object_body_is_sent_as_json(ctx, body, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/form": {
                "post": {
                    "requestBody": ctx.openapi.request_body({}, media_type="application/x-www-form-urlencoded"),
                },
            },
        },
    )

    @app.route("/form", methods=["POST"])
    def form():
        return request.get_data()

    schema = _load_schema(ctx, app, transport)
    case = schema["/form"]["POST"].Case(body=body, media_type="application/x-www-form-urlencoded")
    assert case.call().content == json.dumps(body).encode()


@pytest.mark.parametrize("body", [[1, 2], 5, True], ids=["array", "integer", "boolean"])
@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_multipart_non_object_body_is_sent_as_text(ctx, body, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/form": {
                "post": {
                    "requestBody": ctx.openapi.request_body({}, media_type="multipart/form-data"),
                },
            },
        },
    )

    @app.route("/form", methods=["POST"])
    def form():
        return jsonify({"content_type": request.content_type, "body": request.get_data().decode()})

    schema = _load_schema(ctx, app, transport)
    case = schema["/form"]["POST"].Case(body=body, media_type="multipart/form-data")
    received = case.call().json()
    boundary = received["content_type"].removeprefix("multipart/form-data; boundary=")
    assert received == {
        "content_type": f"multipart/form-data; boundary={boundary}",
        "body": f"--{boundary}\r\n{body}--{boundary}--\r\n",
    }


FILE_LIST_SCHEMA = {"type": "array", "items": {"type": "string", "format": "binary"}}


def _received_parts():
    header = f"Content-Type: {request.content_type}\r\n\r\n".encode()
    message = BytesParser(policy=HTTP).parsebytes(header + request.get_data())
    return [_received_part(part) for part in message.iter_parts()]


def _received_part(part):
    name = part.get_param("name", header="content-disposition")
    if part.is_multipart():
        return [name, part.get_content_type(), [_received_part(nested) for nested in part.iter_parts()]]
    return [name, part.get_content_type(), part.get_payload(decode=True).decode()]


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("content_type", "schema", "value", "expected"),
    [
        (
            "multipart/form-data",
            {"type": "object"},
            {"x": "1", "y": True},
            [["f", "multipart/form-data", [["x", "text/plain", "1"], ["y", "text/plain", "true"]]]],
        ),
        (
            "multipart/form-data",
            {"type": "object"},
            {"x": ["1", "2"]},
            [["f", "multipart/form-data", [["x", "text/plain", "1"], ["x", "text/plain", "2"]]]],
        ),
        ("application/json", {"type": "string"}, "raw", [["f", "application/json", "raw"]]),
        (
            "application/x-www-form-urlencoded",
            {"type": "object"},
            {"x": "1", "y": [True, None]},
            [["f", "application/x-www-form-urlencoded", "x=1&y=true&y=null"]],
        ),
        (
            "text/plain",
            {"type": "array", "items": {"type": "string"}},
            ["a", 1],
            [["f", "text/plain", "a"], ["f", "text/plain", "1"]],
        ),
        ("text/plain", {"type": "object"}, {"x": None}, [["f", "text/plain", '{"x": null}']]),
        (
            "application/x-yaml",
            {"type": "object"},
            {"x": "1", "y": True},
            [["f", "application/x-yaml", "x: '1'\ny: true\n"]],
        ),
        (
            "application/xml",
            {"type": "object", "xml": {"name": "item"}},
            {"x": "1"},
            [["f", "application/xml", "<item><x>1</x></item>"]],
        ),
        ("application/xml", {"type": "object"}, {"x": "1"}, [["f", "application/xml", "<f><x>1</x></f>"]]),
        (
            "application/xml",
            {"$ref": "#/components/schemas/Item"},
            {"x": "1"},
            [["f", "application/xml", "<item><x>1</x></item>"]],
        ),
        (
            "application/xml",
            {"$ref": "#/components/schemas/Derived"},
            {"x": "1"},
            [["f", "application/xml", "<item><x>1</x></item>"]],
        ),
        ("model/stl", FILE_LIST_SCHEMA, 0, [["f", "model/stl", "0"]]),
        ("model/stl", FILE_LIST_SCHEMA, 0.5, [["f", "model/stl", "0.5"]]),
        ("model/stl", FILE_LIST_SCHEMA, True, [["f", "model/stl", "true"]]),
        ("model/stl", FILE_LIST_SCHEMA, None, [["f", "model/stl", "null"]]),
        ("model/stl", FILE_LIST_SCHEMA, {}, [["f", "model/stl", "{}"]]),
        ("model/stl", {**FILE_LIST_SCHEMA, "type": ["array", "null"]}, 0, [["f", "model/stl", "0"]]),
        ("model/stl", {}, 0, [["f", "model/stl", "0"]]),
        ("image/jpg", {}, [None, 1], [["f", "image/jpg", "[null, 1]"]]),
        (
            "image/jpg",
            {"type": "array", "items": {}},
            [[None], {"a": 1}, b"JPG"],
            [["f", "image/jpg", "[null]"], ["f", "image/jpg", '{"a": 1}'], ["f", "image/jpg", "JPG"]],
        ),
        ("image/jpg", {"type": "array"}, [None, 1], [["f", "image/jpg", "null"], ["f", "image/jpg", "1"]]),
        (
            "image/jpeg",
            {"type": "array", "items": {}},
            [[None], {"a": 1}, b"JPG"],
            [["f", "image/jpeg", "[null]"], ["f", "image/jpeg", '{"a": 1}'], ["f", "image/jpeg", "JPG"]],
        ),
        (
            "application/json",
            {"type": "array", "items": {"type": "object"}},
            [{"a": 1}, {"b": None}],
            [["f", "application/json", '{"a": 1}'], ["f", "application/json", '{"b": null}']],
        ),
        (
            "application/xml",
            {"type": "array", "items": {"type": "object", "xml": {"name": "address"}}},
            [{"x": "1"}, {"y": "2"}],
            [
                ["f", "application/xml", "<address><x>1</x></address>"],
                ["f", "application/xml", "<address><y>2</y></address>"],
            ],
        ),
        ("model/stl", FILE_LIST_SCHEMA, [0, b"STL"], [["f", "model/stl", "0"], ["f", "model/stl", "STL"]]),
        ("video/mp4", {"type": "string", "contentEncoding": "base64"}, None, [["f", "video/mp4", "null"]]),
        ("application/octet-stream", FILE_LIST_SCHEMA, True, [["f", "application/octet-stream", "true"]]),
    ],
    ids=[
        "nested-multipart",
        "nested-multipart-list",
        "already-serialized-string",
        "urlencoded",
        "text-list-with-number",
        "text-object",
        "yaml",
        "xml-name",
        "xml-property-name",
        "xml-ref",
        "xml-ref-to-all-of",
        "file-list-integer",
        "file-list-number",
        "file-list-boolean",
        "file-list-null",
        "file-list-object",
        "nullable-file-list-integer",
        "untyped-integer",
        "untyped-list-without-serializer",
        "untyped-items-without-serializer",
        "array-without-items-without-serializer",
        "untyped-items-with-serializer",
        "object-items-json",
        "object-items-xml",
        "file-list-with-integer-item-without-serializer",
        "encoded-string-null-without-serializer",
        "octet-stream-file-list-boolean",
    ],
)
def test_multipart_part_encoded_with_its_content_type(ctx, transport, content_type, schema, value, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {"type": "object", "properties": {"f": schema}},
                                "encoding": {"f": {"contentType": content_type}},
                            }
                        },
                    },
                }
            }
        },
        components={
            "schemas": {
                "Item": {"type": "object", "xml": {"name": "item"}},
                "Derived": {"allOf": [{"allOf": [{"$ref": "#/components/schemas/Item"}]}]},
            }
        },
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify(_received_parts())

    loaded = _load_schema(ctx, app, transport)
    case = loaded["/upload"]["POST"].Case(body={"f": value}, media_type="multipart/form-data")
    assert case.call().json() == expected


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("version", "definition", "body", "expected"),
    [
        (
            "3.1.0",
            {
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "encoded": {"type": "string", "contentEncoding": "base64"},
                                    "optional": {
                                        "anyOf": [{"type": "string", "contentEncoding": "base64"}, {"type": "null"}]
                                    },
                                    "declared": {"type": "string", "contentEncoding": "base64"},
                                    "media": {"type": "string", "contentMediaType": "application/octet-stream"},
                                    "text": {"type": "string"},
                                    "number": {"type": "number"},
                                },
                            },
                            "encoding": {"declared": {"contentType": "image/png"}},
                        }
                    },
                },
            },
            {"encoded": "aGk=", "optional": "aGk=", "declared": "PNG", "media": b"raw", "text": "plain", "number": 1.5},
            [
                ["declared", "image/png", "PNG"],
                ["encoded", "application/octet-stream", "aGk="],
                ["media", "text/plain", "raw"],
                ["number", "text/plain", "1.5"],
                ["optional", "application/octet-stream", "aGk="],
                ["text", "text/plain", "plain"],
            ],
        ),
        (
            "3.0.2",
            {
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "binary": {"type": "string", "format": "binary"},
                                    "files": FILE_LIST_SCHEMA,
                                    "byte": {"type": "string", "format": "byte"},
                                    "untyped": {},
                                },
                            }
                        }
                    },
                },
            },
            {"binary": b"bin", "files": [b"a", b"b"], "byte": "aGk=", "untyped": "raw"},
            [
                ["binary", "application/octet-stream", "bin"],
                ["byte", "text/plain", "aGk="],
                ["files", "application/octet-stream", "a"],
                ["files", "application/octet-stream", "b"],
                ["untyped", "application/octet-stream", "raw"],
            ],
        ),
        (
            "3.1.0",
            {
                "requestBody": {
                    "required": True,
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "object": {},
                                    "list": {},
                                    "choice": {"enum": ["a", "b"]},
                                    "image": {"contentMediaType": "image/png"},
                                    "optional": {"anyOf": [{}, {"type": "null"}]},
                                    "optional_text": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                                    "items": {"type": "array", "items": {}},
                                },
                            }
                        }
                    },
                },
            },
            {
                "object": {"a": 1},
                "list": ["x", 1],
                "choice": "a",
                "image": b"PNG",
                "optional": 1,
                "optional_text": "text",
                "items": ["x", 1],
            },
            [
                ["choice", "application/octet-stream", "a"],
                ["image", "application/octet-stream", "PNG"],
                ["items", "application/octet-stream", "1"],
                ["items", "application/octet-stream", "x"],
                ["list", "application/octet-stream", '["x", 1]'],
                ["object", "application/octet-stream", '{"a": 1}'],
                ["optional", "application/octet-stream", "1"],
                ["optional_text", "text/plain", "text"],
            ],
        ),
        (
            "2.0",
            {
                "consumes": ["multipart/form-data"],
                "parameters": [
                    {"name": "file", "in": "formData", "type": "file", "required": True},
                    {"name": "number", "in": "formData", "type": "number", "required": True},
                ],
            },
            {"file": b"PNG", "number": 1.5},
            [["file", "application/octet-stream", "PNG"], ["number", "text/plain", "1.5"]],
        ),
    ],
    ids=["openapi-3.1", "openapi-3.0", "openapi-3.1-untyped", "swagger-2.0"],
)
def test_multipart_form_fields_default_content_types(ctx, transport, version, definition, body, expected):
    app = ctx.openapi.make_flask_app({"/upload": {"post": {**definition}}}, version=version)

    # Swagger 2.0 schemas are served under `/api`.
    @app.route("/upload", methods=["POST"])
    @app.route("/api/upload", methods=["POST"])
    def upload():
        return jsonify(sorted(_received_parts()))

    loaded = _load_schema(ctx, app, transport)
    case = loaded["/upload"]["POST"].Case(body=body, media_type="multipart/form-data")
    assert case.call().json() == expected


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("version", "media_type_object", "body", "expected"),
    [
        (
            "3.2.0",
            {
                "schema": {"type": "array", "prefixItems": [{"type": "object"}, {}], "items": {"type": "string"}},
                "prefixEncoding": [{}, {"contentType": "image/png"}],
                "itemEncoding": {"contentType": "text/csv"},
            },
            [{"author": "x"}, b"PNG", "a,b", "c,d"],
            [
                [None, "application/json", '{"author": "x"}'],
                [None, "image/png", "PNG"],
                [None, "text/csv", "a,b"],
                [None, "text/csv", "c,d"],
            ],
        ),
        (
            "3.2.0",
            {
                "schema": {
                    "type": "array",
                    "prefixItems": [
                        {"type": "array"},
                        {"type": "array", "prefixItems": [{"$ref": "#/components/schemas/Item"}, {"type": "string"}]},
                    ],
                },
                "prefixEncoding": [
                    {},
                    {
                        "contentType": "multipart/mixed",
                        "prefixEncoding": [{"contentType": "application/xml"}, {}, {"contentType": "image/png"}],
                    },
                ],
            },
            [[1], [{"x": "1"}, "text", b"PNG"]],
            [
                [None, "application/json", "[1]"],
                [
                    None,
                    "multipart/mixed",
                    [
                        [None, "application/xml", "<item><x>1</x></item>"],
                        [None, "text/plain", "text"],
                        [None, "image/png", "PNG"],
                    ],
                ],
            ],
        ),
        (
            "3.1.0",
            {
                "schema": {
                    "type": "array",
                    "prefixItems": [
                        {"type": "string"},
                        {"type": "integer"},
                        {"type": "array"},
                        {"type": "string", "contentEncoding": "base64"},
                        {"type": "string", "format": "binary"},
                        {"anyOf": [{"type": "object"}, {"type": "null"}]},
                        {"allOf": [{"$ref": "#/components/schemas/Item"}]},
                        {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]},
                    ],
                }
            },
            ["text", 5, [1, 2], "aGk=", b"bin", {"a": 1}, {"x": "1"}, [3], b"raw"],
            [
                [None, "text/plain", "text"],
                [None, "text/plain", "5"],
                [None, "application/json", "[1, 2]"],
                [None, "application/octet-stream", "aGk="],
                [None, "application/octet-stream", "bin"],
                [None, "application/json", '{"a": 1}'],
                [None, "application/json", '{"x": "1"}'],
                [None, "application/json", "[3]"],
                [None, "application/octet-stream", "raw"],
            ],
        ),
        (
            "3.0.2",
            {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}},
            [{"x": "1"}, {"x": "2"}],
            [[None, "application/json", '{"x": "1"}'], [None, "application/json", '{"x": "2"}']],
        ),
        (
            "3.1.0",
            {
                "schema": {
                    "type": "array",
                    "prefixItems": [{"$ref": "#/components/schemas/Any", "type": "object"}],
                    "items": {"anyOf": [{"$ref": "#/components/schemas/Any", "type": "object"}, {"type": "null"}]},
                }
            },
            [{"x": "1"}, {"x": "2"}],
            [[None, "application/json", '{"x": "1"}'], [None, "application/json", '{"x": "2"}']],
        ),
        (
            "3.2.0",
            {"schema": {"type": "array", "items": {}}, "itemEncoding": {"contentType": "image/jpg"}},
            [[None], {"a": 1}, b"JPG"],
            [[None, "image/jpg", "[null]"], [None, "image/jpg", '{"a": 1}'], [None, "image/jpg", "JPG"]],
        ),
    ],
    ids=[
        "by-position",
        "nested",
        "defaults",
        "ref-items",
        "type-next-to-ref-items",
        "untyped-items-without-serializer",
    ],
)
def test_multipart_mixed_array_items_are_unnamed_parts(ctx, transport, version, media_type_object, body, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": {"required": True, "content": {"multipart/mixed": media_type_object}},
                }
            }
        },
        version=version,
        components={"schemas": {"Item": {"type": "object", "xml": {"name": "item"}}, "Any": {}}},
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify([request.mimetype, _received_parts()])

    loaded = _load_schema(ctx, app, transport)
    case = loaded["/upload"]["POST"].Case(body=body, media_type="multipart/mixed")
    assert case.call().json() == ["multipart/mixed", expected]


def test_multipart_mixed_array_body_for_undeclared_media_type(ctx):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body({}, required=None),
        },
    )
    case = operation.Case(body=[{"a": 1}, "x"], media_type="multipart/mixed")
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1")
    boundary = kwargs["headers"]["Content-Type"].removeprefix("multipart/mixed; boundary=")
    assert (
        kwargs["data"]
        == (
            f'--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n{{"a": 1}}\r\n'
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\nx\r\n--{boundary}--\r\n"
        ).encode()
    )


def test_multipart_array_part_items_need_a_serializer(ctx):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"f": {"type": "array", "items": {"type": "integer"}}},
                        },
                        "encoding": {"f": {"contentType": "model/stl"}},
                    }
                },
            },
        },
    )
    case = operation.Case(body={"f": [1]}, media_type="multipart/form-data")
    with pytest.raises(SerializationNotPossible, match="model/stl"):
        case.as_transport_kwargs(base_url="http://h")


@pytest.mark.parametrize(
    "schema",
    [True, {"type": "object"}, {"type": "object", "properties": {"other": {"type": "string"}}}],
    ids=["boolean-schema", "no-properties", "undeclared-part"],
)
def test_multipart_xml_part_without_declared_schema_uses_part_name(ctx, schema):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "content": {
                    "multipart/form-data": {
                        "schema": schema,
                        "encoding": {"f": {"contentType": "application/xml"}},
                    }
                },
            },
        },
    )
    case = operation.Case(body={"f": {"x": "1"}}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://h")["files"] == [
        ("f", (None, b"<f><x>1</x></f>", "application/xml"))
    ]


def test_multipart_nested_object_serializes_as_json(ctx, case_factory):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "consumes": ["multipart/form-data"],
            "parameters": [
                {
                    "name": "formData",
                    "in": "formData",
                    "required": True,
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                    },
                }
            ],
        },
        version="2.0",
    )
    case = case_factory(
        operation=operation,
        body={"formData": {"slot": {"value": "x"}}},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert serialized["files"] == [("formData", (None, b'{"slot": {"value": "x"}}', "application/json"))]


def _multipart_payload(serialized: dict, name: str) -> bytes:
    [(part_name, payload)] = [(n, p) for n, p in serialized["files"] if n == name]
    assert part_name == name
    # The multipart wrapper is either flat bytes or (filename, content[, content_type]); flatten.
    if isinstance(payload, tuple):
        return payload[1]
    return payload


def _multipart_content_type(serialized: dict, name: str) -> str | None:
    payloads = [p for n, p in serialized["files"] if n == name]
    assert payloads, f"no part named {name!r}"
    for payload in payloads:
        if isinstance(payload, tuple) and len(payload) >= 3:
            return payload[2]
    return None


def _multipart_upload_app(ctx, properties: dict, media_type: str):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": properties}, media_type=media_type
                    ),
                }
            }
        }
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify(
            {
                "content_type": request.headers.get("Content-Type", ""),
                "files": {name: request.files[name].read().decode("latin-1") for name in request.files},
                "filenames": {name: request.files[name].filename for name in request.files},
                "form": dict(request.form),
                "raw": request.get_data().decode("latin-1"),
            }
        )

    return app


def _multipart_upload_echo(ctx, properties: dict, media_type: str):
    app = _multipart_upload_app(ctx, properties, media_type)
    return schemathesis.openapi.from_wsgi("/openapi.json", app)["/upload"]["POST"]


def test_wsgi_multipart_binary_property_arrives_as_a_file(ctx):
    operation = _multipart_upload_echo(
        ctx,
        {"file": {"type": "string", "format": "binary"}, "note": {"type": "string"}},
        "multipart/form-data",
    )
    case = operation.Case(body={"file": b"\x01\x02data", "note": "hello"}, media_type="multipart/form-data")
    received = case.call().json()
    assert (received["files"], received["filenames"], received["form"]) == (
        {"file": "\x01\x02data"},
        {"file": "file"},
        {"note": "hello"},
    )


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize("media_type", ["multipart/form-data", "application/json"], ids=["multipart", "json"])
@pytest.mark.parametrize("body", [NOT_SET, {"note": "generated"}], ids=["no-body", "body"])
@pytest.mark.parametrize("data", [None, {"note": "passed"}], ids=["no-data", "data"])
def test_files_passed_to_call_replace_the_body(ctx, transport, data, body, media_type):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, media_type)
    case = _load_schema(ctx, app, transport)["/upload"]["POST"].Case(body=body, media_type=media_type)
    response = case.call(files={"a": b"1", "b": ("b.csv", BytesIO(b"2"), "text/csv"), "c": (None, "3")}, data=data)
    received = response.json()
    assert (received["files"], received["filenames"], received["form"]) == (
        {"a": "1", "b": "2"},
        {"a": "a", "b": "b.csv"},
        {"c": "3", **(data or {})},
    )
    # The reported request is the one the application received.
    assert (response.request.headers["Content-Type"], response.request.body.decode()) == (
        received["content_type"],
        received["raw"],
    )


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize("media_type", ["multipart/form-data", "application/json"], ids=["multipart", "json"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"data": {"note": ["a", "b"]}},
        {"data": [("note", "a"), ("note", "b")]},
        {"data": {"note": ["a", "b"]}, "files": {}},
    ],
    ids=["mapping", "pairs", "empty-files"],
)
def test_form_data_passed_to_call_replaces_the_body(ctx, transport, media_type, arguments):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, media_type)
    case = _load_schema(ctx, app, transport)["/upload"]["POST"].Case(body={"note": "generated"}, media_type=media_type)
    response = case.call(**arguments)
    received = response.json()
    assert (received["content_type"], received["raw"]) == ("application/x-www-form-urlencoded", "note=a&note=b")
    assert (response.request.headers["Content-Type"], response.request.body) == (
        received["content_type"],
        received["raw"],
    )


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        ("application/x-www-form-urlencoded", "application/json"),
        ("multipart/form-data", "application/json"),
        ("text/plain", "application/json"),
        ("application/vnd.api+json", "application/vnd.api+json"),
        ("application/yaml", "application/yaml"),
        ("application/x-ndjson", "application/x-ndjson"),
    ],
    ids=["urlencoded", "multipart", "text", "vendor-json", "yaml", "json-lines"],
)
def test_json_passed_to_call_replaces_the_body(ctx, transport, media_type, expected):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, media_type)
    case = _load_schema(ctx, app, transport)["/upload"]["POST"].Case(body={"note": "generated"}, media_type=media_type)
    response = case.call(json={"note": "passed"})
    received = response.json()
    assert (received["content_type"], received["raw"]) == (expected, '{"note": "passed"}')
    assert (response.request.headers["Content-Type"], response.request.body.decode()) == (
        received["content_type"],
        received["raw"],
    )


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({"files": {}}, ""), ({"data": "passed"}, "passed"), ({"data": b"passed"}, "passed")],
    ids=["empty-files", "text", "bytes"],
)
def test_raw_body_passed_to_call_is_not_declared_as_multipart(ctx, transport, arguments, expected):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, "multipart/form-data")
    case = _load_schema(ctx, app, transport)["/upload"]["POST"].Case(
        body={"note": "generated"}, media_type="multipart/form-data"
    )
    response = case.call(**arguments)
    received = response.json()
    assert (received["content_type"], received["raw"]) == ("", expected)
    assert "Content-Type" not in response.request.headers


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    "arguments",
    [{"files": {"a": b"1"}}, {"data": {"note": "a"}}, {"json": {"note": "a"}}],
    ids=["files", "data", "json"],
)
def test_body_passed_to_call_keeps_explicit_content_type(ctx, transport, arguments):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, "multipart/form-data")
    case = _load_schema(ctx, app, transport)["/upload"]["POST"].Case()
    response = case.call(headers={"content-type": "application/octet-stream"}, **arguments)
    received = response.json()
    assert (response.request.headers["Content-Type"], received["content_type"]) == (
        "application/octet-stream",
        "application/octet-stream",
    )
    assert received["raw"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"files": {"kind": (None, "a")}, "data": {"note": "b"}},
        {"data": {"note": "b", "kind": "a"}},
        {"data": [("note", "b"), ("kind", "a")]},
    ],
    ids=["files", "mapping", "pairs"],
)
def test_wsgi_form_passed_to_call_with_multipart_header_is_readable(ctx, arguments):
    operation = _multipart_upload_echo(ctx, {"note": {"type": "string"}}, "application/json")
    response = operation.Case().call(headers={"Content-Type": "multipart/form-data"}, **arguments)
    received = response.json()
    assert (received["content_type"].partition(";")[0], received["form"]) == (
        "multipart/form-data",
        {"note": "b", "kind": "a"},
    )
    assert (response.request.headers["Content-Type"], response.request.body.decode()) == (
        received["content_type"],
        received["raw"],
    )


@pytest.mark.parametrize("media_type", ["multipart/mixed", "multipart/related"], ids=["mixed", "related"])
def test_wsgi_non_form_multipart_body_arrives_intact(ctx, media_type):
    operation = _multipart_upload_echo(ctx, {"note": {"type": "string"}}, media_type)
    received = operation.Case(body={"note": "hello"}, media_type=media_type).call().json()
    sent_media_type, _, boundary = received["content_type"].partition("; boundary=")
    boundary = boundary.strip('"')
    assert (sent_media_type, received["raw"]) == (
        media_type,
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="note"\r\n\r\nhello\r\n--{boundary}--\r\n',
    )


@pytest.mark.parametrize("media_type", ["multipart/mixed", "multipart/related"], ids=["mixed", "related"])
def test_requests_non_form_multipart_body_arrives_intact(ctx, media_type):
    app = _multipart_upload_app(ctx, {"note": {"type": "string"}}, media_type)
    operation = ctx.openapi.load_app_schema(app)["/upload"]["POST"]
    received = operation.Case(body={"note": "hello"}, media_type=media_type).call().json()
    sent_media_type, _, boundary = received["content_type"].partition("; boundary=")
    assert (sent_media_type, received["raw"]) == (
        media_type,
        f'--{boundary}\r\nContent-Disposition: form-data; name="note"\r\n\r\nhello\r\n--{boundary}--\r\n',
    )


def test_multipart_ref_to_object_serializes_as_json(ctx, case_factory):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"part": {"$ref": "#/components/schemas/Inner"}},
                },
                media_type="multipart/form-data",
            ),
        },
        components={
            "schemas": {
                "Inner": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                }
            }
        },
    )
    case = case_factory(
        operation=operation,
        body={"part": {"value": "x"}},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_payload(serialized, "part") == b'{"value": "x"}'


def test_multipart_ref_to_scalar_is_not_json_encoded(ctx, case_factory):
    # A `$ref` to a primitive must NOT be JSON-encoded; the wire bytes should be the raw value,
    # not a JSON-quoted form like b'"raw"'.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"part": {"$ref": "#/components/schemas/Token"}},
                },
                media_type="multipart/form-data",
            ),
        },
        components={"schemas": {"Token": {"type": "string"}}},
    )
    case = case_factory(
        operation=operation,
        body={"part": "raw"},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_payload(serialized, "part") == "raw"


@pytest.mark.parametrize(
    "properties, encoding, body, expected",
    [
        (
            {"file": {"type": "string", "format": "binary"}},
            {},
            {"file": b"abc", "kind": "a"},
            [("file", ("file", b"abc", "application/octet-stream")), ("kind", (None, "a"))],
        ),
        (
            {"files": {"type": "array", "items": {"type": "string", "format": "binary"}}},
            {},
            {"files": [b"a", b"b"], "kind": "a"},
            [
                ("files", ("files", b"a", "application/octet-stream")),
                ("files", ("files", b"b", "application/octet-stream")),
                ("kind", (None, "a")),
            ],
        ),
        (
            {"meta": {"type": "object", "properties": {"x": {"type": "integer"}}}},
            {},
            {"meta": {"x": 1}, "kind": "a"},
            [("meta", (None, b'{"x": 1}', "application/json")), ("kind", (None, "a"))],
        ),
        (
            {"doc": {"type": "object", "xml": {"name": "item"}}},
            {"doc": {"contentType": "application/xml"}},
            {"doc": {"x": "1"}, "kind": "a"},
            [("doc", (None, b"<item><x>1</x></item>", "application/xml")), ("kind", (None, "a"))],
        ),
        (
            {"tags": {"$ref": "#/components/schemas/Tags"}},
            {"tags": {"contentType": "application/xml"}},
            {"tags": [{"n": 1}], "kind": "a"},
            [("tags", (None, b"<tag><n>1</n></tag>", "application/xml")), ("kind", (None, "a"))],
        ),
        (
            {"tags": {"type": "array", "items": {}}},
            {},
            {"tags": [1, "x"], "kind": "a"},
            [
                ("tags", (None, b"1", "application/octet-stream")),
                ("tags", (None, "x", "application/octet-stream")),
                ("kind", (None, "a")),
            ],
        ),
        (
            {"tags": {"type": "array", "items": {"$ref": "#/components/schemas/Any"}}},
            {},
            {"tags": [1, "x"], "kind": "a"},
            [
                ("tags", (None, b"1", "application/octet-stream")),
                ("tags", (None, "x", "application/octet-stream")),
                ("kind", (None, "a")),
            ],
        ),
    ],
    ids=["file", "file-array", "object", "xml", "xml-array-of-refs", "untyped-items", "untyped-items-ref"],
)
@pytest.mark.parametrize("declared", ["inline", "ref"])
def test_multipart_parts_of_body_behind_ref(ctx, declared, properties, encoding, body, expected):
    # The `kind` reference keeps a referenced body bundled with a `$ref` at its root
    upload = {"type": "object", "properties": {**properties, "kind": {"$ref": "#/components/schemas/Kind"}}}
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": upload if declared == "inline" else {"$ref": "#/components/schemas/Upload"},
                        "encoding": encoding,
                    }
                },
            },
        },
        components={
            "schemas": {
                "Upload": upload,
                "Kind": {"type": "string", "enum": ["a"]},
                "Any": {},
                "Tags": {"type": "array", "xml": {"wrapped": True}, "items": {"$ref": "#/components/schemas/Tag"}},
                "Tag": {"type": "object", "xml": {"name": "tag"}, "properties": {"n": {"type": "integer"}}},
            }
        },
    )
    case = operation.Case(body=body, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == expected


@pytest.mark.parametrize("declared", ["inline", "ref"])
def test_multipart_swagger2_body_parameter_behind_ref(ctx, declared):
    # The `kind` reference keeps a referenced body bundled with a `$ref` at its root
    upload = {
        "type": "object",
        "properties": {"file": {"type": "string", "format": "binary"}, "kind": {"$ref": "#/definitions/Kind"}},
    }
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "consumes": ["multipart/form-data"],
            "parameters": [
                ctx.openapi.parameter(
                    "body", "body", upload if declared == "inline" else {"$ref": "#/definitions/Upload"}, required=None
                )
            ],
        },
        version="2.0",
        definitions={"Upload": upload, "Kind": {"type": "string"}},
    )
    case = operation.Case(body={"file": b"abc", "kind": "a"}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == [
        ("file", ("file", b"abc", "application/octet-stream")),
        ("kind", (None, "a")),
    ]


@pytest.mark.parametrize(
    "media_type",
    ["multipart/form-data", "multipart/form-data; charset=utf-8"],
    ids=["plain", "with-charset"],
)
def test_multipart_swagger2_form_data_fields_sent_as_parts(ctx, media_type):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "consumes": [media_type],
            "parameters": [{"name": "name", "in": "formData", "type": "string", "required": True}],
        },
        version="2.0",
    )
    case = operation.Case(body={"name": "a"}, media_type=media_type)
    kwargs = case.as_transport_kwargs(base_url="http://127.0.0.1")
    assert (kwargs["files"], kwargs["data"]) == ([("name", (None, "a"))], None)


def test_multipart_nullable_object_property_serializes_as_json(ctx, case_factory):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "part": {
                            "type": ["object", "null"],
                            "properties": {"value": {"type": "string"}},
                        }
                    },
                },
                media_type="multipart/form-data",
            ),
        },
        version="3.1.0",
    )
    case = case_factory(
        operation=operation,
        body={"part": {"value": "x"}},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_payload(serialized, "part") == b'{"value": "x"}'


def test_multipart_property_without_type_but_with_properties_serializes_as_json(ctx, case_factory):
    # Property schema with no `type` but with `properties` keyword — still structural.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"part": {"properties": {"value": {"type": "string"}}}},
                },
                media_type="multipart/form-data",
            ),
        },
    )
    case = case_factory(
        operation=operation,
        body={"part": {"value": "x"}},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_payload(serialized, "part") == b'{"value": "x"}'


def test_multipart_boolean_property_schema_is_left_alone(ctx, case_factory):
    # JSON Schema 2020-12 allows `true` as a property schema (accept anything).
    # The default-JSON pass must skip it (no `type`, not a dict-with-structural-keys)
    # rather than crash or stringify with repr.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"part": True}}, media_type="multipart/form-data"
            ),
        },
        version="3.1.0",
    )
    case = case_factory(
        operation=operation,
        body={"part": "raw"},
        media_type="multipart/form-data",
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_payload(serialized, "part") == "raw"


def test_multipart_boolean_schema_does_not_crash(ctx, case_factory):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(True, media_type="multipart/form-data"),
        },
        version="3.1.0",
    )
    case = case_factory(
        operation=operation,
        body={"part": "value"},
        media_type="multipart/form-data",
    )
    # Should not raise AttributeError on the boolean schema; we just want the call to succeed.
    REQUESTS_TRANSPORT.serialize_case(case)


_SWAGGER2_BINARY_ARRAY_SCHEMA = {
    "paths": {
        "/upload": {
            "post": {
                "consumes": ["multipart/form-data"],
                "parameters": [
                    {
                        "name": "files",
                        "in": "formData",
                        "required": True,
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            }
        }
    },
    "version": "2.0",
}


@pytest.mark.parametrize(
    ("load_kwargs", "body", "field", "expected", "case_kwargs"),
    [
        (
            {
                "paths": {
                    "/upload": {
                        "post": {
                            "consumes": ["multipart/form-data"],
                            "parameters": [
                                {
                                    "name": "formData",
                                    "in": "formData",
                                    "required": True,
                                    "type": "object",
                                    "additionalProperties": {
                                        "type": "object",
                                        "properties": {"value": {"type": "string"}},
                                    },
                                }
                            ],
                            "responses": {"200": {"description": "OK"}},
                        }
                    }
                },
                "version": "2.0",
            },
            {"formData": {"slot": {"value": "x"}}},
            "formData",
            "application/json",
            {},
        ),
        (
            {
                "paths": {
                    "/upload": {
                        "post": {
                            "requestBody": {
                                "required": True,
                                "content": {
                                    "multipart/form-data": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "parts": {
                                                    "type": "array",
                                                    "items": {"$ref": "#/components/schemas/Inner"},
                                                }
                                            },
                                        }
                                    }
                                },
                            },
                            "responses": {"200": {"description": "OK"}},
                        }
                    }
                },
                "components": {"schemas": {"Inner": {"type": "object", "properties": {"value": {"type": "string"}}}}},
            },
            {"parts": [{"value": "x"}]},
            "parts",
            "application/json",
            {},
        ),
        (
            {
                "paths": {
                    "/upload": {
                        "post": {
                            "requestBody": {
                                "required": True,
                                "content": {
                                    "multipart/form-data": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {"note": {"type": "string"}},
                                        }
                                    }
                                },
                            },
                            "responses": {"200": {"description": "OK"}},
                        }
                    }
                },
            },
            {"note": "hello"},
            "note",
            None,
            {},
        ),
        (
            _SWAGGER2_BINARY_ARRAY_SCHEMA,
            {"files": [b"\x01", b"\x02"]},
            "files",
            "application/octet-stream",
            {},
        ),
        (
            _SWAGGER2_BINARY_ARRAY_SCHEMA,
            {"files": [b"\x01", b"\x02"]},
            "files",
            "image/png",
            {"multipart_content_types": {"files": "image/png"}},
        ),
    ],
    ids=[
        "swagger2-object",
        "openapi3-array-of-ref",
        "openapi3-scalar-noop",
        "swagger2-binary-array",
        "swagger2-binary-array-user-override",
    ],
)
def test_multipart_part_content_type(ctx, case_factory, load_kwargs, body, field, expected, case_kwargs):
    # Text values get no JSON content type, which would wrap them in quotes on the wire.
    schema = ctx.openapi.load_schema(**load_kwargs)
    case = case_factory(
        operation=schema["/upload"]["POST"],
        method="POST",
        body=body,
        media_type="multipart/form-data",
        **case_kwargs,
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert _multipart_content_type(serialized, field) == expected


@pytest.mark.parametrize(
    ("part", "expected"),
    [
        ({"type": "object"}, "application/json"),
        ({"type": "array"}, "application/octet-stream"),
        ({"type": ["array", "null"]}, "application/octet-stream"),
        ({"type": ["string", "null"]}, None),
        ({"additionalProperties": {"type": "string"}}, "application/json"),
        ({"items": {}}, "application/octet-stream"),
        ({"anyOf": [{"type": "null"}]}, "application/octet-stream"),
        ({}, "application/octet-stream"),
    ],
    ids=[
        "object",
        "array-without-items",
        "type-list-array",
        "type-list-scalar",
        "untyped-additional-properties",
        "untyped-items",
        "only-null-alternative",
        "empty",
    ],
)
def test_multipart_structured_part_defaults_to_json(ctx, case_factory, part, expected):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"part": part}}, media_type="multipart/form-data"
            ),
        },
        version="3.1.0",
    )
    case = case_factory(operation=operation, body={"part": "x"}, media_type="multipart/form-data")
    assert _multipart_content_type(REQUESTS_TRANSPORT.serialize_case(case), "part") == expected


def test_multipart_part_serialized_with_selected_content_type(ctx, case_factory):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {"type": "object", "properties": {"meta": {"type": "object"}}},
                        "encoding": {"meta": {"contentType": "application/xml, application/json"}},
                    }
                },
            },
        },
    )
    case = case_factory(
        operation=operation,
        body={"meta": {"a": 1}},
        media_type="multipart/form-data",
        multipart_content_types={"meta": "application/json"},
    )
    assert _multipart_payload(REQUESTS_TRANSPORT.serialize_case(case), "meta") == b'{"a": 1}'


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
def test_multipart_binary_filename_behind_alias_body_ref(ctx, version):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"$ref": "#/components/schemas/Upload"}, media_type="multipart/form-data"
            ),
        },
        version=version,
        components={
            "schemas": {
                "Meta": {"type": "string"},
                "UploadBase": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "meta": {"$ref": "#/components/schemas/Meta"},
                    },
                },
                "Upload": {"$ref": "#/components/schemas/UploadBase"},
            }
        },
    )
    case = operation.Case(body={"file": b"abc"}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == [
        ("file", ("file", b"abc", "application/octet-stream"))
    ]


@pytest.mark.parametrize(
    ("items", "encoding", "tags", "expected"),
    [
        (
            {"type": "string"},
            {},
            ["hello world", "x"],
            [("tags", (None, "hello world")), ("tags", (None, "x")), ("n", (None, 0))],
        ),
        (
            {"type": "integer"},
            {},
            [1, 2],
            [("tags", (None, 1)), ("tags", (None, 2)), ("n", (None, 0))],
        ),
        (
            {"type": "string"},
            {"tags": {"contentType": "text/csv"}},
            ["hello world"],
            [("tags", (None, "hello world", "text/csv")), ("n", (None, 0))],
        ),
        (
            {"type": "object", "properties": {"v": {"type": "string"}}},
            {},
            [{"v": "x"}, {"v": "y"}],
            [
                ("tags", (None, b'{"v": "x"}', "application/json")),
                ("tags", (None, b'{"v": "y"}', "application/json")),
                ("n", (None, 0)),
            ],
        ),
    ],
    ids=["array-of-strings", "array-of-integers", "array-of-strings-with-encoding", "array-of-objects"],
)
def test_multipart_array_parts_follow_items_type(ctx, case_factory, items, encoding, tags, expected):
    # Primitive items default to plain text parts, so a JSON label would make servers reject the raw payload.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"tags": {"type": "array", "items": items}, "n": {"type": "integer"}},
                        },
                        "encoding": encoding,
                    }
                },
            },
        },
    )
    case = case_factory(
        operation=operation,
        body={"tags": tags, "n": 0},
        media_type="multipart/form-data",
    )
    assert REQUESTS_TRANSPORT.serialize_case(case)["files"] == expected


META = {"type": "object", "properties": {"a": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("meta", "value", "expected"),
    [
        ({"anyOf": [META, {"type": "null"}]}, {"a": 1}, [("meta", (None, b'{"a": 1}', "application/json"))]),
        ({"oneOf": [META, {"type": "null"}]}, {"a": 1}, [("meta", (None, b'{"a": 1}', "application/json"))]),
        (
            {"anyOf": [{"$ref": "#/components/schemas/Meta"}, {"type": "null"}]},
            {"a": 1},
            [("meta", (None, b'{"a": 1}', "application/json"))],
        ),
        (
            {"allOf": [{"$ref": "#/components/schemas/Meta"}], "description": "Metadata"},
            {"a": 1},
            [("meta", (None, b'{"a": 1}', "application/json"))],
        ),
        (
            {"anyOf": [{"type": "array", "items": META}, {"type": "null"}]},
            [{"a": 1}, {"a": 2}],
            [("meta", (None, b'{"a": 1}', "application/json")), ("meta", (None, b'{"a": 2}', "application/json"))],
        ),
        (
            {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
            ["x", "y"],
            [("meta", (None, "x")), ("meta", (None, "y"))],
        ),
        ({"anyOf": [{"type": "string"}, META]}, "text", [("meta", (None, "text"))]),
    ],
    ids=[
        "optional-object",
        "one-of-object",
        "ref-branch",
        "all-of-ref",
        "optional-array-of-objects",
        "optional-array-of-strings",
        "string-or-object",
    ],
)
def test_multipart_optional_structured_parts_are_json(ctx, case_factory, meta, value, expected):
    # Optional fields declare their structure in an `anyOf` branch next to `null`.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"meta": meta}}, media_type="multipart/form-data"
            ),
        },
        version="3.1.0",
        components={"schemas": {"Meta": META}},
    )
    case = case_factory(operation=operation, body={"meta": value}, media_type="multipart/form-data")
    assert REQUESTS_TRANSPORT.serialize_case(case)["files"] == expected


def test_unknown_multipart_fields_openapi3(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "data": {"type": "string", "format": "binary"},
                        "note": {"type": "string"},
                    },
                    "required": ["data", "note"],
                },
                media_type="multipart/form-data",
            ),
        },
    )
    case = operation.Case(
        body={"data": b"\x92\x42", "note": "foo", "unknown": "seen"}, media_type="multipart/form-data"
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert serialized["files"] == [
        ("data", ("data", b"\x92B", "application/octet-stream")),
        ("note", (None, "foo")),
        ("unknown", (None, "seen")),
    ]


@pytest.mark.parametrize(
    "encoding,expected_filename",
    [
        # No encoding: field name is used as filename for binary parts and list items
        (None, "attachment"),
        # encoding.headers.Content-Disposition.schema.example provides filename
        (
            {
                "attachment": {
                    "headers": {
                        "Content-Disposition": {
                            "schema": {
                                "type": "string",
                                "example": 'form-data; name="attachment"; filename="test.pdf"',
                            }
                        }
                    }
                }
            },
            "test.pdf",
        ),
        # encoding.headers.Content-Disposition.example (no schema wrapping)
        (
            {
                "attachment": {
                    "headers": {
                        "Content-Disposition": {
                            "example": 'form-data; name="attachment"; filename="doc.pdf"',
                        }
                    }
                }
            },
            "doc.pdf",
        ),
        (
            {"attachment": {"headers": {"Content-Disposition": {"example": "form-data; filename=raw.bin"}}}},
            "raw.bin",
        ),
        (
            {"attachment": {"headers": {"Content-Disposition": {"example": 'form-data; name="attachment"'}}}},
            "attachment",
        ),
    ],
    ids=["field-name-fallback", "schema-example", "header-example", "unquoted-filename", "no-filename"],
)
@pytest.mark.parametrize(
    "property_schema, value, sent",
    [
        ({"type": "string", "format": "binary"}, b"\x92\x42", [b"\x92B"]),
        ({"type": "array", "items": {"type": "string", "format": "binary"}}, [b"\x01", b"\x02"], [b"\x01", b"\x02"]),
    ],
    ids=["single", "list"],
)
def test_multipart_binary_part_filename(ctx, encoding, expected_filename, property_schema, value, sent):
    content: dict = {"schema": {"type": "object", "properties": {"attachment": property_schema}}}
    if encoding is not None:
        content["encoding"] = encoding
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": {
                "required": True,
                "content": {"multipart/form-data": content},
            },
        },
    )
    case = operation.Case(body={"attachment": value}, media_type="multipart/form-data")
    assert REQUESTS_TRANSPORT.serialize_case(case)["files"] == [
        ("attachment", (expected_filename, part, "application/octet-stream")) for part in sent
    ]


@pytest.mark.parametrize(
    "value, expected_filename",
    [(b"\x89PNG\r\n\x1a\n\x00", "attachment.png"), (b"%PDF-1.4\n", "attachment.pdf"), (b"\x92B", "attachment")],
    ids=["png", "pdf", "unknown"],
)
def test_multipart_binary_field_filename_extension(ctx, value, expected_filename):
    # Servers pick the decoder or storage format from the extension.
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"attachment": {"type": "string", "format": "binary"}},
                },
                media_type="multipart/form-data",
            ),
        },
    )
    case = operation.Case(body={"attachment": value}, media_type="multipart/form-data")
    assert REQUESTS_TRANSPORT.serialize_case(case)["files"] == [
        ("attachment", (expected_filename, value, "application/octet-stream"))
    ]


@pytest.mark.parametrize(
    "property_schema, value, expected",
    [
        ({"type": "string", "format": "binary"}, b"abc", [("file", ("file", b"abc", "application/octet-stream"))]),
        ({"$ref": "#/components/schemas/File"}, b"abc", [("file", ("file", b"abc", "application/octet-stream"))]),
        (
            {"type": "array", "items": {"$ref": "#/components/schemas/File"}},
            [b"a", b"b"],
            [
                ("file", ("file", b"a", "application/octet-stream")),
                ("file", ("file", b"b", "application/octet-stream")),
            ],
        ),
        (
            {"$ref": "#/components/schemas/Files"},
            [b"a", b"b"],
            [
                ("file", ("file", b"a", "application/octet-stream")),
                ("file", ("file", b"b", "application/octet-stream")),
            ],
        ),
    ],
    ids=["inline", "ref", "ref-items", "ref-array"],
)
@pytest.mark.parametrize("body_is_ref", [False, True], ids=["inline-body", "ref-body"])
def test_multipart_binary_property_filename_behind_ref(ctx, body_is_ref, property_schema, value, expected):
    upload = {"type": "object", "properties": {"file": property_schema}}
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"$ref": "#/components/schemas/Upload"} if body_is_ref else upload, media_type="multipart/form-data"
            ),
        },
        components={
            "schemas": {
                "Upload": upload,
                "File": {"type": "string", "format": "binary"},
                "Files": {"type": "array", "items": {"$ref": "#/components/schemas/File"}},
            }
        },
    )
    case = operation.Case(body={"file": value}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == expected


BINARY = {"type": "string", "format": "binary"}
NULL = {"type": "null"}


@pytest.mark.parametrize(
    "property_schema, value, expected",
    [
        ({"anyOf": [BINARY, NULL]}, b"abc", [("file", ("file", b"abc", "application/octet-stream"))]),
        (
            {"anyOf": [{"type": "array", "items": BINARY}, NULL]},
            [b"a", b"b"],
            [
                ("file", ("file", b"a", "application/octet-stream")),
                ("file", ("file", b"b", "application/octet-stream")),
            ],
        ),
        (
            {"oneOf": [{"type": "array", "items": BINARY}, NULL]},
            [b"a", b"b"],
            [
                ("file", ("file", b"a", "application/octet-stream")),
                ("file", ("file", b"b", "application/octet-stream")),
            ],
        ),
        (
            {"anyOf": [{"$ref": "#/components/schemas/File"}, NULL]},
            b"abc",
            [("file", ("file", b"abc", "application/octet-stream"))],
        ),
        (
            {"anyOf": [{"$ref": "#/components/schemas/Files"}, NULL]},
            [b"a", b"b"],
            [
                ("file", ("file", b"a", "application/octet-stream")),
                ("file", ("file", b"b", "application/octet-stream")),
            ],
        ),
        (
            {"anyOf": [{"type": "array", "items": {"contentMediaType": "application/octet-stream"}}, NULL]},
            [b"a"],
            [("file", ("file", b"a", "application/octet-stream"))],
        ),
        (
            {"allOf": [{"$ref": "#/components/schemas/File"}], "description": "Avatar"},
            b"abc",
            [("file", ("file", b"abc", "application/octet-stream"))],
        ),
        ({"anyOf": [{"type": "string"}, NULL]}, "text", [("file", (None, "text"))]),
    ],
    ids=[
        "optional",
        "optional-list",
        "one-of-list",
        "ref-branch",
        "ref-array-branch",
        "content-media-type",
        "all-of",
        "text",
    ],
)
def test_multipart_optional_binary_property_keeps_filename(ctx, property_schema, value, expected):
    # Optional upload fields declare their file schema inside `anyOf` with `null`.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"file": property_schema}}, media_type="multipart/form-data"
            ),
        },
        version="3.1.0",
        components={
            "schemas": {"File": BINARY, "Files": {"type": "array", "items": {"$ref": "#/components/schemas/File"}}}
        },
    )
    case = operation.Case(body={"file": value}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == expected


@pytest.mark.parametrize("transport", ["wsgi", "http"])
@pytest.mark.parametrize(
    ("version", "operation", "body", "expected"),
    [
        (
            "2.0",
            {
                "consumes": ["multipart/form-data"],
                "parameters": [
                    {"name": "description", "in": "formData", "type": "string"},
                    {"name": "tags", "in": "formData", "type": "array", "items": {"type": "string"}},
                    {"name": "upload", "in": "formData", "type": "file"},
                ],
            },
            {"description": "hello", "tags": ["a", "b"], "upload": b"x", "unknown": "seen"},
            {
                "form": {"description": ["hello"], "tags": ["a,b"], "unknown": ["seen"]},
                "files": {"upload": ["upload"]},
            },
        ),
        (
            "2.0",
            {
                "consumes": ["multipart/form-data"],
                "parameters": [
                    {
                        "name": "body",
                        "in": "body",
                        "schema": {
                            "type": "object",
                            "properties": {"data": {"type": "string", "format": "binary"}, "note": {"type": "string"}},
                        },
                    }
                ],
            },
            {"data": b"x", "note": "foo"},
            {"form": {"note": ["foo"]}, "files": {"data": ["data"]}},
        ),
        (
            "2.0",
            {"consumes": ["multipart/form-data"], "parameters": [{"name": "body", "in": "body"}]},
            {"note": "foo"},
            {"form": {"note": ["foo"]}, "files": {}},
        ),
        (
            "3.0.2",
            {
                "requestBody": {
                    "content": {
                        "multipart/form-data": {
                            "schema": {"type": "object", "properties": {"note": {"type": "string"}}}
                        }
                    }
                }
            },
            {"note": "foo", "unknown": ["a", "b"]},
            {"form": {"note": ["foo"], "unknown": ["a", "b"]}, "files": {}},
        ),
    ],
    ids=["swagger-form-data", "swagger-body-schema", "swagger-body-without-schema", "openapi3-undeclared-list"],
)
def test_multipart_plain_fields_are_not_sent_as_files(ctx, transport, version, operation, body, expected):
    app = ctx.openapi.make_flask_app({"/upload": {"post": {**operation}}}, version=version)
    prefix = "/api" if version == "2.0" else ""

    @app.route(f"{prefix}/upload", methods=["POST"])
    def upload():
        return jsonify(
            {
                "form": request.form.to_dict(flat=False),
                "files": {name: [part.filename for part in request.files.getlist(name)] for name in request.files},
            }
        )

    schema = _load_schema(ctx, app, transport)
    case = schema["/upload"]["POST"].Case(body=body, media_type="multipart/form-data")
    assert case.call().json() == expected


def test_unknown_multipart_fields_openapi2(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "parameters": [
                ctx.openapi.parameter(
                    "body",
                    "body",
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "data": {"type": "string", "format": "binary"},
                            "note": {"type": "string"},
                        },
                        "required": ["data", "note"],
                    },
                )
            ],
        },
        version="2.0",
    )
    case = operation.Case(
        body={"data": b"\x92\x42", "note": "foo", "unknown": "seen"}, media_type="multipart/form-data"
    )
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert (serialized["files"], serialized["data"]) == (
        [("data", ("data", b"\x92B")), ("unknown", (None, "seen"))],
        {"note": "foo"},
    )


def test_internal_raw_query_marker_does_not_consume_user_query_parameter(ctx):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "parameters": [
                ctx.openapi.parameter("query", RAW_QUERY_STRING_KEY, {"type": "string", "enum": ["visible"]})
            ],
        },
    )
    case = operation.Case(query={RAW_QUERY_STRING_KEY: "visible"})

    serialized_requests = REQUESTS_TRANSPORT.serialize_case(case)
    assert serialized_requests["params"] == {RAW_QUERY_STRING_KEY: "visible"}

    serialized_wsgi = WSGI_TRANSPORT.serialize_case(case)
    assert serialized_wsgi["query_string"] == {RAW_QUERY_STRING_KEY: "visible"}


def test_string_query_reaches_the_server_over_requests_and_wsgi(ctx):
    api = ctx.openapi.apps.success()
    for schema in (
        schemathesis.openapi.from_url(api.schema_url),
        schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app),
    ):
        operation = schema["/api/success"]["GET"]
        operation.Case(query={"a": "1"}).call()
        operation.Case(query="b=2").call()
    assert [request.query for request in api.requests if request.path == "/api/success"] == [
        {"a": "1"},
        {"b": "2"},
        {"a": "1"},
        {"b": "2"},
    ]


def test_empty_object_query_value_sent_as_empty_string_over_requests_and_wsgi(ctx):
    api = ctx.openapi.apps.success()
    for schema in (
        schemathesis.openapi.from_url(api.schema_url),
        schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app),
    ):
        schema["/api/success"]["GET"].Case(query={"q": {}, "x": "1"}).call()
    assert [request.query for request in api.requests if request.path == "/api/success"] == [
        {"q": "", "x": "1"},
        {"q": "", "x": "1"},
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": "x", "b": "y"}, [("q", '{"a": "x", "b": "y"}')]),
        ([{"a": 1}, "z"], [("q", '{"a": 1}'), ("q", "z")]),
        ([[1, 2]], [("q", "[1, 2]")]),
    ],
    ids=["object", "object-item", "array-item"],
)
def test_container_query_value_sent_as_json_text_over_requests_and_wsgi(ctx, value, expected):
    api = ctx.openapi.apps.success()
    for schema in (
        schemathesis.openapi.from_url(api.schema_url),
        schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app),
    ):
        schema["/api/success"]["GET"].Case(query={"q": value}).call()
    assert [parse_qsl(request.raw_query) for request in api.requests if request.path == "/api/success"] == [
        expected,
        expected,
    ]


@pytest.mark.filterwarnings("error")
def test_multipart_examples_serialization(ctx, cli, app_runner, snapshot_cli):
    paths = {
        "/test": {
            "post": {
                "requestBody": {
                    "content": {
                        "multipart/form-data": {
                            "example": {"key": {}},
                            "schema": {"title": "Test"},
                        }
                    }
                }
            }
        }
    }
    schema = ctx.openapi.build_schema(paths)
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths)
    assert cli.run(str(schema_path), f"--url={base_url}/api", "--checks=response_schema_conformance") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires a more complex test setup")
def test_multipart_with_references(ctx):
    # See GH-2776
    paths = ctx.openapi.write_schema(
        {"Test": {"post": {"requestBody": {"$ref": "#/components/requestBodies/Test"}}}},
        components={
            "requestBodies": {
                "Test": ctx.openapi.request_body({"type": "object"}, media_type="multipart/form-data", required=None),
            },
        },
        filename="paths",
    )

    schema = ctx.openapi.write_schema(
        {
            "/test": {"$ref": f"{paths}#/paths/Test"},
        }
    )
    schema = schemathesis.openapi.from_path(schema)
    operation = schema["/test"]["POST"]
    case = operation.Case(body={}, media_type="multipart/form-data")
    serialized = REQUESTS_TRANSPORT.serialize_case(case)
    assert serialized["files"] is None


TRANSPORT = RequestsTransport()


@TRANSPORT.serializer(
    "application/json",
    "multipart/form-data",
    "application/problem+json",
    "application/octet-stream",
    "application/x-www-form-urlencoded",
    "application/x-yaml",
    "application/yaml",
    "application/xml",
)
def serialize_nothing(ctx, value):
    pass


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        ("application/json", {"application/json"}),
        ("application/problem+json", {"application/problem+json"}),
        ("application/x-json", {"application/x-json"}),
        ("text/json", {"text/json"}),
        (
            "application/*",
            {
                "application/json",
                "application/octet-stream",
                "application/problem+json",
                "application/x-www-form-urlencoded",
                "application/x-yaml",
                "application/yaml",
                "application/xml",
            },
        ),
        ("application/*+json", {"application/json", "application/problem+json"}),
        ("application/*+xml", {"application/xml"}),
        ("*/form-data", {"multipart/form-data"}),
        ("*/*", set(TRANSPORT._serializers)),
    ],
)
def test_get_matching_serializers(media_type, expected):
    assert {media_type for media_type, _ in TRANSPORT.get_matching_media_types(media_type)} == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"a": 1, "b": None}, b'{"a": 1, "b": null}'),
        ([1, "x", None], b'[1, "x", null]'),
        ({"outer": {"inner": None}}, b'{"outer": {"inner": null}}'),
        (True, b"true"),
        (None, b"null"),
        ("x", b"x"),
    ],
    ids=["object", "array", "nested-object", "true", "null", "string"],
)
@pytest.mark.parametrize("transport", ["http", "wsgi"])
def test_text_plain_body_written_as_json(ctx, transport, body, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/echo": {
                "post": {
                    "requestBody": ctx.openapi.request_body({}, media_type="text/plain", required=None),
                }
            }
        }
    )

    @app.route("/echo", methods=["POST"])
    def echo():
        return request.get_data()

    if transport == "http":
        schema = ctx.openapi.load_app_schema(app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    case = schema["/echo"]["POST"].Case(body=body, media_type="text/plain")
    assert case.call().content == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"price": Decimal("1.5")}, '{"price": 1.5}'),
        ({"price": Decimal("77.0")}, '{"price": 77}'),
        ({"items": [{"price": Decimal("1.5")}, None]}, '{"items": [{"price": 1.5}, null]}'),
        ({"range": (1, Decimal("1.5"))}, '{"range": [1, 1.5]}'),
        ([Decimal("1.5"), "x"], '[1.5, "x"]'),
        (Decimal("1.5"), "1.5"),
    ],
    ids=["fraction", "whole", "nested", "tuple", "array", "scalar"],
)
@pytest.mark.parametrize("transport", ["http", "wsgi"])
def test_decimals_in_json_body_are_sent_as_numbers(ctx, transport, body, expected):
    app = ctx.openapi.make_flask_app({"/echo": {"post": {"requestBody": ctx.openapi.request_body({})}}})

    @app.route("/echo", methods=["POST"])
    def echo():
        return request.get_data()

    if transport == "http":
        schema = ctx.openapi.load_app_schema(app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    operation = schema["/echo"]["POST"]
    original = repr(body)
    case = operation.Case(body=body)

    response = case.call()

    assert (response.text, response.request.body) == (expected, expected.encode())
    assert f"-d {shlex.quote(expected)} " in case.as_curl_command()
    assert hash(case) == hash(operation.Case(body=json.loads(expected)))
    assert repr(body) == original


def test_serialize_xml_with_boolean_schema(ctx):
    # Open API 3.1 lets a body be written as `true`, which has no XML metadata.
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body(True, media_type="application/xml"),
        },
        version="3.1.0",
    )

    @run_given(case=operation.as_strategy(), max_examples=3)
    def test(case):
        assert "data" in REQUESTS_TRANSPORT.serialize_case(case)


def test_serialize_xml_for_undeclared_media_type(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
        },
    )
    case = operation.Case(body={"a": 1}, media_type="application/xml")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["data"] == b"<data><a>1</a></data>"


@pytest.fixture
def openapi_3_schema_with_xml(ctx):
    id_schema = {"type": "integer", "enum": [42]}

    def operation(schema: dict):
        return {
            "post": {
                "requestBody": ctx.openapi.request_body(schema, media_type="application/xml"),
                "responses": {"200": {"description": "OK"}},
            }
        }

    def make_object(id_extra=None, **kwargs):
        return {
            "type": "object",
            "properties": {"id": {**id_schema, **(id_extra or {})}},
            "required": ["id"],
            "additionalProperties": False,
            **kwargs,
        }

    def make_array(items, **kwargs):
        return {"type": "array", "items": items, "minItems": 2, "maxItems": 2, **kwargs}

    no_xml_object = make_object()
    renamed_property_xml_object = make_object(id_extra={"xml": {"name": "renamed-id"}})
    property_as_attribute = make_object(id_extra={"xml": {"attribute": True}})

    simple_array = make_array(items=id_schema)
    wrapped_array = make_array(items=id_schema, xml={"wrapped": True})
    array_with_renaming = make_array(
        items={**id_schema, "xml": {"name": "item"}}, xml={"wrapped": True, "name": "items-array"}
    )
    object_in_array = make_array(
        items=make_object(id_extra={"xml": {"name": "item-id"}}, xml={"name": "item"}),
        xml={"wrapped": True, "name": "items"},
    )
    array_in_object = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {**id_schema, "xml": {"name": "id"}},
                "minItems": 2,
                "maxItems": 2,
                "xml": {"wrapped": True, "name": "items-array"},
            },
        },
        "required": ["items"],
        "additionalProperties": False,
        "xml": {"name": "items-object"},
    }

    prefixed_object = make_object(xml={"prefix": "smp"})
    prefixed_array = make_array(items=id_schema, xml={"prefix": "smp", "namespace": "http://example.com/schema"})
    prefixed_attribute = make_object(
        id_extra={"xml": {"attribute": True, "prefix": "smp", "namespace": "http://example.com/schema"}}
    )
    namespaced_object = make_object(xml={"namespace": "http://example.com/schema"})
    namespaced_array = make_array(items=id_schema, xml={"namespace": "http://example.com/schema"})
    namespaced_wrapped_array = make_array(
        items=id_schema, xml={"namespace": "http://example.com/schema", "wrapped": True}
    )
    namespaced_prefixed_object = make_object(xml={"namespace": "http://example.com/schema", "prefix": "smp"})
    namespaced_prefixed_array = make_array(
        items=id_schema, xml={"namespace": "http://example.com/schema", "prefix": "smp"}
    )
    namespaced_prefixed_wrapped_array = make_array(
        items=id_schema, xml={"namespace": "http://example.com/schema", "prefix": "smp", "wrapped": True}
    )

    return ctx.openapi.load_schema(
        {
            "/root-name": operation(make_object()),
            "/auto-name": operation({"$ref": "#/components/schemas/AutoName"}),
            "/explicit-name": operation({"$ref": "#/components/schemas/ExplicitName"}),
            "/renamed-property": operation({"$ref": "#/components/schemas/RenamedProperty"}),
            "/property-attribute": operation({"$ref": "#/components/schemas/PropertyAsAttribute"}),
            "/simple-array": operation({"$ref": "#/components/schemas/SimpleArray"}),
            "/wrapped-array": operation({"$ref": "#/components/schemas/WrappedArray"}),
            "/array-with-renaming": operation({"$ref": "#/components/schemas/ArrayWithRenaming"}),
            "/object-in-array": operation({"$ref": "#/components/schemas/ObjectInArray"}),
            "/array-in-object": operation({"$ref": "#/components/schemas/ArrayInObject"}),
            "/prefixed-object": operation({"$ref": "#/components/schemas/PrefixedObject"}),
            "/prefixed-array": operation({"$ref": "#/components/schemas/PrefixedArray"}),
            "/prefixed-attribute": operation({"$ref": "#/components/schemas/PrefixedAttribute"}),
            "/namespaced-object": operation({"$ref": "#/components/schemas/NamespacedObject"}),
            "/namespaced-array": operation({"$ref": "#/components/schemas/NamespacedArray"}),
            "/namespaced-wrapped-array": operation({"$ref": "#/components/schemas/NamespacedWrappedArray"}),
            "/namespaced-prefixed-object": operation({"$ref": "#/components/schemas/NamespacedPrefixedObject"}),
            "/namespaced-prefixed-array": operation({"$ref": "#/components/schemas/NamespacedPrefixedArray"}),
            "/namespaced-prefixed-wrapped-array": operation(
                {"$ref": "#/components/schemas/NamespacedPrefixedWrappedArray"}
            ),
        },
        components={
            "schemas": {
                "AutoName": no_xml_object,
                "ExplicitName": {**no_xml_object, "xml": {"name": "CustomName"}},
                "RenamedProperty": renamed_property_xml_object,
                "PropertyAsAttribute": property_as_attribute,
                "SimpleArray": simple_array,
                "WrappedArray": wrapped_array,
                "ArrayWithRenaming": array_with_renaming,
                "ObjectInArray": object_in_array,
                "ArrayInObject": array_in_object,
                "PrefixedObject": prefixed_object,
                "PrefixedArray": prefixed_array,
                "PrefixedAttribute": prefixed_attribute,
                "NamespacedObject": namespaced_object,
                "NamespacedArray": namespaced_array,
                "NamespacedWrappedArray": namespaced_wrapped_array,
                "NamespacedPrefixedObject": namespaced_prefixed_object,
                "NamespacedPrefixedArray": namespaced_prefixed_array,
                "NamespacedPrefixedWrappedArray": namespaced_prefixed_wrapped_array,
            }
        },
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/root-name", b"<data><id>42</id></data>"),
        ("/auto-name", b"<AutoName><id>42</id></AutoName>"),
        ("/explicit-name", b"<CustomName><id>42</id></CustomName>"),
        ("/renamed-property", b"<RenamedProperty><renamed-id>42</renamed-id></RenamedProperty>"),
        ("/property-attribute", b'<PropertyAsAttribute id="42"></PropertyAsAttribute>'),
        ("/simple-array", b"<SimpleArray>42</SimpleArray><SimpleArray>42</SimpleArray>"),
        (
            "/wrapped-array",
            b"<WrappedArray><WrappedArray>42</WrappedArray><WrappedArray>42</WrappedArray></WrappedArray>",
        ),
        (
            "/array-with-renaming",
            b"<items-array><item>42</item><item>42</item></items-array>",
        ),
        (
            "/object-in-array",
            b"<items><item><item-id>42</item-id></item><item><item-id>42</item-id></item></items>",
        ),
        (
            "/array-in-object",
            b"<items-object><items-array><id>42</id><id>42</id></items-array></items-object>",
        ),
        (
            "/prefixed-object",
            b"<smp:PrefixedObject><id>42</id></smp:PrefixedObject>",
        ),
        (
            "/prefixed-array",
            b'<smp:PrefixedArray xmlns:smp="http://example.com/schema">42</smp:PrefixedArray>'
            b'<smp:PrefixedArray xmlns:smp="http://example.com/schema">42</smp:PrefixedArray>',
        ),
        (
            "/prefixed-attribute",
            b'<PrefixedAttribute xmlns:smp="http://example.com/schema" smp:id="42"></PrefixedAttribute>',
        ),
        (
            "/namespaced-object",
            b'<NamespacedObject xmlns="http://example.com/schema"><id>42</id></NamespacedObject>',
        ),
        (
            "/namespaced-array",
            b'<NamespacedArray xmlns="http://example.com/schema">42</NamespacedArray>'
            b'<NamespacedArray xmlns="http://example.com/schema">42</NamespacedArray>',
        ),
        (
            "/namespaced-wrapped-array",
            b'<NamespacedWrappedArray xmlns="http://example.com/schema">'
            b"<NamespacedWrappedArray>42</NamespacedWrappedArray>"
            b"<NamespacedWrappedArray>42</NamespacedWrappedArray>"
            b"</NamespacedWrappedArray>",
        ),
        (
            "/namespaced-prefixed-object",
            b'<smp:NamespacedPrefixedObject xmlns:smp="http://example.com/schema">'
            b"<id>42</id>"
            b"</smp:NamespacedPrefixedObject>",
        ),
        (
            "/namespaced-prefixed-array",
            b'<smp:NamespacedPrefixedArray xmlns:smp="http://example.com/schema">42</smp:NamespacedPrefixedArray>'
            b'<smp:NamespacedPrefixedArray xmlns:smp="http://example.com/schema">42</smp:NamespacedPrefixedArray>',
        ),
        (
            "/namespaced-prefixed-wrapped-array",
            b'<smp:NamespacedPrefixedWrappedArray xmlns:smp="http://example.com/schema">'
            b"<smp:NamespacedPrefixedWrappedArray>42</smp:NamespacedPrefixedWrappedArray>"
            b"<smp:NamespacedPrefixedWrappedArray>42</smp:NamespacedPrefixedWrappedArray>"
            b"</smp:NamespacedPrefixedWrappedArray>",
        ),
    ],
)
def test_serialize_xml(openapi_3_schema_with_xml, path, expected):
    # When the schema contains XML payload
    schema = openapi_3_schema_with_xml

    @given(case=schema[path]["POST"].as_strategy())
    @settings(max_examples=1)
    def test(case):
        # Then it should be correctly serialized
        for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
            data = transport.serialize_case(case)["data"]
            assert data == expected
            # Arrays may be serialized into multiple elements without root, therefore wrapping everything and check if
            # it can be parsed.
            ElementTree.fromstring(f"<root xmlns:smp='http://example.com/schema'>{data.decode('utf8')}</root>")

    original = deepclone(schema[path]["POST"].body[0].definition)

    test()
    # And serialization does not modify the original schema
    assert schema[path]["POST"].body[0].definition == original


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "xml": {"namespace": "http://example.com/ns?a=1&b=2"},
            },
            b'<data xmlns="http://example.com/ns?a=1&amp;b=2"><id>1</id></data>',
        ),
        (
            {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "integer",
                        "xml": {"attribute": True, "prefix": "smp", "namespace": "http://example.com/ns?a=1&b=2"},
                    }
                },
            },
            b'<data xmlns:smp="http://example.com/ns?a=1&amp;b=2" smp:id="1"></data>',
        ),
    ],
    ids=["namespace", "prefixed-attribute"],
)
def test_serialize_xml_escapes_namespace(ctx, schema, expected):
    operation = ctx.openapi.load_operation(
        "POST /data", {"requestBody": ctx.openapi.request_body(schema, media_type="application/xml")}
    )
    case = operation.Case(body={"id": 1}, media_type="application/xml")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["data"] == expected


@pytest.mark.parametrize(
    "schema_object",
    [
        {
            "type": "object",
            "properties": {"id": {"enum": [42], "xml": {"prefix": "smp"}}},
            "additionalProperties": False,
            "required": ["id"],
        },
        {
            "type": "array",
            "items": {"enum": [42], "xml": {"prefix": "smp"}},
            "minItems": 2,
            "maxItems": 2,
            "xml": {"wrapped": True},
        },
        {"type": "integer", "xml": {"prefix": "smp"}},
        {
            "type": "object",
            "properties": {
                "a": {"enum": [1], "xml": {"prefix": "smp", "namespace": "http://example.com/schema"}},
                "b": {"enum": [2], "xml": {"prefix": "smp"}},
            },
            "additionalProperties": False,
            "required": ["a", "b"],
        },
        {
            "type": "object",
            "properties": {
                "a": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "enum": [1],
                            "xml": {"attribute": True, "prefix": "smp", "namespace": "http://example.com/schema"},
                        }
                    },
                    "additionalProperties": False,
                    "required": ["id"],
                },
                "b": {"enum": [2], "xml": {"prefix": "smp"}},
            },
            "additionalProperties": False,
            "required": ["a", "b"],
        },
        {
            "type": "object",
            "properties": {
                "a": {
                    "type": "object",
                    "properties": {
                        "id": {"enum": [1], "xml": {"attribute": True, "prefix": "q", "namespace": "http://q"}}
                    },
                    "additionalProperties": False,
                    "required": ["id"],
                    "xml": {"prefix": "smp", "namespace": "http://example.com/schema"},
                },
                "b": {"enum": [2], "xml": {"prefix": "smp"}},
            },
            "additionalProperties": False,
            "required": ["a", "b"],
        },
    ],
)
def test_serialize_xml_unbound_prefix(ctx, schema_object):
    # When the schema contains an unbound prefix
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {"$ref": "#/components/schemas/Main"}, media_type="application/xml"
            ),
        },
        components={"schemas": {"Main": schema_object}},
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        # Then it should be an error during serialization
        with pytest.raises(SerializationError, match="Unbound prefix: `smp`"):
            case.as_transport_kwargs()


PREFIXED_ROOT_SCHEMA = {
    "type": "object",
    "xml": {"name": "root", "namespace": "http://x", "prefix": "p"},
    "properties": {"a": {"type": "integer"}},
    "required": ["a"],
}
PREFIXED_ITEM_XML = {"name": "item", "namespace": "http://x", "prefix": "p"}
PREFIXED_CHILD_XML = {"prefix": "p", "namespace": "http://p"}
XML_NIL = b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"'


def _with_child(child):
    return {"type": "object", "xml": {"name": "root"}, "properties": {"child": child}}


def _object_with(properties, name=None):
    schema = {"type": "object", "properties": properties}
    return schema if name is None else {**schema, "xml": {"name": name}}


ALTERNATIVES = [
    {
        **_object_with({"kind": {"enum": ["first"]}, "a": {}, "b": {"xml": {"attribute": True}}}, "first"),
        "required": ["kind"],
    },
    {**_object_with({"kind": {"enum": ["second"]}, "a": {"xml": {"attribute": True}}}, "second"), "required": ["kind"]},
]


@pytest.mark.parametrize(
    ("schema", "components", "version", "body", "expected"),
    [
        ({"type": "array", "items": [{}]}, {}, "2.0", [1, "a"], b"<data>1</data><data>a</data>"),
        ({"type": "array", "items": True}, {}, "3.1.0", [1, "a"], b"<data>1</data><data>a</data>"),
        (
            {
                "type": "array",
                "xml": {"nodeType": "element", "name": "OneTwoThree"},
                "prefixItems": [
                    {"type": "string", "xml": {"name": "One"}},
                    {
                        "type": "object",
                        "xml": {"name": "Two"},
                        "properties": {
                            "unit": {"type": "string", "xml": {"nodeType": "attribute"}},
                            "value": {"type": "number", "xml": {"nodeType": "text"}},
                        },
                    },
                    {"type": "boolean", "xml": {"name": "Three"}},
                ],
            },
            {},
            "3.2.0",
            ["Some text", {"unit": "cubits", "value": 42}, True],
            b'<OneTwoThree><One>Some text</One><Two unit="cubits">42</Two><Three>true</Three></OneTwoThree>',
        ),
        (
            {
                "type": "array",
                "xml": {"nodeType": "element", "name": "Report"},
                "prefixItems": [
                    {"type": "string", "xml": {"nodeType": "text"}},
                    {"type": "number", "xml": {"name": "data"}},
                    {"type": "string", "xml": {"nodeType": "cdata"}},
                ],
            },
            {},
            "3.2.0",
            ["Some <preamble> text.", 42, "Some <postamble> text."],
            b"<Report>Some &lt;preamble&gt; text.<data>42</data><![CDATA[Some <postamble> text.]]></Report>",
        ),
        (
            {
                "type": "array",
                "xml": {"wrapped": True, "name": "list"},
                "prefixItems": [{"$ref": "#/components/schemas/First"}, True],
                "items": {"type": "string", "xml": {"name": "rest"}},
            },
            {"First": {"type": "string", "xml": {"name": "first"}}},
            "3.1.0",
            ["a", "b", "c", "d"],
            b"<list><first>a</first><list>b</list><rest>c</rest><rest>d</rest></list>",
        ),
        (
            {
                "type": "array",
                "xml": {"wrapped": True, "name": "list", "prefix": "p", "namespace": "http://p"},
                "prefixItems": [
                    {"type": "string", "xml": {"name": "inherited"}},
                    {"type": "object", "xml": {"name": "own", "prefix": "q", "namespace": "http://q"}},
                    {"type": "string"},
                ],
            },
            {},
            "3.1.0",
            ["a", {}, "c"],
            b'<p:list xmlns:p="http://p"><p:inherited>a</p:inherited><q:own xmlns:q="http://q"></q:own>'
            b"<p:list>c</p:list></p:list>",
        ),
        (
            {"$ref": "#/components/schemas/Item"},
            {
                "Item": {"$ref": "#/components/schemas/Base"},
                "Base": {
                    "type": "object",
                    "xml": {"name": "base-tag"},
                    "properties": {"id": {"type": "integer", "xml": {"attribute": True}}},
                },
            },
            "3.0.2",
            {"id": 1},
            b'<base-tag id="1"></base-tag>',
        ),
        (
            {"type": "object", "xml": {"name": "root"}, "properties": {"id": {"$ref": "#/components/schemas/IdAlias"}}},
            {
                "IdAlias": {"$ref": "#/components/schemas/Id"},
                "Id": {"type": "integer", "xml": {"name": "ident", "attribute": True}},
            },
            "3.0.2",
            {"id": 1},
            b'<root ident="1"></root>',
        ),
        (
            {
                "type": "array",
                "xml": {"name": "items", "wrapped": True},
                "items": {"$ref": "#/components/schemas/Alias"},
            },
            {"Alias": {"$ref": "#/components/schemas/Item"}, "Item": {"type": "string", "xml": {"name": "item"}}},
            "3.0.2",
            ["x"],
            b"<items><item>x</item></items>",
        ),
        (
            {"$ref": "#/components/schemas/Item"},
            {
                "Item": {"$ref": "#/components/schemas/Base", "xml": {"name": "alias"}},
                "Base": {
                    "type": "object",
                    "xml": {"name": "base-tag", "prefix": "p", "namespace": "http://p"},
                    "properties": {"a": {"type": "integer"}},
                },
            },
            "3.1.0",
            {"a": 1},
            b'<p:alias xmlns:p="http://p"><a>1</a></p:alias>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {"id": {"$ref": "#/components/schemas/Id", "xml": {"attribute": True}}},
            },
            {"Id": {"type": "integer"}},
            "3.1.0",
            {"id": 1},
            b'<root id="1"></root>',
        ),
        (
            {
                "$ref": "#/components/schemas/Item",
                "properties": {"id": {"type": "integer", "xml": {"attribute": True}}},
            },
            {"Item": _object_with({"name": {"type": "string", "xml": {"name": "title"}}})},
            "3.1.0",
            {"id": 1, "name": "x"},
            b'<Item id="1"><title>x</title></Item>',
        ),
        (
            {"$ref": "#/components/schemas/Item"},
            {"Item": {"$ref": "#/components/schemas/Other"}, "Other": {"$ref": "#/components/schemas/Item"}},
            "3.0.2",
            1,
            b"<Item>1</Item>",
        ),
        (
            {"allOf": [_object_with({"a": {"type": "integer", "xml": {"attribute": True}}}, name="root")]},
            {},
            "3.0.2",
            {"a": 0},
            b'<root a="0"></root>',
        ),
        (
            {"$ref": "#/components/schemas/Pet"},
            {
                "Pet": {
                    "allOf": [
                        {"$ref": "#/components/schemas/NewPet"},
                        _object_with({"id": {"type": "integer", "xml": {"attribute": True}}}),
                    ]
                },
                "NewPet": {"allOf": [{"$ref": "#/components/schemas/Named"}, {"type": "object"}]},
                "Named": _object_with({"name": {"$ref": "#/components/schemas/Name"}}),
                "Name": {"type": "string", "xml": {"name": "title", "attribute": True}},
            },
            "3.0.2",
            {"id": 1, "name": "x"},
            b'<Pet id="1" title="x"></Pet>',
        ),
        (
            {
                "xml": {"name": "own"},
                "properties": {"a": {"minimum": 0, "xml": {"name": "own-a"}}},
                "allOf": [
                    _object_with(
                        {"a": {"type": "integer", "xml": {"name": "first-a", "attribute": True}}}, name="first"
                    ),
                    _object_with({"a": {"xml": {"attribute": False}}, "b": {"xml": {"name": "second-b"}}}),
                ],
            },
            {},
            "3.0.2",
            {"a": 1, "b": 2},
            b'<own own-a="1"><second-b>2</second-b></own>',
        ),
        (
            {"$ref": "#/components/schemas/Node"},
            {
                "Node": {
                    "allOf": [
                        {"$ref": "#/components/schemas/Node"},
                        _object_with(
                            {
                                "id": {"type": "integer", "xml": {"attribute": True}},
                                "child": {"$ref": "#/components/schemas/Node"},
                            }
                        ),
                    ]
                }
            },
            "3.0.2",
            {"id": 1, "child": {"id": 2}},
            b'<Node id="1"><child id="2"></child></Node>',
        ),
        (
            {
                "allOf": [
                    True,
                    {"$ref": "#/components/schemas/Anything"},
                    {"xml": None},
                    _object_with({"a": True, "b": {"xml": {"attribute": True}}}),
                ]
            },
            {"Anything": True},
            "3.1.0",
            {"a": 1, "b": 2},
            b'<data b="2"><a>1</a></data>',
        ),
        (
            {"oneOf": ALTERNATIVES},
            {},
            "3.0.2",
            {"kind": "second", "a": 1},
            b'<second a="1"><kind>second</kind></second>',
        ),
        (
            {"anyOf": ALTERNATIVES},
            {},
            "3.0.2",
            {"kind": "second", "a": 1},
            b'<second a="1"><kind>second</kind></second>',
        ),
        ({"oneOf": ALTERNATIVES}, {}, "3.0.2", {"b": 1}, b'<first b="1"></first>'),
        (
            {
                "oneOf": [
                    _object_with({"a": {"maximum": 5, "exclusiveMaximum": True, "xml": {"name": "low"}}}),
                    _object_with({"a": {"minimum": 5, "xml": {"name": "high"}}}),
                ]
            },
            {},
            "3.0.2",
            {"a": 9},
            b"<data><high>9</high></data>",
        ),
        (
            _with_child({"type": "integer", "nullable": True, "xml": {"attribute": True}}),
            {},
            "3.0.2",
            {"child": 1},
            b'<root child="1"></root>',
        ),
        (
            _with_child(
                {
                    "nullable": True,
                    "allOf": [
                        {
                            "type": "array",
                            "xml": {"name": "list", "wrapped": True},
                            "items": {"type": "string", "xml": {"name": "item"}},
                        }
                    ],
                }
            ),
            {},
            "3.0.2",
            {"child": ["x"]},
            b"<root><list><item>x</item></list></root>",
        ),
        (
            {
                "type": "array",
                "xml": {"name": "list", "wrapped": True, "prefix": "p", "namespace": "http://p"},
                "items": {
                    "oneOf": [
                        {"type": "integer", "xml": {"name": "number"}},
                        {"type": "string", "xml": {"name": "text", "prefix": "q", "namespace": "http://q"}},
                    ]
                },
            },
            {},
            "3.0.2",
            [1, "a"],
            b'<p:list xmlns:p="http://p"><p:number>1</p:number><q:text xmlns:q="http://q">a</q:text></p:list>',
        ),
        (
            {
                "anyOf": [
                    {
                        "type": "array",
                        "xml": {"name": "list", "nodeType": "element"},
                        "prefixItems": [
                            {"anyOf": [{"type": "string", "xml": {"name": "first"}}, {"type": "null"}]},
                            {"anyOf": [{"type": "string", "xml": {"nodeType": "text"}}, {"type": "null"}]},
                        ],
                    },
                    {"type": "null"},
                ]
            },
            {},
            "3.2.0",
            ["a", "b"],
            b"<list><first>a</first>b</list>",
        ),
        (PREFIXED_ROOT_SCHEMA, {}, "3.0.2", "str", b'<p:root xmlns:p="http://x">str</p:root>'),
        (PREFIXED_ROOT_SCHEMA, {}, "3.0.2", 1, b'<p:root xmlns:p="http://x">1</p:root>'),
        (PREFIXED_ROOT_SCHEMA, {}, "3.0.2", 1.5, b'<p:root xmlns:p="http://x">1.5</p:root>'),
        (PREFIXED_ROOT_SCHEMA, {}, "3.0.2", True, b'<p:root xmlns:p="http://x">true</p:root>'),
        (PREFIXED_ROOT_SCHEMA, {}, "3.0.2", None, b'<p:root xmlns:p="http://x" ' + XML_NIL + b"></p:root>"),
        (
            {"type": "array", "items": {"type": "string", "xml": PREFIXED_ITEM_XML}},
            {},
            "3.0.2",
            ["v"],
            b'<p:item xmlns:p="http://x">v</p:item>',
        ),
        (
            {
                "type": "array",
                "items": {"type": "object", "properties": {"a": {"type": "string"}}, "xml": PREFIXED_ITEM_XML},
            },
            {},
            "3.0.2",
            [{"a": "v"}],
            b'<p:item xmlns:p="http://x"><a>v</a></p:item>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root", "namespace": "http://x", "prefix": "p"},
                "properties": {
                    "a": {"type": "array", "items": {"type": "string", "xml": {"name": "item", "prefix": "p"}}}
                },
            },
            {},
            "3.0.2",
            {"a": ["v"]},
            b'<p:root xmlns:p="http://x"><p:item>v</p:item></p:root>',
        ),
        (
            _with_child({"type": "object", "properties": {"a": {"type": "string"}}, "xml": PREFIXED_CHILD_XML}),
            {},
            "3.0.2",
            {"child": {"a": "x"}},
            b'<root><p:child xmlns:p="http://p"><a>x</a></p:child></root>',
        ),
        (
            _with_child({"type": "array", "items": {"type": "string"}, "xml": PREFIXED_CHILD_XML}),
            {},
            "3.0.2",
            {"child": ["x"]},
            b'<root><p:child xmlns:p="http://p">x</p:child></root>',
        ),
        (
            _with_child({"type": "array", "items": {"type": "string"}, "xml": {**PREFIXED_CHILD_XML, "wrapped": True}}),
            {},
            "3.0.2",
            {"child": ["x"]},
            b'<root><p:child xmlns:p="http://p"><p:child>x</p:child></p:child></root>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "a": {
                        "type": "array",
                        "xml": {"prefix": "p", "namespace": "http://p"},
                        "items": {"$ref": "#/components/schemas/Item"},
                    },
                    "b": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
                },
            },
            {"Item": {"type": "string", "xml": {"name": "item"}}},
            "3.0.2",
            {"a": ["x"], "b": ["y"]},
            b'<root><p:item xmlns:p="http://p">x</p:item><item>y</item></root>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "id": {"type": "string", "xml": {**PREFIXED_CHILD_XML, "attribute": True}},
                    "child": {"type": "string", "xml": {"prefix": "p"}},
                },
            },
            {},
            "3.0.2",
            {"id": "x", "child": "y"},
            b'<root xmlns:p="http://p" p:id="x"><p:child>y</p:child></root>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "child": {"type": "string", "xml": {"prefix": "p"}},
                    "id": {"type": "string", "xml": {**PREFIXED_CHILD_XML, "attribute": True}},
                },
            },
            {},
            "3.0.2",
            {"child": "y", "id": "x"},
            b'<root xmlns:p="http://p" p:id="x"><p:child>y</p:child></root>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {"id": {"type": "integer", "xml": {"nodeType": "attribute"}}},
            },
            {},
            "3.2.0",
            {"id": 1},
            b'<item id="1"></item>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {
                    "tags": {
                        "type": "array",
                        "xml": {"nodeType": "element"},
                        "items": {"type": "string", "xml": {"name": "tag"}},
                    }
                },
            },
            {},
            "3.2.0",
            {"tags": ["a", "b"]},
            b"<item><tags><tag>a</tag><tag>b</tag></tags></item>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {
                    "id": {"type": "integer", "xml": {"nodeType": "attribute"}},
                    "note": {"type": "string", "xml": {"nodeType": "text"}},
                },
            },
            {},
            "3.2.0",
            {"id": 1, "note": "a<b"},
            b'<item id="1">a&lt;b</item>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {"note": {"type": "string", "xml": {"nodeType": "cdata"}}},
            },
            {},
            "3.2.0",
            {"note": "a<b]]>c\x01"},
            b"<item><![CDATA[a<b]]]]><![CDATA[>c]]></item>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {"note": {"type": "string", "xml": {"nodeType": "text"}}},
            },
            {},
            "3.2.0",
            {"note": {"a": "x"}},
            b"<item><note><a>x</a></note></item>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {
                    "meta": {"type": "object", "xml": {"nodeType": "none"}, "properties": {"a": {"type": "integer"}}}
                },
            },
            {},
            "3.2.0",
            {"meta": {"a": 1}},
            b"<item><a>1</a></item>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {
                    "meta": {
                        "type": "object",
                        "xml": {"nodeType": "none"},
                        "properties": {
                            "id": {"type": "integer", "xml": {"nodeType": "attribute"}},
                            "note": {"type": "string", "xml": {"nodeType": "text"}},
                        },
                    }
                },
            },
            {},
            "3.2.0",
            {"meta": {"id": 1, "note": "x"}},
            b'<item id="1">x</item>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {
                    "meta": {
                        "type": "object",
                        "xml": {"nodeType": "none", "namespace": "http://x", "prefix": "x"},
                        "properties": {"a": {"type": "integer", "xml": {"prefix": "x"}}},
                    }
                },
            },
            {},
            "3.2.0",
            {"meta": {"a": 1}},
            b'<item xmlns:x="http://x"><x:a>1</x:a></item>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item", "namespace": "http://x", "prefix": "x"},
                "properties": {
                    "meta": {
                        "type": "object",
                        "xml": {"nodeType": "none", "namespace": "http://x", "prefix": "x"},
                        "properties": {"a": {"type": "integer", "xml": {"prefix": "x"}}},
                    }
                },
            },
            {},
            "3.2.0",
            {"meta": {"a": 1}},
            b'<x:item xmlns:x="http://x"><x:a>1</x:a></x:item>',
        ),
        (
            {"type": "object", "xml": {"name": "docs"}, "properties": {"doc": {"$ref": "#/components/schemas/Doc"}}},
            {
                "Doc": {
                    "type": "object",
                    "xml": {"nodeType": "none"},
                    "properties": {"content": {"type": "string", "xml": {"nodeType": "cdata"}}},
                }
            },
            "3.2.0",
            {"doc": {"content": "<b>x</b>"}},
            b"<docs><![CDATA[<b>x</b>]]></docs>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {"pet": {"$ref": "#/components/schemas/Pet", "xml": {"nodeType": "none"}}},
            },
            {"Pet": {"type": "object", "properties": {"a": {"type": "integer"}}}},
            "3.2.0",
            {"pet": {"a": 1}},
            b"<root><pet><a>1</a></pet></root>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "item"},
                "properties": {"s": {"type": "string", "xml": {"nodeType": "none"}}},
            },
            {},
            "3.2.0",
            {"s": "v"},
            b"<item><s>v</s></item>",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "flag": {"type": "boolean"},
                    "note": {"type": "null"},
                    "mark": {"type": "boolean", "xml": {"attribute": True}},
                },
                "xml": {"name": "Root"},
            },
            {},
            "3.1.0",
            {"flag": True, "note": None, "mark": False},
            b'<Root mark="false"><flag>true</flag><note ' + XML_NIL + b"></note></Root>",
        ),
        (
            {"type": "array", "xml": {"name": "items", "wrapped": True}, "items": {"type": "integer"}},
            {},
            "2.0",
            [1, None],
            b"<items><items>1</items><items " + XML_NIL + b"></items></items>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "a": {"type": ["integer", "null"], "xml": {"attribute": True, **PREFIXED_CHILD_XML}},
                    "b": {"type": "integer", "xml": {"prefix": "p"}},
                },
            },
            {},
            "3.1.0",
            {"a": None, "b": 1},
            b'<root xmlns:p="http://p"><p:b>1</p:b></root>',
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "text": {"type": ["string", "null"], "xml": {"nodeType": "text"}},
                    "cdata": {"type": ["string", "null"], "xml": {"nodeType": "cdata"}},
                },
            },
            {},
            "3.2.0",
            {"text": None, "cdata": None},
            b"<root></root>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "bare": {"type": ["array", "null"], "items": {"type": "string"}},
                    "wrapped": {"type": ["array", "null"], "items": {"type": "string"}, "xml": {"wrapped": True}},
                    "choice": {"anyOf": [{"type": "array"}, {"type": "null"}], "xml": {"wrapped": True}},
                },
            },
            {},
            "3.1.0",
            {"bare": None, "wrapped": None, "choice": None},
            b"<root><wrapped " + XML_NIL + b"></wrapped><choice " + XML_NIL + b"></choice></root>",
        ),
        (
            _with_child({"type": "array", "items": {"type": "string"}, "nullable": True}),
            {},
            "3.0.2",
            {"child": None},
            b"<root></root>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root"},
                "properties": {
                    "choice": {"oneOf": [{"type": "array"}, {"type": "null"}]},
                    "all": {"allOf": [{"type": ["array", "null"]}]},
                    "reference": {"anyOf": [{"$ref": "#/components/schemas/List"}, {"type": "null"}]},
                    "mixed": {"anyOf": [{"type": "array"}, {"type": "integer"}, {"type": "null"}]},
                },
            },
            {"List": {"type": "array", "items": {"type": "string"}}},
            "3.1.0",
            {"choice": None, "all": None, "reference": None, "mixed": None},
            b"<root><mixed " + XML_NIL + b"></mixed></root>",
        ),
        (
            _with_child({"anyOf": [{"type": "integer", "xml": None}, {"type": "null"}]}),
            {},
            "3.1.0",
            {"child": None},
            b"<root><child " + XML_NIL + b"></child></root>",
        ),
        (
            {
                "type": "array",
                "xml": {"name": "list", "nodeType": "element"},
                "prefixItems": [{"type": ["string", "null"], "xml": {"nodeType": "text"}}],
            },
            {},
            "3.2.0",
            [None],
            b"<list></list>",
        ),
        (
            {"type": ["integer", "null"], "xml": {"name": "root", "prefix": "xsi", "namespace": "http://x"}},
            {},
            "3.1.0",
            None,
            b'<xsi:root xmlns:xsi="http://x" xmlns:nil="http://www.w3.org/2001/XMLSchema-instance" nil:nil="true">'
            b"</xsi:root>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "root", "prefix": "xsi", "namespace": "http://x"},
                "properties": {"a": {"type": ["integer", "null"], "xml": {"prefix": "xsi"}}},
            },
            {},
            "3.1.0",
            {"a": None},
            b'<xsi:root xmlns:xsi="http://x">'
            b'<xsi:a xmlns:nil="http://www.w3.org/2001/XMLSchema-instance" nil:nil="true"></xsi:a></xsi:root>',
        ),
        (
            {"$ref": "#/components/schemas/Main"},
            {
                "Main": {
                    "type": "object",
                    "properties": {"id": {"$ref": "#/components/schemas/IdField"}},
                    "xml": {"name": "Root"},
                },
                "IdField": {"type": "integer", "xml": {"name": "custom-id", "attribute": True}},
            },
            "3.0.2",
            {"id": 42},
            b'<Root custom-id="42"></Root>',
        ),
        (
            {"$ref": "#/components/schemas/ItemList"},
            {
                "ItemList": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/Item"},
                    "xml": {"name": "items", "wrapped": True},
                },
                "Item": {"type": "integer", "xml": {"name": "item"}},
            },
            "3.0.2",
            [42, 43],
            b"<items><item>42</item><item>43</item></items>",
        ),
        (
            {"$ref": "#/components/schemas/Container"},
            {
                "Container": {
                    "type": "object",
                    "properties": {"user": {"$ref": "#/components/schemas/User"}},
                    "xml": {"name": "container"},
                },
                "User": {
                    "type": "object",
                    "properties": {"profile": {"$ref": "#/components/schemas/Profile"}},
                    "xml": {"name": "user-data"},
                },
                "Profile": {"type": "string", "xml": {"name": "user-profile", "attribute": True}},
            },
            "3.0.2",
            {"user": {"profile": "admin"}},
            b'<container><user-data user-profile="admin"></user-data></container>',
        ),
        (
            {"$ref": "#/definitions/UserProfile"},
            {"UserProfile": {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}}},
            "2.0",
            {"name": "John", "age": 30},
            b"<UserProfile><name>John</name><age>30</age></UserProfile>",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "a": {"xml": {"attribute": True}},
                    "b": {"xml": {"attribute": True}},
                    "c": {"type": "integer"},
                },
                "xml": {"name": "Root"},
            },
            {},
            "3.0.2",
            {"a": 1, "b": 2, "c": 3},
            b'<Root a="1" b="2"><c>3</c></Root>',
        ),
        (
            {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"$ref": "#/components/schemas/Id"}}},
                "xml": {"name": "items", "wrapped": True},
            },
            {"Id": {"type": "integer", "xml": {"name": "ident", "attribute": True}}},
            "3.0.2",
            [{"id": 1}],
            b'<items><items ident="1"></items></items>',
        ),
        (
            {
                "type": "object",
                "properties": {"text": {"type": "string"}, "q": {"type": "string", "xml": {"attribute": True}}},
                "xml": {"name": "Root"},
            },
            {},
            "3.0.2",
            {"text": "a&b<c>\"d'e", "q": "x&\"<'>"},
            b'<Root q="x&amp;&quot;&lt;&apos;&gt;"><text>a&amp;b&lt;c&gt;&quot;d&apos;e</text></Root>',
        ),
        (
            {"type": "object", "xml": {"name": "Root"}},
            {},
            "3.0.2",
            {"text": "\x00 \t\n\r\x1f\ud7ff\ud800\ue000\ufffd\ufffe\U00010000\U0010ffff"},
            "<Root><text> \t\n&#13;\ud7ff\ue000\ufffd\U00010000\U0010ffff</text></Root>".encode(),
        ),
        (
            {"type": "object", "properties": {"a": {"type": "string", "xml": {"attribute": True}}}},
            {},
            "3.0.2",
            {"a": "\t\n\r", "b": "\t\r\n"},
            b'<data a="&#9;&#10;&#13;"><b>\t&#13;\n</b></data>',
        ),
        (
            {"type": "object", "xml": {"name": "Root"}},
            {},
            "3.0.2",
            {"a:b": 1, "_id": 2, "1st": 3, "": 4, "a b": 5, "\ufb01": 6},
            b"<Root><a_b>1</a_b><_id>2</_id><x_1st>3</x_1st><element>4</element><a_b>5</a_b><_>6</_></Root>",
        ),
        (
            {
                "type": "object",
                "xml": {"name": "\u540d\u524d"},
                "properties": {"id": {"type": "integer", "xml": {"name": "\u00fc", "attribute": True}}},
            },
            {},
            "3.0.2",
            {"id": 1, "\u00e9": 2, "\u00e8": 3, "e\u0301": 4, "\u0661": 5},
            (
                '<\u540d\u524d \u00fc="1"><\u00e9>2</\u00e9><\u00e8>3</\u00e8><e\u0301>4</e\u0301>'
                "<x_\u0661>5</x_\u0661></\u540d\u524d>"
            ).encode(),
        ),
        (
            _with_child({"type": "array", "items": {"type": "string", "xml": {"name": "1 tag"}}}),
            {},
            "3.0.2",
            {"child": ["a"]},
            b"<root><x_1_tag>a</x_1_tag></root>",
        ),
        ({"type": "string", "xml": {"name": "1 tag"}}, {}, "3.0.2", "a", b"<x_1_tag>a</x_1_tag>"),
        (
            {"type": "array", "xml": {"name": "1 tag", "wrapped": True}, "items": {"type": "string"}},
            {},
            "3.0.2",
            ["a"],
            b"<x_1_tag><x_1_tag>a</x_1_tag></x_1_tag>",
        ),
        (
            _with_child({"type": "array", "items": {"type": "string"}, "xml": {"name": "aliens"}}),
            {},
            "3.0.3",
            {"child": ["a", "b"]},
            b"<root><child>a</child><child>b</child></root>",
        ),
        (
            _with_child(
                {"type": "array", "items": {"type": "string", "xml": {"name": "animal"}}, "xml": {"name": "aliens"}}
            ),
            {},
            "3.0.3",
            {"child": ["a", "b"]},
            b"<root><animal>a</animal><animal>b</animal></root>",
        ),
        (
            _with_child({"type": "array", "items": {"type": "string"}, "xml": {"name": "aliens", "wrapped": True}}),
            {},
            "3.0.3",
            {"child": ["a", "b"]},
            b"<root><aliens><aliens>a</aliens><aliens>b</aliens></aliens></root>",
        ),
        (
            _with_child(
                {
                    "type": "array",
                    "xml": {"wrapped": True},
                    "items": {"type": "array", "items": {"type": "string"}, "xml": {"name": "aliens"}},
                }
            ),
            {},
            "3.0.3",
            {"child": [["a", "b"]]},
            b"<root><child><child>a</child><child>b</child></child></root>",
        ),
        (
            {"$ref": "#/components/schemas/Animals"},
            {"Animals": {"type": "array", "items": {"type": "string"}, "xml": {"name": "aliens"}}},
            "3.0.3",
            ["a", "b"],
            b"<Animals>a</Animals><Animals>b</Animals>",
        ),
        (
            {"type": "object", "xml": {"name": "root", "prefix": ""}, "properties": {"a": {"type": "integer"}}},
            {},
            "3.0.3",
            {"a": 1},
            b"<root><a>1</a></root>",
        ),
        (
            {"type": "object", "xml": {"name": "root", "prefix": "", "namespace": "http://x"}},
            {},
            "3.0.3",
            {},
            b'<root xmlns="http://x"></root>',
        ),
        (
            _with_child({"type": "integer", "xml": {"prefix": ""}}),
            {},
            "3.0.3",
            {"child": 1},
            b"<root><child>1</child></root>",
        ),
        (
            {"type": "array", "xml": {"name": "items", "prefix": "", "wrapped": True}, "items": {"type": "string"}},
            {},
            "2.0",
            ["a"],
            b"<items><items>a</items></items>",
        ),
        (
            _with_child({"type": "object", "xml": {"nodeType": "none", "prefix": "", "namespace": "http://x"}}),
            {},
            "3.2.0",
            {"child": {}},
            b"<root></root>",
        ),
    ],
    ids=[
        "positional-array-items",
        "boolean-array-items",
        "prefix-items-element-names",
        "prefix-items-text-and-cdata-nodes",
        "prefix-items-reference-boolean-and-rest",
        "prefix-items-namespaces",
        "reference-alias-chain-root",
        "reference-alias-chain-property",
        "reference-alias-chain-array-items",
        "reference-alias-xml-overrides-target",
        "reference-sibling-xml-attribute",
        "attribute-next-to-reference",
        "reference-cycle",
        "all-of-attribute",
        "all-of-nested-references",
        "all-of-own-settings-win",
        "all-of-cycle",
        "all-of-boolean-schemas",
        "one-of-matching-branch",
        "any-of-matching-branch",
        "one-of-no-matching-branch",
        "one-of-boolean-exclusive-bounds",
        "nullable-attribute",
        "nullable-all-of-wrapped-array",
        "one-of-array-items",
        "nullable-prefix-items",
        "scalar-under-prefixed-root-string",
        "scalar-under-prefixed-root-integer",
        "scalar-under-prefixed-root-float",
        "scalar-under-prefixed-root-boolean",
        "scalar-under-prefixed-root-null",
        "prefixed-array-items-primitive",
        "prefixed-array-items-object",
        "prefixed-array-items-primitive-bound-by-ancestor",
        "prefixed-nested-property-object",
        "prefixed-nested-property-array",
        "prefixed-nested-property-wrapped-array",
        "shared-array-items-keep-own-prefix",
        "attribute-namespace-binds-prefix-inside-element",
        "attribute-namespace-binds-prefix-for-earlier-element",
        "node-type-attribute",
        "node-type-element-array",
        "node-type-text",
        "node-type-cdata",
        "node-type-text-container-written-as-element",
        "node-type-none-object",
        "node-type-none-object-attribute-and-text",
        "node-type-none-object-namespace-declared-on-parent",
        "node-type-none-object-namespace-already-bound-by-parent",
        "node-type-none-referenced-object",
        "node-type-none-next-to-reference-is-default",
        "node-type-none-scalar-written-as-element",
        "boolean-as-json-text-and-null-as-nil-element",
        "null-array-item",
        "null-attribute-omitted-with-namespace-kept",
        "null-text-and-cdata-omitted",
        "null-unwrapped-array-omitted",
        "null-unwrapped-array-omitted-openapi-3.0",
        "null-composed-unwrapped-array-omitted",
        "null-with-empty-xml-in-branch",
        "null-text-item-omitted",
        "null-with-own-xsi-prefix",
        "null-with-xsi-prefix-bound-by-ancestor",
        "referenced-property-schema",
        "referenced-array-items",
        "nested-schema-references",
        "root-tag-from-reference-openapi2",
        "attributes-before-elements",
        "array-items-with-referenced-property",
        "special-characters-escaped",
        "invalid-characters-dropped",
        "whitespace-characters-kept",
        "invalid-names-sanitized",
        "non-ascii-names-kept",
        "invalid-primitive-item-names-sanitized",
        "invalid-root-primitive-name-sanitized",
        "invalid-wrapped-root-array-name-sanitized",
        "unwrapped-array-name-ignored",
        "unwrapped-array-name-ignored-items-name-kept",
        "wrapped-array-name-names-wrapper-and-items",
        "nested-unwrapped-array-name-ignored",
        "root-unwrapped-array-name-ignored",
        "empty-prefix-object",
        "empty-prefix-namespace-is-default",
        "empty-prefix-property",
        "empty-prefix-wrapped-array",
        "empty-prefix-node-type-none",
    ],
)
def test_serialize_xml_body(ctx, schema, components, version, body, expected):
    if version == "2.0":
        operation = ctx.openapi.load_operation(
            "POST /test",
            {
                "consumes": ["application/xml"],
                "parameters": [ctx.openapi.parameter("body", "body", schema)],
            },
            definitions=components,
            version=version,
        )
    else:
        operation = ctx.openapi.load_operation(
            "POST /test",
            {
                "requestBody": ctx.openapi.request_body(schema, media_type="application/xml"),
            },
            components={"schemas": components},
            version=version,
        )
    case = operation.Case(body=body, media_type="application/xml")
    assert REQUESTS_TRANSPORT.serialize_case(case)["data"] == expected


SIMPLE_TEXT_STRATEGY = st.text(min_size=1, alphabet=st.sampled_from(string.ascii_letters))
XML_NAME_STRATEGY = st.text(min_size=1)
XML_OBJECT_STRATEGY = st.fixed_dictionaries(
    {},
    optional={
        "name": XML_NAME_STRATEGY,
        "namespace": SIMPLE_TEXT_STRATEGY,
        "prefix": SIMPLE_TEXT_STRATEGY,
        "attribute": st.booleans(),
        "wrapped": st.booleans(),
    },
)
PRIMITIVE_SCHEMA_STRATEGY = (
    st.fixed_dictionaries({"type": st.just("integer")}, optional={"xml": XML_OBJECT_STRATEGY})
    | st.fixed_dictionaries({"type": st.just("string")}, optional={"xml": XML_OBJECT_STRATEGY})
    | st.fixed_dictionaries({"type": st.just("boolean")}, optional={"xml": XML_OBJECT_STRATEGY})
)
SCHEMA_OBJECT_STRATEGY = st.deferred(
    lambda: (
        st.fixed_dictionaries(
            {"type": st.just("object")},
            optional={
                "properties": st.dictionaries(XML_NAME_STRATEGY, SCHEMA_OBJECT_STRATEGY | PRIMITIVE_SCHEMA_STRATEGY)
            },
        )
        | st.fixed_dictionaries({"type": st.just("array"), "items": SCHEMA_OBJECT_STRATEGY})
    )
)


@pytest.mark.parametrize("media_type", ["application/xml", "application/xml; charset=utf-8"])
@given(data=st.data(), schema_object=SCHEMA_OBJECT_STRATEGY)
@settings(suppress_health_check=list(HealthCheck), deadline=None, max_examples=25, phases=[Phase.generate])
def test_serialize_xml_hypothesis(ctx, data, schema_object, media_type):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Main"}, media_type=media_type),
        },
        components={"schemas": {"Main": schema_object}},
    )

    case = data.draw(operation.as_strategy())

    # Arrays may be serialized into multiple elements without root, therefore wrapping everything and check if
    # it can be parsed.
    try:
        for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
            serialized_data = transport.serialize_case(case)["data"].decode("utf8")
            ElementTree.fromstring(f"<root xmlns:smp='http://example.com/schema'>{serialized_data}</root>")
    except SerializationError:
        pass


def test_serialize_xml_top_level_string(ctx):
    # A bare string on the wire is not a well-formed XML document, so it cannot be mapped back to the schema.
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "string", "enum": ["hello"]}, media_type="application/xml"
            ),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
            assert transport.serialize_case(case)["data"] == b"<data>hello</data>"


def test_xml_with_binary(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"type": "string", "format": "file"}, media_type="application/xml"),
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        assert isinstance(case.as_transport_kwargs()["data"], str)


def test_duplicate_xml_attributes(ctx):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {
                        "prop1": {
                            "type": "integer",
                            "xml": {"namespace": "foo", "name": "attr", "attribute": True},
                        },
                        "prop2": {
                            "type": "integer",
                            "xml": {"namespace": "foo", "name": "attr", "attribute": True},
                        },
                    },
                },
                media_type="application/xml",
            ),
        },
    )

    case = operation.Case(body={"prop1": 1, "prop2": 2})

    serialized_data = case.as_transport_kwargs()["data"].decode("utf8")
    ElementTree.fromstring(serialized_data)


@pytest.mark.parametrize(
    "target,source,body,expected_content",
    [
        ("application/custom+yaml", "application/yaml", {"key": "value"}, "key: value"),
        ("application/x-yaml-custom", "text/yaml", {"foo": "bar"}, "foo: bar"),
        ("text/vnd.custom.yaml", "application/yaml", {"name": "test"}, "name: test"),
    ],
)
def test_serializer_alias_single(ctx, target, source, body, expected_content):
    schemathesis.serializer.alias(target, source)

    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}, media_type=target, required=None),
        },
    )
    case = operation.Case(body=body, media_type=target)

    for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT, ASGI_TRANSPORT):
        data = transport.serialize_case(case)["data"]
        data_str = data.decode() if isinstance(data, bytes) else data
        assert expected_content in data_str


def test_serializer_alias_multiple_targets(ctx):
    schemathesis.serializer.alias(["application/x-custom-yaml", "text/vnd.yaml.custom"], "application/yaml")

    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object"}, media_type="application/x-custom-yaml", required=None
            ),
        },
    )

    for media_type in ["application/x-custom-yaml", "text/vnd.yaml.custom"]:
        case = operation.Case(body={"id": 42}, media_type=media_type)
        for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT, ASGI_TRANSPORT):
            data = transport.serialize_case(case)["data"]
            data_str = data.decode() if isinstance(data, bytes) else data
            assert "id" in data_str and "42" in data_str


@pytest.mark.parametrize(
    "target,source,expected_error",
    [
        (
            "application/custom",
            "application/nonexistent",
            "No serializer found for media type: application/nonexistent",
        ),
        ("application/custom", "", "Source media type cannot be empty"),
        ("", "application/json", "Target media type cannot be empty"),
    ],
)
def test_serializer_alias_validation(target, source, expected_error):
    with pytest.raises(ValueError, match=f"^{re.escape(expected_error)}$"):
        schemathesis.serializer.alias(target, source)


def test_serializer_alias_empty_target_in_list():
    with pytest.raises(ValueError, match="Target media type cannot be empty"):
        schemathesis.serializer.alias(["application/custom", ""], "application/json")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": 1, "b": Binary(b"x")}, True),
        ([1, [b"x"]], True),
        ({"a": [1, {"b": None}]}, False),
        (b"x", True),
        (date(2024, 1, 1), False),
    ],
    ids=["binary-after-scalar", "nested-bytes", "no-binary", "top-level-bytes", "top-level-date"],
)
def test_contains_binary(value, expected):
    assert contains_binary(value) is expected


def test_binary_not_a_dataclass():
    # Binary should not be a dataclass to prevent `dataclasses.asdict()` from
    # expanding it and exposing raw bytes that break JSON serialization.
    # This is important for compatibility with tools like Hypofuzz.
    assert not dataclasses.is_dataclass(Binary(b"test"))

    # Should be JSON serializable when used with dataclasses.asdict on a container
    @dataclasses.dataclass
    class Container:
        value: Binary

    container = Container(value=Binary(b"test data"))
    # asdict should not expose raw bytes
    as_dict = dataclasses.asdict(container)
    json.dumps(as_dict)


@pytest.mark.parametrize("transport", [REQUESTS_TRANSPORT, WSGI_TRANSPORT], ids=["requests", "wsgi"])
def test_multipart_serialization_keeps_case_body(ctx, transport):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {"type": "object"},
                        "encoding": {"meta": {"contentType": "application/json"}},
                    }
                },
            },
        },
    )
    data = Binary(b"\x92\x42")
    case = operation.Case(
        body={"data": data, "price": 0.5, "empty": None, "meta": {"a": 1}, "items": [1.5, "x"]},
        media_type="multipart/form-data",
    )
    transport.serialize_case(case)
    assert case.body == {"data": data, "price": 0.5, "empty": None, "meta": {"a": 1}, "items": [1.5, "x"]}
    assert case.body["data"] is data


def query_echo_operation(ctx, transport, parameters, version="3.0.2"):
    app = ctx.openapi.make_flask_app({"/q": {"get": {"parameters": parameters}}}, version=version)

    @app.route("/q")
    def echo_query():
        return jsonify(unquote(request.query_string.decode()))

    if transport == "wsgi":
        return schemathesis.openapi.from_wsgi("/openapi.json", app)["/q"]["GET"]
    return ctx.openapi.load_app_schema(app)["/q"]["GET"]


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
@pytest.mark.parametrize(
    ("query", "params", "expected"),
    [
        ({"a": "1"}, "b=2", "a=1&b=2"),
        ({"a": "1"}, "", "a=1"),
        ({}, "?b=2", "b=2"),
        (None, "b=2", "b=2"),
        # The leading "X" checks that only the "?" prefix is stripped.
        ({"a": ["1", "2"]}, "?Xb=2", "a=1&a=2&Xb=2"),
        ({"a": "1"}, b"b=2", "a=1&b=2"),
        ({"a": "1"}, [("b", "2"), ("b", "3")], "a=1&b=2&b=3"),
        ({"a": "1", "b": "0"}, (("b", "2"),), "a=1&b=2"),
        (None, [("b", "2")], "b=2"),
    ],
    ids=[
        "both",
        "empty-params",
        "empty-query",
        "removed-query",
        "array-query",
        "bytes",
        "pairs",
        "pair-replacing-query",
        "pairs-removed-query",
    ],
)
def test_params_merge_into_case_query(ctx, transport, query, params, expected):
    case = query_echo_operation(ctx, transport, []).Case()
    case.query = query
    assert case.call(params=params).json() == expected


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
@pytest.mark.parametrize(
    "params",
    ["x=1&x=2", b"x=1&x=2", {"x": ["1", "2"]}, [("x", ["1", "2"])]],
    ids=["string", "bytes", "dict", "pairs"],
)
@pytest.mark.parametrize(
    ("parameter", "version", "encoded"),
    [
        (
            {
                "name": "ids",
                "in": "query",
                "required": True,
                "style": "pipeDelimited",
                "explode": False,
                "schema": {"type": "array", "items": {"enum": [1]}, "minItems": 2, "maxItems": 2},
            },
            "3.0.2",
            "ids=1|1",
        ),
        (
            {
                "name": "filter",
                "in": "querystring",
                "required": True,
                "content": {"application/json": {"schema": {"enum": [{"k": "v"}]}}},
            },
            "3.2.0",
            '{"k":"v"}',
        ),
    ],
    ids=["pipe-delimited", "querystring"],
)
def test_extra_params_appended_to_pre_encoded_query(ctx, transport, params, parameter, version, encoded):
    operation = query_echo_operation(ctx, transport, [parameter], version=version)

    @run_given(operation.as_strategy(), max_examples=1, phases=[Phase.generate])
    def test(case):
        assert case.call(params=params).json() == f"{encoded}&x=1&x=2"


def test_multipart_encoded_field_absent_from_body(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}, "meta": {"type": "object"}},
                                },
                                "encoding": {"meta": {"contentType": "application/json"}},
                            }
                        },
                    },
                },
            },
        }
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify(dict(request.form))

    operation = ctx.openapi.load_app_schema(app)["/upload"]["POST"]
    assert operation.Case(body={"name": "x"}, media_type="multipart/form-data").call().json() == {"name": "x"}


def test_wsgi_swagger_multipart_mixed_form_field_reaches_the_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "consumes": ["multipart/mixed"],
                    "parameters": [
                        {"name": "name", "in": "formData", "type": "string", "required": True},
                        {"name": "tags", "in": "formData", "type": "array", "items": {"type": "string"}},
                    ],
                }
            }
        },
        version="2.0",
    )

    @app.route("/api/upload", methods=["POST"])
    def upload():
        return jsonify({"mimetype": request.mimetype, "raw": request.get_data().decode()})

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/upload"]["POST"]
    received = operation.Case(body={"name": "xy", "tags": ["a", "b"]}, media_type="multipart/mixed").call().json()
    assert (
        received["mimetype"],
        'Content-Disposition: form-data; name="name"\r\n\r\nxy\r\n' in received["raw"],
        received["raw"].count('Content-Disposition: form-data; name="tags"'),
    ) == ("multipart/mixed", True, 2)


def test_multipart_parts_follow_body_for_case_media_type(ctx):
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/mixed": {
                        "schema": {"type": "object", "properties": {"file": {"type": "object"}}},
                        "encoding": {"file": {"contentType": "application/xml"}},
                    },
                    "multipart/form-data": {
                        "schema": {"type": "object", "properties": {"file": {"type": "string", "format": "binary"}}}
                    },
                },
            },
        },
    )
    case = operation.Case(body={"file": b"data"}, media_type="multipart/form-data")
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["files"] == [
        ("file", ("file", b"data", "application/octet-stream"))
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (".", "%2E"),
        ("..", "%2E%2E"),
        (".foo", ".foo"),
        ("%2E", "%2E"),
        ("%2e", "%2E"),
        ("%2E%2E", "%2E%2E"),
        ("%2e%2e", "%2E%2E"),
        # Spaces in path segments must percent-encode, not form-encode (GH-4252)
        ("2 m above gnd", "2%20m%20above%20gnd"),
        ("a+b", "a%2Bb"),
        ("a/b", "a%2Fb"),
    ],
)
def test_path_parameters_quotation(value, expected):
    # See GH-1036
    assert quote_all({"encoded": EncodedPath("a%2C"), "foo": value}) == {"encoded": "a%2C", "foo": expected}
