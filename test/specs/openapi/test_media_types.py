import json
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import jsonschema_rs
import pytest
import yaml
from flask import jsonify, request
from hypothesis import Phase, assume
from hypothesis import strategies as st

import schemathesis
from schemathesis.core import NOT_SET
from schemathesis.core.deserialization import _parse_sse_events, parse_json_sequence
from schemathesis.core.file_samples import file_extension
from schemathesis.core.media_types import MEDIA_TYPE_STRATEGIES
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.transport.asgi import ASGI_TRANSPORT
from schemathesis.transport.requests import REQUESTS_TRANSPORT
from schemathesis.transport.wsgi import WSGI_TRANSPORT
from test.utils import run_given

HERE = Path(__file__).absolute().parent


SAMPLE_PDF = (HERE / "blank.pdf").read_bytes()
PDFS = st.sampled_from([SAMPLE_PDF])
MEDIA_TYPE = "application/pdf"
ALIAS = "application/x-pdf"


def test_pdf_generation(ctx):
    operation = ctx.openapi.load_operation(
        "POST /pdf",
        {
            "requestBody": {
                "content": {
                    MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}},
                    ALIAS: {"schema": {"type": "string", "format": "binary"}},
                },
                "required": True,
            }
        },
    )
    schemathesis.openapi.media_type(MEDIA_TYPE, PDFS, aliases=[ALIAS])

    strategy = operation.as_strategy()

    @run_given(strategy, max_examples=100)
    def test(case):
        assert case.body == SAMPLE_PDF
        assert case.media_type in (MEDIA_TYPE, ALIAS)
        for transport in (REQUESTS_TRANSPORT, WSGI_TRANSPORT):
            assert transport.serialize_case(case)["data"] == SAMPLE_PDF


def test_wildcard_media_type_uses_matching_custom_strategy(ctx):
    payloads = {"model/stl": b"STL", "model/gltf-binary": b"GLTF"}
    for media_type, payload in payloads.items():
        schemathesis.openapi.media_type(media_type, st.just(payload))

    operation = ctx.openapi.load_operation(
        "POST /image",
        {
            "requestBody": ctx.openapi.request_body({"type": "string", "format": "binary"}, media_type="model/*"),
            "responses": {"204": {"description": "OK"}},
        },
    )
    seen = set()

    @run_given(case=operation.as_strategy(), max_examples=10)
    def test(case):
        assert case.body == payloads[case.media_type]
        seen.add(case.media_type)

    assert seen == set(payloads)


IMAGE_EXTENSIONS = {"image/gif": "gif", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


@pytest.mark.parametrize(
    ("declared", "expected"),
    [("image/png", {"image/png"}), ("image/jpeg", {"image/jpeg"}), ("image/*", set(IMAGE_EXTENSIONS))],
    ids=["png", "jpeg", "wildcard"],
)
def test_built_in_image_media_types_send_matching_files(ctx, declared, expected):
    operation = ctx.openapi.load_operation(
        "POST /image",
        {
            "requestBody": ctx.openapi.request_body({"type": "string", "format": "binary"}, media_type=declared),
            "responses": {"204": {"description": "OK"}},
        },
    )
    seen = set()

    @run_given(case=operation.as_strategy(), max_examples=30)
    def test(case):
        for transport in (REQUESTS_TRANSPORT, ASGI_TRANSPORT, WSGI_TRANSPORT):
            data = transport.serialize_case(case)["data"]
            assert file_extension(data) == IMAGE_EXTENSIONS[case.media_type], f"{case.media_type}: {data[:8]!r}"
        seen.add(case.media_type)

    assert seen == expected


def test_explicit_example_with_custom_media_type(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/csv": {
                "post": {
                    "requestBody": {
                        "content": {
                            "text/csv": {
                                "schema": {"type": "array", "items": {"type": "object"}},
                                "example": [{"a": 1, "b": 2, "c": 3}, {"a": 3, "b": 4, "c": 5}],
                            },
                        },
                        "required": True,
                    },
                }
            },
        }
    )

    @app.route("/csv", methods=["POST"])
    def csv_handler():
        return jsonify({}), 200

    schemathesis.openapi.media_type("text/csv", st.sampled_from([b"a,b,c\n2,3,4"]))
    assert cli.run_openapi_app(app, "--mode=positive") == snapshot_cli


