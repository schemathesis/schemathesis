import re
import time

import hypothesis.errors
import jsonschema_rs
import pytest
import requests
import urllib3
from flask import jsonify, request
from hypothesis import strategies as st

import schemathesis
from schemathesis.config import ConfigError
from schemathesis.core.errors import (
    AuthenticationError,
    InternalError,
    InvalidRegexPattern,
    InvalidRegexType,
    InvalidSchema,
    UnboundPrefix,
)
from schemathesis.engine import Status, events
from schemathesis.engine.errors import EngineErrorInfo, deduplicate_errors, is_unrecoverable_network_error
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from test.utils import EventStream


def test_config_error_has_no_useful_traceback():
    info = EngineErrorInfo(ConfigError("boom"))
    assert info.has_useful_traceback is False
    assert info.title == "Configuration Error"


def test_authentication_error_traceback_visibility():
    assert EngineErrorInfo(AuthenticationError("P", "get", "boom")).has_useful_traceback is False
    assert EngineErrorInfo(AuthenticationError("P", "get", "boom", show_traceback=True)).has_useful_traceback is True


def test_refused_connection_without_a_request_points_at_the_base_url():
    error = requests.exceptions.ConnectionError(ConnectionRefusedError(111, "Connection refused"))
    assert EngineErrorInfo(error).format() == (
        "Network Error\n\nConnection failed\n\n    111 Connection refused\n\n"
        "Tip: Check that the API is running and reachable at its base URL; set the address with `--url`."
    )


def test_deduplicate_errors():
    errors = [
        requests.exceptions.ConnectionError(
            "HTTPConnectionPool(host='127.0.0.1', port=808): Max retries exceeded with url: /snapshots/uploads/%5Dw2y%C3%9D (Caused by NewConnectionError('<urllib3.connection.HTTPConnection object at 0x795a23db4ce0>: Failed to establish a new connection: [Errno 111] Connection refused'))"
        ),
        requests.exceptions.ConnectionError(
            "HTTPConnectionPool(host='127.0.0.1', port=808): Max retries exceeded with url: /snapshots/uploads/%C3%8BEK (Caused by NewConnectionError('<urllib3.connection.HTTPConnection object at 0x795a23e2a6c0>: Failed to establish a new connection: [Errno 111] Connection refused'))"
        ),
    ]
    assert len(list(deduplicate_errors(errors))) == 1


def _fuzz_errors(schema) -> tuple[list[events.NonFatalError], list[Status]]:
    stream = EventStream(schema, phases=[PhaseName.FUZZING], max_examples=10, modes=[GenerationMode.POSITIVE]).execute()
    return (
        stream.find_all(events.NonFatalError),
        [event.status for event in stream.find_all(events.ScenarioFinished)],
    )


def _schema_with_query(ctx, query_schema):
    return ctx.openapi.load_schema(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", query_schema)],
                }
            }
        }
    )


def _fail_with(exception_factory):
    def before_generate_query(context, strategy):
        def fail(value):
            raise exception_factory(value)

        return strategy.map(fail)

    return before_generate_query


def test_filter_hook_rejecting_every_case_reports_failed_health_check(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})

    @schema.hook
    def filter_query(context, query):
        return False

    errors, statuses = _fuzz_errors(schema)
    assert [event.info.format() for event in errors] == [
        "Failed Health Check\n\n"
        "Too many generated examples are filtered out for this operation\n\n"
        "Unable to identify the specific parameter. Common causes:\n"
        "  - Complex regex patterns that match few strings\n"
        "  - Multiple overlapping constraints (pattern + format + enum)\n\n"
        "Tip: Simplify constraints or widen acceptable value ranges or bypass this health check using "
        "`--suppress-health-check=filter_too_much`."
    ]
    assert statuses == [Status.ERROR]


def test_custom_format_with_huge_minimum_reports_slow_parameter(ctx):
    schemathesis.openapi.format("huge", st.text(min_size=50000, max_size=50000))
    schema = _schema_with_query(ctx, {"type": "string", "format": "huge"})
    errors, statuses = _fuzz_errors(schema)
    assert [event.info.format() for event in errors] == [
        "Failed Health Check\n\n"
        "Minimum possible example is too large for query parameter 'q'\n"
        "Schema:\n\n"
        '{\n    "type": "string",\n    "format": "huge"\n}\n\n'
        "This usually means:\n"
        "  - Arrays with large minimum size (e.g., minItems: 100)\n"
        "  - Many required properties with their own large minimums\n"
        "  - Nested structures that multiply size requirements\n\n"
        "Tip: Reduce minimum size requirements or number of required properties or bypass this health check using "
        "`--suppress-health-check=large_base_example`."
    ]
    assert statuses == [Status.ERROR]