def test_malformed_registered_media_type_is_skipped(ctx):
    # A media type without a slash cannot be parsed
    MEDIA_TYPE_STRATEGIES["invalid"] = st.binary()

    # A valid content type triggers the wildcard search over registered media types
    operation = ctx.openapi.load_operation("POST /data", {"requestBody": ctx.openapi.request_body({"type": "object"})})

    strategy = operation.as_strategy()

    @run_given(strategy, max_examples=100)
    def test(case):
        assert case.media_type == "application/json"


# Pure-Python PyYAML closes top-level plain scalars with an explicit document end marker.
YAML_SCALAR_END = "" if yaml.__with_libyaml__ else "...\n"


@pytest.mark.parametrize(
    ("media_type", "body", "expected"),
    [
        ("application/yaml", "hello", f"hello\n{YAML_SCALAR_END}"),
        ("application/yaml", 42, f"42\n{YAML_SCALAR_END}"),
        ("application/xml", b"<a>1</a>", b"<a>1</a>"),
        ("application/jwt", "eyJhbGciOiJIUzI1NiJ9.e30.c2ln", b"eyJhbGciOiJIUzI1NiJ9.e30.c2ln"),
        ("application/statuslist+jwt", "eyJhbGciOiJIUzI1NiJ9.e30.c2ln", b"eyJhbGciOiJIUzI1NiJ9.e30.c2ln"),
    ],
    ids=["yaml-string", "yaml-integer", "xml-bytes", "jwt-token", "jwt-suffix-token"],
)
def test_transport_data_for_scalar_yaml_and_bytes_xml_bodies(ctx, media_type, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": {
                "content": {
                    "application/yaml": {"schema": {"type": "string"}},
                    "application/xml": {"schema": {"type": "string"}},
                    "application/jwt": {"schema": {"type": "string"}},
                    "application/statuslist+jwt": {"schema": {"type": "string"}},
                }
            },
        },
    )
    case = operation.Case(body=body, media_type=media_type)
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["data"] == expected


def test_jose_jwe_generation(ctx):
    operation = ctx.openapi.load_operation(
        "POST /jwe",
        {
            "requestBody": ctx.openapi.request_body(
                {
                    "type": "object",
                    "properties": {"payload": {"type": "integer", "enum": [42]}},
                    "required": ["payload"],
                    "additionalProperties": False,
                },
                media_type="application/jose+jwe",
            )
        },
    )

    strategy = operation.as_strategy()

    @run_given(strategy, max_examples=100)
    def test(case):
        assert case.media_type == "application/jose+jwe"
        assert case.body == {"payload": 42}
        assert REQUESTS_TRANSPORT.serialize_case(case)["json"] == {"payload": 42}


JSON_SEQUENCE_ITEM = {
    "type": "object",
    "properties": {"id": {"type": "integer"}},
    "required": ["id"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("version", "media_type", "media_type_object", "expected"),
    [
        (
            "3.2.0",
            "application/jsonl",
            {"itemSchema": JSON_SEQUENCE_ITEM},
            {"type": "array", "items": JSON_SEQUENCE_ITEM},
        ),
        (
            "3.2.0",
            "application/json-seq",
            {"itemSchema": {"$ref": "#/components/schemas/Item"}, "schema": {"maxItems": 2}},
            {"type": "array", "items": JSON_SEQUENCE_ITEM, "maxItems": 2},
        ),
        (
            "3.1.0",
            "application/x-ndjson",
            {"schema": {"type": "array", "items": JSON_SEQUENCE_ITEM}},
            {"type": "array", "items": JSON_SEQUENCE_ITEM},
        ),
    ],
    ids=["item-schema", "item-schema-and-schema", "schema-before-3.2"],
)
def test_json_sequence_body_generation(ctx, version, media_type, media_type_object, expected):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {media_type: media_type_object}},
        },
        version=version,
        components={"schemas": {"Item": JSON_SEQUENCE_ITEM}},
    )
    validator = jsonschema_rs.validator_for(expected)

    @run_given(operation.as_strategy(), max_examples=10)
    def test(case):
        assert validator.is_valid(case.body), f"Invalid body: {case.body!r}"
        assert parse_json_sequence(REQUESTS_TRANSPORT.serialize_case(case)["data"], media_type) == case.body