# Only an array repeating one item fits the generation limit, so at most two values do.
def test_array_beyond_generation_limits_reports_failed_health_check(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "array", "items": {"type": "boolean"}, "minItems": 30000}
                    ),
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        return jsonify({})

    errors, statuses = _fuzz_errors(ctx.openapi.load_app_schema(app))
    assert [event.info.format() for event in errors] == [
        "Failed Health Check\n\n"
        "Generated examples exceed size limits for this operation\n\n"
        "Unable to identify the specific parameter. Common causes:\n"
        "  - Arrays with large minItems (e.g., minItems: 1000)\n"
        "  - Strings with large minLength (e.g., minLength: 10000)\n"
        "  - Deeply nested objects with many required properties\n\n"
        "Tip: Reduce minItems, minLength, or size constraints to realistic values or bypass this health check using "
        "`--suppress-health-check=data_too_large`."
    ]
    assert statuses == [Status.ERROR]


def test_custom_format_with_invalid_bounds_reports_invalid_argument(ctx):
    schemathesis.openapi.format("inverted", st.integers(min_value=5, max_value=1).map(str))
    schema = _schema_with_query(ctx, {"type": "string", "format": "inverted"})
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [
        (hypothesis.errors.InvalidArgument, "Cannot have max_value=1 < min_value=5")
    ]
    assert statuses == [Status.ERROR]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("boom", "Unexpected error during testing of this API operation: boom"),
        ("", "Unexpected error during testing of this API operation"),
    ],
    ids=["with-message", "without-message"],
)
def test_assertion_error_in_hook_reports_internal_error(ctx, message, expected):
    schema = _schema_with_query(ctx, {"type": "string"})
    schema.hook("before_generate_query")(_fail_with(lambda value: AssertionError(message)))
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [(InternalError, expected)]
    assert statuses == [Status.ERROR]


def test_index_error_in_hook_is_reported_as_raised(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})
    schema.hook("before_generate_query")(_fail_with(lambda value: IndexError("boom")))
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [(IndexError, "boom")]
    assert statuses == [Status.ERROR]


def test_malformed_media_type_set_in_hook_reports_schema_error(ctx):
    schema = ctx.openapi.load_schema(
        {"/items": {"post": {"requestBody": ctx.openapi.request_body({"type": "object"})}}}
    )

    @schema.hook
    def map_case(context, case):
        case.media_type = "application.json"
        return case

    errors, statuses = _fuzz_errors(schema)
    assert [event.info.format() for event in errors] == [
        "Schema Error\n\nMalformed media type: `application.json`\n\n"
        "Location:\n    requestBody -> content -> application.json"
    ]
    assert statuses == [Status.ERROR]


def test_assertion_error_in_hook_reports_schema_error_for_invalid_schema(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                    "responses": {"200": {"description": 5}},
                }
            }
        }
    )
    schema.hook("before_generate_query")(_fail_with(lambda value: AssertionError("boom")))
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [
        (
            InvalidSchema,
            "Invalid definition for element at index 200 in `responses`\n\n"
            "Location:\n    paths -> /items -> get -> responses -> 200\n\n"
            'Problematic definition:\n    {\n        "description": 5\n    }\n\n'
            "Error details:\n    The provided definition doesn't match any of the expected formats or types.\n\n"
            "Ensure that the definition complies with the OpenAPI specification",
        )
    ]
    assert statuses == [Status.ERROR]


def test_generation_changing_between_replays_is_not_reported_as_error(ctx):
    # Values learned from responses change what a replayed test case draws, like this filter does.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "n", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({}), 200 if request.args.get("n", type=int, default=0) % 2 == 0 else 400

    schema = ctx.openapi.load_app_schema(app)
    calls = []

    def rejects_first_value(value):
        calls.append(value)
        return len(calls) > 1

    @schema.hook
    def before_generate_case(context, strategy):
        return st.tuples(st.booleans().filter(rejects_first_value), strategy).map(lambda drawn: drawn[1])

    stream = EventStream(
        schema, phases=[PhaseName.FUZZING], max_examples=20, seed=1, modes=[GenerationMode.POSITIVE]
    ).execute()
    assert [(type(event.value), str(event.value)) for event in stream.find_all(events.NonFatalError)] == []
    assert [event.status for event in stream.find_all(events.ScenarioFinished)] == [Status.SUCCESS]


def test_non_string_pattern_in_hook_reports_invalid_regex_type(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})
    schema.hook("before_generate_query")(_fail_with(lambda value: _compile_pattern(0.0)))
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [
        (
            InvalidRegexType,
            "Invalid `pattern` value: expected a string. If your schema is in YAML, ensure `pattern` values are quoted",
        )
    ]
    assert statuses == [Status.ERROR]


def _invalid_regex_error():
    try:
        jsonschema_rs.validator_for({"format": "regex"}, validate_formats=True).validate("[a-")
    except jsonschema_rs.ValidationError as exc:
        return exc


def _type_mismatch_error():
    try:
        jsonschema_rs.validate({"type": "integer"}, "x")
    except jsonschema_rs.ValidationError as exc:
        return exc


def _raise_in_map_case(schema, error_for):
    def map_case(context, case):
        raise error_for(case.query["q"])

    schema.hook("map_case")(map_case)


def test_invalid_regex_in_hook_reports_schema_error(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})
    _raise_in_map_case(schema, lambda value: _invalid_regex_error())
    errors, statuses = _fuzz_errors(schema)
    assert [event.info.format() for event in errors] == [
        "Schema Error\n\n"
        "Failed to generate test cases for this API operation because of unsupported regular expression `[a-`\n\n"
        "Tip: Ensure your regex follows ECMA 262 (JavaScript) syntax.\n"
        "For guidance, visit: https://json-schema.org/understanding-json-schema/reference/regular_expressions"
    ]
    assert statuses == [Status.ERROR]


def test_validation_error_in_hook_is_reported_as_is(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})
    _raise_in_map_case(schema, lambda value: _type_mismatch_error())
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [
        (
            jsonschema_rs.ValidationError,
            '"x" is not of type "integer"\n\nFailed validating "type" in schema\n\nOn instance:\n    "x"',
        )
    ]
    assert statuses == [Status.ERROR]


@pytest.mark.parametrize(
    ("error", "message", "extras"),
    [
        (requests.ConnectionError("Signing is down"), "Connection failed", ["Signing is down"]),
        (requests.ConnectionError(), "Connection failed", []),
        (
            requests.exceptions.ChunkedEncodingError("Signing is down"),
            "Connection broken. The server declared chunked encoding but sent an invalid chunk",
            ["Signing is down"],
        ),
        (
            requests.exceptions.ChunkedEncodingError(),
            "Connection broken. The server declared chunked encoding but sent an invalid chunk",
            [],
        ),
        (
            requests.exceptions.ChunkedEncodingError(TimeoutError()),
            "Connection broken. The server declared chunked encoding but sent an invalid chunk",
            [],
        ),
        (requests.exceptions.SSLError("Signing is down"), "SSL verification problem", ["Signing is down"]),
        (requests.exceptions.SSLError(), "SSL verification problem", []),
        (
            requests.exceptions.SSLError(urllib3.exceptions.SSLError("Bad record MAC")),
            "SSL verification problem",
            ["Bad record MAC"],
        ),
        (requests.ReadTimeout("Signing is down"), "Signing is down", []),
        (requests.ReadTimeout(), "Read timed out", []),
    ],
    ids=[
        "connection-text",
        "connection-empty",
        "chunked-text",
        "chunked-empty",
        "chunked-wrapping-empty",
        "ssl-text",
        "ssl-empty",
        "ssl-while-reading-body",
        "read-timeout-text",
        "read-timeout-empty",
    ],
)
def test_network_error_raised_in_hook_is_reported(ctx, error, message, extras):
    schema = _schema_with_query(ctx, {"type": "string"})
    _raise_in_map_case(schema, lambda value: error)
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), event.info.title, event.info.message, event.info.extras) for event in errors] == [
        (type(error), "Network Error", message, extras)
    ]
    assert statuses == [Status.ERROR]


# Errors raised alongside an invalid regex usually restate it, so only the regex error is shown.
def test_invalid_regex_hides_other_hook_errors(ctx):
    schema = _schema_with_query(ctx, {"type": "string"})
    _raise_in_map_case(schema, lambda value: _invalid_regex_error() if value else ValueError("empty"))
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), str(event.value)) for event in errors] == [
        (
            InvalidRegexPattern,
            "Failed to generate test cases for this API operation because of unsupported regular expression `[a-`",
        )
    ]
    assert statuses == [Status.ERROR]