@pytest.mark.parametrize(
    ("media_type", "media_type_object", "part_content_type", "expected"),
    [
        (
            "multipart/mixed",
            {"itemSchema": {"$ref": "#/components/schemas/Item"}, "schema": {"maxItems": 2}},
            "application/json",
            {"type": "array", "items": JSON_SEQUENCE_ITEM, "maxItems": 2},
        ),
        (
            "multipart/byteranges",
            {"itemSchema": JSON_SEQUENCE_ITEM, "itemEncoding": {"contentType": "application/vnd.item+json"}},
            "application/vnd.item+json",
            {"type": "array", "items": JSON_SEQUENCE_ITEM},
        ),
    ],
    ids=["item-schema-and-schema", "item-encoding"],
)
def test_multipart_item_schema_body_generation(ctx, media_type, media_type_object, part_content_type, expected):
    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": {"required": True, "content": {media_type: media_type_object}},
        },
        version="3.2.0",
        components={"schemas": {"Item": JSON_SEQUENCE_ITEM}},
    )
    validator = jsonschema_rs.validator_for(expected)

    @run_given(operation.as_strategy(), max_examples=10)
    def test(case):
        assert validator.is_valid(case.body), f"Invalid body: {case.body!r}"
        kwargs = REQUESTS_TRANSPORT.serialize_case(case)
        header = f"Content-Type: {kwargs['headers']['Content-Type']}\r\n\r\n".encode()
        message = BytesParser(policy=HTTP).parsebytes(header + kwargs["data"])
        assert [message.get_content_type()] + [
            (part.get_content_type(), part.get_payload(decode=True)) for part in message.iter_parts()
        ] == [media_type] + [(part_content_type, json.dumps(item).encode()) for item in case.body]


# Event stream readers turn CR and CRLF into LF, so only LF line breaks survive the round trip.
SSE_EVENT = {
    "type": "object",
    "properties": {
        "event": {"enum": ["add", "remove"]},
        "data": {"type": "string", "not": {"pattern": "\r"}},
        "retry": {"type": "integer", "minimum": 0},
    },
    "required": ["event", "data"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("version", "media_type_object", "expected"),
    [
        (
            "3.2.0",
            {"itemSchema": {"$ref": "#/components/schemas/Event"}},
            {"type": "array", "items": SSE_EVENT},
        ),
        (
            "3.2.0",
            {"itemSchema": SSE_EVENT, "schema": {"maxItems": 2}},
            {"type": "array", "items": SSE_EVENT, "maxItems": 2},
        ),
        (
            "3.1.0",
            {"schema": {"type": "array", "items": SSE_EVENT}},
            {"type": "array", "items": SSE_EVENT},
        ),
    ],
    ids=["item-schema", "item-schema-and-schema", "schema-before-3.2"],
)
def test_event_stream_body_generation(ctx, version, media_type_object, expected):
    operation = ctx.openapi.load_operation(
        "POST /events",
        {
            "requestBody": {"required": True, "content": {"text/event-stream": media_type_object}},
        },
        version=version,
        components={"schemas": {"Event": SSE_EVENT}},
    )
    validator = jsonschema_rs.validator_for(expected)

    @run_given(operation.as_strategy(), max_examples=10)
    def test(case):
        assert validator.is_valid(case.body), f"Invalid body: {case.body!r}"
        assert _parse_sse_events(REQUESTS_TRANSPORT.serialize_case(case)["data"]) == case.body


def iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield name
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)


@pytest.mark.parametrize("mode", list(GenerationMode), ids=["positive", "negative"])
@pytest.mark.parametrize(
    ("media_type", "schema"),
    [
        ("application/xml", {"type": "object", "additionalProperties": {"type": "string"}}),
        ("text/xml", {"type": "object", "properties": {"a": {"maxLength": 5}}, "required": ["a"]}),
        (
            "application/soap+xml; charset=utf-8",
            {
                "type": "object",
                "properties": {"a": {"type": "string", "pattern": "^[^a-z]{2,4}$"}},
                "patternProperties": {"^[^a-z]$": {"type": "string"}},
                "required": ["a"],
            },
        ),
        (
            "application/xml",
            {
                "type": "object",
                "properties": {name: {"type": "string", "format": name} for name in ("regex", "json-pointer")},
                "required": ["regex", "json-pointer"],
            },
        ),
    ],
    ids=["extra-properties", "length", "patterns", "formats"],
)
def test_xml_body_has_no_forbidden_characters(ctx, media_type, schema, mode):
    # The writer cannot send these characters, so the server would read a different string
    operation = ctx.openapi.load_operation(
        "POST /items", {"requestBody": ctx.openapi.request_body(schema, media_type=media_type)}, version="3.1.0"
    )

    # Forbidden characters are a small part of the alphabet
    @run_given(operation.as_strategy(generation_mode=mode), max_examples=200, seed=1, phases=[Phase.generate])
    def test(case):
        for text in iter_strings(case.body):
            # XML parsers reject documents with forbidden characters
            ElementTree.fromstring(f"<a>{escape(text)}</a>")


def test_xml_restriction_does_not_reach_json_body_with_same_schema(ctx):
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "pattern": "^[\\x00-\\x1f]$"}},
        "required": ["a"],
        "additionalProperties": False,
    }
    operation = ctx.openapi.load_operation(
        "POST /items",
        {"requestBody": {"content": {name: {"schema": schema} for name in ("application/xml", "application/json")}}},
    )
    generated = {"application/xml": set(), "application/json": set()}

    @run_given(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=200, seed=1)
    def test(case):
        if case.body is not NOT_SET:
            generated[case.media_type].add(case.body["a"])

    assert generated["application/xml"] == {"\t", "\n", "\r"}
    assert generated["application/json"] > {"\t", "\n", "\r"}


@pytest.mark.parametrize(
    "schema",
    [
        {"additionalProperties": {"type": "string"}},
        {"additionalProperties": {"type": "string"}, "propertyNames": {"maxLength": 5}},
        {"patternProperties": {"^a": {"type": "string"}}, "additionalProperties": False},
    ],
    ids=["undeclared", "property-names", "pattern-properties"],
)
def test_multipart_field_names_reach_server_intact(ctx, app_runner, schema):
    app = ctx.openapi.make_flask_app(
        {
            "/form": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"multipart/form-data": {"schema": {"type": "object", **schema}}},
                    }
                }
            }
        },
        version="3.1.0",
    )
    received = []

    @app.route("/form", methods=["POST"])
    def form():
        received.append({*request.form, *request.files})
        return jsonify({})

    operation = schemathesis.openapi.from_url(app_runner.openapi_url(app))["/form"]["POST"]

    @run_given(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=50)
    def test(case):
        # The client percent-encodes CR and LF in names, and this server decodes only `%22`.
        assume(not any(character in name for name in case.body for character in "\r\n%"))
        case.call()
        assert received.pop() == set(case.body), f"Sent: {list(case.body)!r}"


def test_multipart_encoding_multiple_content_types(ctx):
    PNG_DATA = b"\x89PNG\r\n\x1a\n" + b"\x00" * 10
    JPEG_DATA = b"\xff\xd8\xff\xe0" + b"\x00" * 10
    schemathesis.openapi.media_type("image/png", st.just(PNG_DATA))
    schemathesis.openapi.media_type("image/jpeg", st.just(JPEG_DATA))

    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"image": {"type": "string", "format": "binary"}},
                            "required": ["image"],
                        },
                        "encoding": {"image": {"contentType": "image/png, image/jpeg"}},
                    }
                },
            },
        },
    )

    strategy = operation.as_strategy()

    content_types_seen = set()

    @run_given(strategy, max_examples=100)
    def test(case):
        if isinstance(case.body, dict):
            files, _ = case.operation.prepare_multipart(case.body, case.media_type, case.multipart_content_types)

            if files:
                for file_tuple in files:
                    name = file_tuple[0]
                    if (
                        name == "image"
                        and len(file_tuple) > 1
                        and isinstance(file_tuple[1], tuple)
                        and len(file_tuple[1]) == 3
                    ):
                        _, _, content_type = file_tuple[1]
                        assert content_type in ["image/png", "image/jpeg"], (
                            f"Got invalid content type: {content_type} (should be 'image/png' or 'image/jpeg', "
                            f"not the literal 'image/png, image/jpeg')"
                        )
                        content_types_seen.add(content_type)

    assert len(content_types_seen) == 2, (
        f"Expected both content types to be selected, but only saw: {content_types_seen}"
    )


def test_multipart_encoding_array_content_type_with_custom_strategy(ctx):
    pdf_data = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
    schemathesis.openapi.media_type("application/pdf", st.just(pdf_data))

    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"attachment": {"type": "string", "format": "binary"}},
                            "required": ["attachment"],
                        },
                        "encoding": {"attachment": {"contentType": ["application/pdf"]}},
                    }
                },
            },
        },
    )

    strategy = operation.as_strategy()

    @run_given(strategy, max_examples=100)
    def test(case):
        assert isinstance(case.body, dict)
        assert case.body["attachment"] == pdf_data
        assert case.multipart_content_types["attachment"] == "application/pdf"