def test_custom_format_over_empty_elements_reports_unsatisfiable(ctx):
    schemathesis.openapi.format("no-elements", st.lists(st.nothing().map(str), max_size=3).map(str))
    schema = _schema_with_query(ctx, {"type": "string", "format": "no-elements"})
    errors, statuses = _fuzz_errors(schema)
    assert [event.info.format() for event in errors] == [
        "Schema Error\n\n"
        "Cannot generate test data for query parameter 'q'\n"
        "Schema:\n\n"
        '{\n    "type": "string",\n    "format": "no-elements"\n}\n\n'
        "This usually means:\n"
        "  - Type mismatch (e.g., enum with strings but type: integer)\n"
        "  - Contradictory constraints (e.g., minimum > maximum)\n"
        "  - Regex that's too complex to generate values for\n\n"
        "Tip: Review all parameters and request body schemas for conflicting constraints."
    ]
    assert statuses == [Status.ERROR]


def test_custom_format_beyond_size_limit_in_examples_reports_failed_health_check(ctx):
    oversized = st.lists(st.just("a"), min_size=10**7)
    # The strategy repr in this message differs across Hypothesis versions
    with pytest.raises(hypothesis.errors.InvalidArgument) as exc_info:
        oversized.validate()
    schemathesis.openapi.format("oversized", oversized.map("".join))
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string", "format": "oversized"})],
                    "requestBody": {
                        "content": {"application/json": {"schema": {"type": "object"}, "example": {"x": 1}}}
                    },
                }
            }
        }
    )
    stream = EventStream(schema, phases=[PhaseName.EXAMPLES]).execute()
    assert [event.info.format() for event in stream.find_all(events.NonFatalError)] == [
        f"Failed Health Check\n\n{exc_info.value}\n\n"
        "Tip: Reduce minimum size requirements or number of required properties or bypass this health check using "
        "`--suppress-health-check=large_base_example`."
    ]
    assert [event.status for event in stream.find_all(events.ScenarioFinished)] == [Status.ERROR]


def _compile_pattern(pattern):
    try:
        re.compile(pattern)
    except TypeError as exc:
        return exc


def test_tls_handshake_with_plain_http_server_reports_ssl_error(ctx):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    schema.config.update(base_url=api.base_url.replace("http://", "https://"))
    errors, statuses = _fuzz_errors(schema)
    assert {type(event.value) for event in errors} == {requests.exceptions.SSLError}
    assert errors[0].info.format().startswith("Network Error\n\nSSL verification problem\n\n")
    assert errors[0].info.format().endswith("\n\nTip: Bypass SSL verification with `--tls-verify=false`.")
    assert statuses == [Status.ERROR]


def test_timeout_found_alongside_a_check_failure_is_reported(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        if int(request.args["q"]) < 0:
            return jsonify({}), 500
        time.sleep(0.3)
        return jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    stream = EventStream(
        schema, phases=[PhaseName.FUZZING], max_examples=10, modes=[GenerationMode.POSITIVE], request_timeout=0.1
    ).execute()
    errors = stream.find_all(events.NonFatalError)
    assert [(type(event.value), event.info.message) for event in errors] == [
        (requests.exceptions.ReadTimeout, "Read timed out after 0.1 seconds")
    ]
    assert errors[0].info.code_sample.endswith("/items?q=0'")


def test_xml_prefix_without_namespace_reports_serialization_error(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "xml": {"name": "item"},
                            "required": ["a"],
                            "properties": {"a": {"type": "string", "xml": {"prefix": "x"}}},
                        },
                        media_type="application/xml",
                    ),
                }
            }
        }
    )
    errors, statuses = _fuzz_errors(schema)
    assert [(type(event.value), event.info.title) for event in errors] == [(UnboundPrefix, "XML serialization error")]
    assert str(errors[0].value).startswith("Unbound prefix: `x`. You need to define this namespace")
    assert statuses == [Status.ERROR]


@pytest.mark.parametrize("cause", [ConnectionAbortedError, ConnectionResetError])
def test_connection_dropped_by_the_peer_is_unrecoverable_whatever_its_message(cause):
    exc = requests.ConnectionError("Stream removed")
    exc.__cause__ = cause("Socket closed")
    assert is_unrecoverable_network_error(exc)