PDF_MULTIPART = {
    "multipart/form-data": {
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string", "format": "binary"}},
            "required": ["file"],
        },
        "encoding": {"file": {"contentType": "application/pdf"}},
    },
}


def _pdf_upload_coverage_cases(ctx, content, parameters, modes):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))
    schema = ctx.openapi.load_schema(
        {
            "/upload": {
                "post": {
                    "parameters": parameters,
                    "requestBody": {"content": content, "required": True},
                }
            }
        }
    )
    return list(
        schema.iter_coverage_cases(
            schema["/upload"]["POST"], generation_modes=modes, generation_config=schema.config.generation
        )
    )


def test_custom_media_type_strategy_in_coverage_phase(ctx):
    # GH-3345
    content = {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}
    cases = _pdf_upload_coverage_cases(ctx, content, [], list(GenerationMode))
    # Coverage also omits the required body entirely, which has no payload to check.
    assert {case.body for case in cases} - {NOT_SET} == {b"%PDF-1.4"}


def test_multipart_encoding_with_custom_strategy_fuzzing_phase(ctx):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))

    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"file": {"type": "string", "format": "binary"}},
                            "required": ["file"],
                        },
                        "encoding": {"file": {"contentType": "application/pdf"}},
                    },
                },
                "required": True,
            },
        },
    )

    strategy = operation.as_strategy()

    @run_given(strategy, max_examples=100)
    def test(case):
        if case.body is not None and isinstance(case.body, dict) and "file" in case.body:
            assert case.body["file"] == b"%PDF-1.4"


_NAMED_FILE_PROPERTIES = {"file": {"type": "string", "minLength": 3}, "name": {"type": "string", "minLength": 2}}


@pytest.mark.parametrize(
    ("body_schema", "components"),
    [
        (
            {
                "type": "object",
                "properties": {"file": _NAMED_FILE_PROPERTIES["file"]},
                "allOf": [{"required": ["file"]}, {"properties": {"name": _NAMED_FILE_PROPERTIES["name"]}}],
            },
            {},
        ),
        (
            {"$ref": "#/components/schemas/Upload"},
            {
                "Upload": {
                    "type": "object",
                    "properties": _NAMED_FILE_PROPERTIES,
                    "required": ["name"],
                    "allOf": [{"$ref": "#/components/schemas/Upload"}],
                }
            },
        ),
    ],
    ids=["branch-without-properties", "self-referencing-branch"],
)
@pytest.mark.parametrize("mode", list(GenerationMode), ids=lambda mode: mode.value)
def test_multipart_encoding_with_properties_composed_through_all_of(ctx, body_schema, components, mode):
    schemathesis.openapi.media_type("application/pdf", st.just(b"%PDF-1.4"))
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "content": {
                    "multipart/form-data": {
                        "schema": body_schema,
                        "encoding": {"file": {"contentType": "application/pdf"}},
                    }
                },
                "required": True,
            },
        },
        version="3.1.0",
        components={"schemas": components},
    )
    files = {
        case.body["file"]
        for case in generate_many(operation.as_strategy(generation_mode=mode), 10)
        if isinstance(case.body, dict) and "file" in case.body
    }
    if mode == GenerationMode.POSITIVE:
        assert files == {b"%PDF-1.4"}
    else:
        # Negative cases may leave the part out altogether.
        assert files <= {b"%PDF-1.4"}


def test_multipart_encoding_with_custom_strategy_in_coverage_phase(ctx):
    # GH-3345: negative mode generates intentionally invalid data, so only positive cases are checked.
    tag = ctx.openapi.parameter("query", "tag", {"type": "string"}, required=False)
    cases = _pdf_upload_coverage_cases(ctx, PDF_MULTIPART, [tag], [GenerationMode.POSITIVE])
    assert {case.body["file"] for case in cases} == {b"%PDF-1.4"}


def test_multipart_encoding_required_body_parameter_coverage(ctx):
    # GH-3345: a custom body strategy must not suppress parameter coverage.
    count = ctx.openapi.parameter("query", "count", {"type": "integer", "minimum": 1, "maximum": 10})
    cases = _pdf_upload_coverage_cases(ctx, PDF_MULTIPART, [count], [GenerationMode.POSITIVE])
    assert {case.query["count"] for case in cases} == {"1", "2", "9", "10"}
