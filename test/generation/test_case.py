import base64
import copy
import json
import re
import socket
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import combinations
from unittest.mock import ANY
from urllib.parse import urlsplit

import fastapi
import flask
import pytest
import requests
import werkzeug
from fastapi import FastAPI, Request
from hypothesis import Phase
from hypothesis import strategies as st
from hypothesis.vendor.pretty import pretty
from requests.structures import CaseInsensitiveDict

import schemathesis
from schemathesis.checks import not_a_server_error
from schemathesis.config import SchemathesisConfig
from schemathesis.core import SCHEMATHESIS_TEST_CASE_HEADER
from schemathesis.core.errors import IncorrectUsage, InvalidSchema
from schemathesis.core.failures import Failure, FailureGroup
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, ParameterLocation, RawQueryString
from schemathesis.core.transforms import deepclone, merge_at
from schemathesis.core.transport import USER_AGENT, Response
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import CoverageScenario
from schemathesis.python.asgi import ASGIClient
from schemathesis.specs.openapi.checks import content_type_conformance, response_schema_conformance
from schemathesis.transport.prepare import get_default_headers
from test.apps.catalog.graphql.bookstore import books
from test.fixtures.app_runner import accept_connections
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import refusing_url, run_given


@pytest.fixture
def schema_with_payload(ctx):
    return ctx.openapi.load_schema(
        {
            "/data": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/plain"),
                },
                "put": {
                    "requestBody": {"$ref": "#/components/requestBodies/Sample"},
                },
                "patch": {
                    "requestBody": {"$ref": "#/components/requestBodies/Ref"},
                },
            },
        },
        components={
            "requestBodies": {
                "Sample": {
                    "required": True,
                    "content": {"text/plain": {"schema": {"type": "object"}}},
                },
                "Ref": {"$ref": "#/components/requestBodies/Sample"},
            }
        },
    )


def test_make_case_explicit_media_type(schema_with_payload):
    for method in ("POST", "PUT", "PATCH"):
        case = schema_with_payload["/data"][method].Case(body="<foo></foo>", media_type="text/xml")
        assert case.media_type == "text/xml"


def test_make_case_automatic_media_type(schema_with_payload):
    for method in ("POST", "PUT", "PATCH"):
        case = schema_with_payload["/data"][method].Case(body="foo")
        assert case.media_type == "text/plain"


def test_make_case_missing_media_type(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/data": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "text/plain": {"schema": {"type": "string"}},
                            "application/json": {"schema": {"type": "array"}},
                        },
                    },
                },
            },
        }
    )
    with pytest.raises(IncorrectUsage):
        schema["/data"]["POST"].Case(body="foo")


# Masking works on copies; the case keeps the values it sends.
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"path_parameters": {"name": "test"}}, "Case(path_parameters={'name': 'test'})"),
        (
            {"path_parameters": {"name": "test"}, "query": {"q": 1}},
            "Case(path_parameters={'name': 'test'}, query={'q': 1})",
        ),
        (
            {"path_parameters": {"name": "test", "token": "abc"}},
            "Case(path_parameters={'name': 'test', 'token': '[Filtered]'})",
        ),
        (
            {"headers": {"Authorization": "Basic dXNlcjpwYXNz", "X-Trace": "1"}},
            "Case(headers={'Authorization': '[Filtered]', 'X-Trace': '1'})",
        ),
        (
            {"cookies": {"session": "abc", "theme": "dark"}},
            "Case(cookies={'session': '[Filtered]', 'theme': 'dark'})",
        ),
        (
            {"headers": {"Cookie": "session=abc; theme=dark"}},
            "Case(headers={'Cookie': 'session=[Filtered]; theme=dark'})",
        ),
        (
            {"query": {"api_key": "abc", "ids": [1, 2]}},
            "Case(query={'api_key': '[Filtered]', 'ids': [1, 2]})",
        ),
        (
            {"query": [("page", 1), ("api_key", "a"), ["token", ["b"]], ("filter", {"secret": "c"})]},
            "Case(query=[('page', 1), ('api_key', '[Filtered]'), ['token', ['[Filtered]']],"
            " ('filter', {'secret': '[Filtered]'})])",
        ),
        ({"query": (("page", 1), ("api_key", "a"))}, "Case(query=(('page', 1), ('api_key', '[Filtered]')))"),
        ({"query": [1, ("page",), {"token": "a"}]}, "Case(query=[1, ('page',), {'token': '[Filtered]'}])"),
        ({"query": "page=1&&to%6Ben=a&flag"}, "Case(query='page=1&&to%6Ben=%5BFiltered%5D&flag')"),
        ({"query": b"page=1"}, "Case(query=b'page=1')"),
        (
            {"query": {RAW_QUERY_STRING_KEY: RawQueryString("page=1&api_key=a")}},
            "Case(query={'x-schemathesis-raw-query-string': 'page=1&api_key=%5BFiltered%5D'})",
        ),
        (
            {"body": {"user": {"password": "abc", "name": "x"}, "tags": [{"secret": "abc"}]}},
            "Case(body={'user': {'password': '[Filtered]', 'name': 'x'}, 'tags': [{'secret': '[Filtered]'}]})",
        ),
        ({"body": [{"password": "abc"}]}, "Case(body=[{'password': '[Filtered]'}])"),
        ({"body": "password=abc"}, "Case(body='password=abc')"),
        ({"body": {1: "x", "token": "s"}}, "Case(body={1: 'x', 'token': '[Filtered]'})"),
    ],
    ids=[
        "path",
        "path-and-query",
        "sensitive-path",
        "sensitive-header",
        "sensitive-cookie",
        "cookie-header",
        "sensitive-query",
        "query-pairs",
        "tuple-query-pairs",
        "malformed-query-pairs",
        "raw-query",
        "bytes-query",
        "raw-query-in-mapping",
        "nested-object-body",
        "array-body",
        "string-body",
        "non-string-key-body",
    ],
)
def test_case_repr(ctx, kwargs, expected):
    operation = ctx.openapi.load_operation(
        "POST /users/{name}",
        {
            "requestBody": ctx.openapi.request_body({}, required=None),
        },
    )
    case = operation.Case(**deepclone(kwargs))
    assert (repr(case), {name: getattr(case, name) for name in kwargs}) == (expected, kwargs)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {"auth": {"basic": {"username": "user", "password": "pass"}}},
            "Case(headers={'Authorization': '[Filtered]'})",
        ),
        ({"headers": {"X-API-Key": "abc"}}, "Case(headers={'X-API-Key': '[Filtered]'})"),
        (
            {"headers": {"X-API-Key": "abc"}, "output": {"sanitization": {"replacement": "***"}}},
            "Case(headers={'X-API-Key': '***'})",
        ),
        (
            {
                "auth": {"basic": {"username": "user", "password": "pass"}},
                "output": {"sanitization": {"enabled": False}},
            },
            "Case(headers={'Authorization': 'Basic dXNlcjpwYXNz'})",
        ),
    ],
    ids=["auth-basic", "headers", "custom-replacement", "sanitization-disabled"],
)
def test_generated_case_repr_follows_output_sanitization(ctx, config, expected):
    operation = ctx.openapi.load_operation("GET /users", config=schemathesis.Config.from_dict(config))
    assert [repr(case) for case in generate_many(operation.as_strategy(), 1)] == [expected]


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("converter", [lambda x: x, lambda x: x + "/"], ids=["as-is", "trailing-slash"])
def test_as_transport_kwargs(ctx, override, converter):
    api = ctx.openapi.apps.success()
    base_url = converter(f"{api.base_url}/api")
    operation = ctx.openapi.load_operation("GET /success")
    case = operation.Case(cookies={"TOKEN": "secret"})
    if override:
        data = case.as_transport_kwargs(base_url)
    else:
        operation.base_url = base_url
        data = case.as_transport_kwargs()
    assert data == {
        "headers": {**get_default_headers(), "User-Agent": USER_AGENT, SCHEMATHESIS_TEST_CASE_HEADER: ANY},
        "method": "GET",
        "params": {},
        "cookies": {"TOKEN": "secret"},
        "url": f"{api.base_url}/api/success",
    }
    response = requests.request(**data)
    assert response.status_code == 200
    assert response.json() == {"success": True}


def test_mutate_body(ctx):
    api = ctx.openapi.apps.users_crud()
    schema = schemathesis.openapi.from_url(api.schema_url)
    operation = schema["/users/"]["post"]
    case = operation.Case(body={"foo": "bar"})
    response = case.call()
    assert response.request.body == json.dumps(case.body).encode()
    schema.app = 42
    assert case.as_transport_kwargs()["json"] == case.body


def test_reserved_characters_in_operation_name(ctx):
    # See GH-992
    operation = ctx.openapi.load_operation("GET /foo:bar")
    case = operation.Case()
    assert case.as_transport_kwargs("/")["url"] == "/foo:bar"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, {"User-Agent": USER_AGENT, "X-Key": "foo"}),
        ({"User-Agent": "foo/1.0"}, {"User-Agent": "foo/1.0", "X-Key": "foo"}),
        ({"X-Value": "bar"}, {"X-Value": "bar", "User-Agent": USER_AGENT, "X-Key": "foo"}),
        ({"UsEr-agEnT": "foo/1.0"}, {"UsEr-agEnT": "foo/1.0", "X-Key": "foo"}),
    ],
)
def test_as_transport_kwargs_override_user_agent(ctx, headers, expected):
    api = ctx.openapi.apps.success()
    operation = ctx.openapi.load_operation("GET /success")
    operation.base_url = f"{api.base_url}/api"
    original_headers = headers.copy()
    case = operation.Case(headers=headers)
    data = case.as_transport_kwargs(headers={"X-Key": "foo"})
    expected[SCHEMATHESIS_TEST_CASE_HEADER] = ANY
    assert data == {
        "headers": {**get_default_headers(), **expected},
        "method": "GET",
        "params": {},
        "cookies": {},
        "url": f"{api.base_url}/api/success",
    }
    assert case.headers == original_headers
    response = requests.request(**data)
    assert response.status_code == 200
    assert response.json() == {"success": True}


@pytest.mark.parametrize("header", ["content-Type", "Content-Type"])
def test_as_transport_kwargs_override_content_type(ctx, header):
    operation = ctx.openapi.load_operation(
        "POST /data", {"requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/plain")}
    )
    case = operation.Case(body="<html></html>", media_type="text/plain")
    data = case.as_transport_kwargs(headers={header: "text/html"})
    assert data == {
        "method": "POST",
        "data": b"<html></html>",
        "params": {},
        "cookies": {},
        "headers": {
            **get_default_headers(),
            header: "text/html",
            "User-Agent": USER_AGENT,
            SCHEMATHESIS_TEST_CASE_HEADER: ANY,
        },
        "url": "/data",
    }


@pytest.mark.parametrize("override", [False, True])
def test_call(ctx, override):
    api = ctx.openapi.apps.success()
    base_url = f"{api.base_url}/api"
    operation = ctx.openapi.load_operation("GET /success")
    case = operation.Case()
    if override:
        response = case.call(base_url)
    else:
        operation.base_url = base_url
        response = case.call()
    assert response.status_code == 200
    assert response.json() == {"success": True}


def custom_check(ctx, response, case):
    pass


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"additional_checks": (custom_check,)},
        {"excluded_checks": (not_a_server_error,)},
    ],
)
def test_call_and_validate(ctx, kwargs):
    api = ctx.openapi.apps.success()
    api_schema = schemathesis.openapi.from_url(api.schema_url)

    @run_given(case=api_schema["/api/success"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        case.call_and_validate(**kwargs)


def test_call_and_validate_negative_case_with_body_override(ctx):
    api = ctx.openapi.apps.payload()
    api_schema = schemathesis.openapi.from_url(api.schema_url)

    @run_given(
        case=api_schema["/api/payload"]["POST"].as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=5
    )
    def test(case):
        case.call_and_validate(json={"name": "John"})


_CALLER_BODIES = [({"json": {"name": "John"}}, b'{"name": "John"}'), ({"data": b"caller bytes"}, b"caller bytes")]
_GENERATED_BODIES = [None, {"name": 1}, b"generated bytes"]


@pytest.fixture(params=["requests", "wsgi", "asgi"])
def payload_target(request, ctx):
    if request.param == "asgi":
        received: list[bytes] = []
        app = FastAPI()

        @app.post("/api/payload")
        async def payload(incoming: Request):
            received.append(await incoming.body())
            return fastapi.Response(status_code=200)

        schema = schemathesis.openapi.from_asgi("/openapi.json", app)
        return schema["/api/payload"]["POST"], lambda: received[-1]
    api = ctx.openapi.apps.payload()
    if request.param == "wsgi":
        schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)
    else:
        schema = schemathesis.openapi.from_url(api.schema_url)
    return schema["/api/payload"]["POST"], lambda: api.requests[-1].body


@pytest.mark.parametrize("generated", _GENERATED_BODIES, ids=["null", "object", "bytes"])
@pytest.mark.parametrize(("caller", "expected"), _CALLER_BODIES, ids=["json", "data"])
def test_body_passed_by_the_caller_replaces_the_generated_one(payload_target, generated, caller, expected):
    operation, received = payload_target
    case = operation.Case(body=generated, media_type="application/json")
    response = case.call(**caller)
    # What the application received, and what the response reports as sent (used for reproduction).
    assert (received(), response.request.body) == (expected, expected)


def test_metadata_has_only_relevant_components(ctx):
    api = ctx.openapi.apps.custom_format()
    api_schema = schemathesis.openapi.from_url(api.schema_url)

    operation = api_schema["/api/custom_format"]["GET"]

    @run_given(
        case=operation.as_strategy(generation_mode=GenerationMode.POSITIVE)
        | operation.as_strategy(generation_mode=GenerationMode.NEGATIVE),
        max_examples=10,
    )
    def test(case):
        assert len(case.meta.components) == 1
        assert ParameterLocation.QUERY in case.meta.components


def test_call_and_validate_for_asgi():
    app = FastAPI()

    @app.get("/users")
    async def users():
        return {"success": True}

    api_schema = schemathesis.openapi.from_dict(app.openapi())

    @run_given(case=api_schema["/users"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        with pytest.raises(IncorrectUsage, match="If you use the ASGI integration"):
            case.call_and_validate()


def test_asgi_call_with_and_without_explicit_base_url():
    app = FastAPI()

    @app.get("/items")
    def items():
        return {"ok": True}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    case = schema["/items"]["GET"].Case()
    assert case.call().status_code == 200
    assert case.call(base_url="http://testserver").status_code == 200


@pytest.mark.parametrize("method", ["call", "call_and_validate"])
@pytest.mark.parametrize(
    ("servers", "suggestion", "path"),
    [
        ([], '    schema.config.update(base_url="https://api.example.com")\n', "/users"),
        (
            [{"url": "https://api.example.com/v1"}],
            "Your schema declares a server at https://api.example.com/v1:\n"
            '    schema.config.update(base_url="https://api.example.com/v1")\n',
            "/v1/users",
        ),
    ],
    ids=["no-servers", "declared-server"],
)
def test_call_without_base_url_error_message(ctx, method, servers, suggestion, path):
    schema = ctx.openapi.load_schema({"/users": {"get": {}}}, servers=servers)
    with pytest.raises(IncorrectUsage) as exc_info:
        getattr(schema["/users"]["GET"].Case(), method)()
    assert str(exc_info.value) == (
        "The `base_url` argument is required when specifying a schema via a file, "
        "so Schemathesis knows where to send the data.\n"
        f"{suggestion}"
        f"You can also pass `base_url` to `Case.{method}`.\n"
        "If you use the ASGI integration, please provide your test client as the `session` argument to `call`.\n"
        f"URL: {path}"
    )


def test_call_without_base_url_ignores_malformed_swagger_schemes():
    schema = schemathesis.openapi.from_dict(
        {
            "swagger": "2.0",
            "info": {"title": "Test", "version": "1"},
            "host": "example.org",
            "schemes": "http",
            "paths": {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}},
        }
    )
    with pytest.raises(IncorrectUsage, match=r'schema\.config\.update\(base_url="https://api\.example\.com"\)'):
        schema["/users"]["GET"].Case().call()


def test_validate_response(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /users")
    case = operation.Case()
    with pytest.raises(FailureGroup):
        case.validate_response(response_factory.requests(status_code=418))


def test_failure_group_shown_with_public_types(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /users")
    with pytest.raises(schemathesis.errors.FailureGroup) as exc:
        operation.Case().validate_response(response_factory.requests(status_code=500))

    assert all(isinstance(failure, schemathesis.errors.Failure) for failure in exc.value.exceptions)
    assert (
        traceback.format_exception_only(exc.value)[0].splitlines()[0]
        == "schemathesis.errors.FailureGroup: Schemathesis found 2 distinct failures"
    )


def test_validate_response_no_errors(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /users")
    case = operation.Case()
    assert case.validate_response(response_factory.requests(status_code=200)) is None


@pytest.mark.parametrize(
    "validate",
    [
        lambda case, response: case.validate_response(response),
        lambda case, response: case.operation.validate_response(response),
    ],
    ids=["case", "operation"],
)
def test_validate_response_unsupported_response_type(ctx, validate):
    operation = ctx.openapi.load_operation("GET /users")
    with pytest.raises(IncorrectUsage) as exc_info:
        validate(operation.Case(), {"status": 200})
    assert str(exc_info.value) == (
        "Unsupported response type: `dict`. Expected one of: `requests.Response`, `httpx.Response`, "
        "`httpx2.Response`, `werkzeug.test.TestResponse` or `schemathesis.Response`."
    )


def test_validate_response_custom_check_raising_while_handling_error(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /x")
    case = operation.Case()

    def has_id(ctx, response, case):
        try:
            response.json()["id"]
        except KeyError:
            raise AssertionError("Missing `id`") from None

    with pytest.raises(FailureGroup) as exc:
        case.validate_response(response_factory.requests(content=b"{}"), checks=[has_id])
    assert [(failure.title, failure.message) for failure in exc.value.exceptions] == [
        ("Custom check failed: `has_id`", "Missing `id`")
    ]


@pytest.mark.parametrize(
    ("id_message", "name_message", "expected"),
    [
        (
            "Missing `id`",
            "Missing `name`",
            "Schemathesis found 4 distinct failures\n\n"
            "- ST101 Server error\n\n"
            "- ST901 Custom check failed: `has_id`\n\n"
            "    Missing `id`\n\n"
            "- ST901 Custom check failed: `has_name`\n\n"
            "    Missing `name`\n\n"
            "- ST103 Undocumented status code\n\n"
            "    Received: 500\n"
            "    Documented: 200\n\n"
            "[500] Internal Server Error:\n\n"
            "    `{}`\n\n"
            "Reproduce with:\n\n"
            "    curl -X GET --insecure http://127.0.0.1/items\n\n",
        ),
        (
            "",
            "",
            "Schemathesis found 4 distinct failures\n\n"
            "- ST101 Server error\n\n"
            "- ST901 Custom check failed: `has_id`\n\n"
            "- ST901 Custom check failed: `has_name`\n\n"
            "- ST103 Undocumented status code\n\n"
            "    Received: 500\n"
            "    Documented: 200\n\n"
            "[500] Internal Server Error:\n\n"
            "    `{}`\n\n"
            "Reproduce with:\n\n"
            "    curl -X GET --insecure http://127.0.0.1/items\n\n",
        ),
    ],
    ids=["distinct-messages", "equal-messages"],
)
def test_validate_response_orders_failures_by_severity_and_kind(
    ctx, response_factory, id_message, name_message, expected
):
    operation = ctx.openapi.load_operation("GET /items")

    def has_name(ctx, response, case):
        raise AssertionError(name_message)

    def has_id(ctx, response, case):
        raise AssertionError(id_message)

    with pytest.raises(FailureGroup) as exc:
        operation.Case().validate_response(
            response_factory.core(status_code=500, url="http://127.0.0.1/items"), additional_checks=[has_name, has_id]
        )
    assert (exc.value.message, [failure.title for failure in exc.value.exceptions]) == (
        expected,
        [
            "Server error",
            "Custom check failed: `has_id`",
            "Custom check failed: `has_name`",
            "Undocumented status code",
        ],
    )


def validate_with_case(case, response):
    case.validate_response(response, checks=[response_schema_conformance])


def validate_with_operation(case, response):
    case.operation.validate_response(response)


@pytest.mark.parametrize("validate", [validate_with_case, validate_with_operation], ids=["case", "operation"])
def test_failure_in_hypothesis_test_is_shrunk(ctx, response_factory, validate):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "price", {"type": "integer"})],
            "responses": {
                "200": ctx.openapi.response(
                    {
                        "type": "object",
                        "properties": {"low": {"maximum": 100}, "high": {"maximum": 100}},
                    }
                )
            },
        },
    )

    with pytest.raises(FailureGroup) as exc:

        @run_given(
            case=operation.as_strategy(generation_mode=GenerationMode.POSITIVE),
            max_examples=10,
            derandomize=True,
            phases=[Phase.generate, Phase.shrink],
        )
        def test(case):
            price = case.query["price"]
            validate(case, response_factory.requests(content=json.dumps({"low": price, "high": price}).encode()))

    assert sorted((failure.instance_path, failure.instance) for failure in exc.value.exceptions) == [
        (["high"], 101),
        (["low"], 101),
    ]


@pytest.mark.parametrize("factory_type", ["httpx", "httpx2", "requests", "wsgi"])
@pytest.mark.parametrize(
    ("response_schema", "payload", "schema_path", "instance", "instance_path"),
    [
        ({"type": "object"}, [], ["type"], [], []),
        ({"$ref": "#/components/schemas/Foo"}, [], ["type"], [], []),
        (
            {"type": "object", "properties": {"foo": {"type": "object"}}},
            {"foo": 42},
            ["properties", "foo", "type"],
            42,
            ["foo"],
        ),
    ],
)
def test_validate_response_schema_path(
    ctx,
    response_factory,
    factory_type,
    response_schema,
    payload,
    schema_path,
    instance,
    instance_path,
):
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "post": {
                    "responses": {
                        "200": ctx.openapi.response(response_schema),
                    },
                },
            }
        },
        components={"schemas": {"Foo": {"type": "object"}}},
    )
    response = getattr(response_factory, factory_type)(content=json.dumps(payload).encode("utf-8"))
    with pytest.raises(Failure) as exc:
        schema["/test"]["POST"].validate_response(response)
    assert not schema["/test"]["POST"].is_valid_response(response)
    failure = exc.value
    assert failure.schema_path == schema_path
    assert failure.schema == {"type": "object"}
    assert failure.instance == instance
    assert failure.instance_path == instance_path


def test_response_from_requests(ctx, app_runner):
    app = ctx.openapi.make_flask_app({"/cookies": {"get": {}}})

    @app.route("/api/cookies")
    def set_cookies():
        response = flask.make_response("")
        response.set_cookie("foo", "bar")
        response.set_cookie("baz", "spam")
        return response

    response = requests.get(app_runner.openapi_url(app, path="/api/cookies"), timeout=10)
    serialized = Response.from_requests(response, True)
    assert serialized.content == b""
    assert serialized.status_code == 200
    assert serialized.http_version == "1.1"
    assert serialized.message == "OK"
    assert serialized.headers["set-cookie"] == ["foo=bar; Path=/", "baz=spam; Path=/"]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("/userz", "`/userz` not found. Did you mean `/users`?"),
        ("/what?", "`/what?` not found"),
    ],
)
def test_operation_path_suggestion(swagger_20, value, message):
    with pytest.raises(LookupError, match=re.escape(message)):
        swagger_20[value]["POST"]


def test_method_suggestion(swagger_20):
    with pytest.raises(LookupError, match="Method `PUT` not found. Available methods: GET"):
        swagger_20["/users"]["PUT"]


def test_method_suggestion_without_parameters(swagger_20):
    swagger_20.raw_schema["paths"]["/users"]["parameters"] = []
    swagger_20.raw_schema["paths"]["/users"]["x-ext"] = []
    with pytest.raises(LookupError, match="Method `PUT` not found. Available methods: GET$"):
        swagger_20["/users"]["PUT"]


@pytest.mark.parametrize("method", ["PUT", "MOVE"], ids=["standard", "non-standard"])
def test_method_suggestion_lists_additional_operations(ctx, method):
    schema = ctx.openapi.load_schema(
        {
            "/files": {
                "get": {},
                "additionalOperations": {"COPY": {"responses": {"201": {"description": "Copied"}}}},
            }
        },
        version="3.2.0",
    )
    with pytest.raises(LookupError, match=f"Method `{method}` not found. Available methods: GET, COPY$"):
        schema["/files"][method]


def test_method_lookup_on_path_without_operations(ctx):
    schema = ctx.openapi.load_schema({"/users": {"parameters": []}})
    assert len(schema["/users"]) == 0
    with pytest.raises(LookupError, match="^Method `GET` not found.$"):
        schema["/users"]["GET"]


@pytest.mark.parametrize("mode", list(GenerationMode))
@pytest.mark.hypothesis_nested
def test_generation_mode_is_available(ctx, mode):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "requestBody": ctx.openapi.request_body({"type": "string"}, media_type="text/plain"),
        },
    )

    @run_given(case=operation.as_strategy(generation_mode=mode), max_examples=1)
    def test(case):
        assert case.meta.generation.mode == mode


@pytest.mark.hypothesis_nested
def test_disabled_security_parameters_are_not_serialized_into_query(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/data": {
                "get": {
                    "parameters": [
                        {
                            "name": "ids",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "array", "items": {"type": "integer"}, "minItems": 2},
                            "explode": False,
                        }
                    ],
                },
            },
        },
        components={"securitySchemes": {"ApiKey": {"type": "apiKey", "in": "query", "name": "key"}}},
        security=[{"ApiKey": []}],
    )
    schema.config.generation.update(with_security_parameters=False)

    @run_given(case=schema["/data"]["GET"].as_strategy(), max_examples=5)
    def test(case):
        assert list(case.query) == ["ids"]
        assert case.query["ids"].count(",") >= 1


@pytest.mark.hypothesis_nested
def test_negative_multipart_keeps_registered_media_type_for_text_property(ctx):
    schemathesis.openapi.media_type("image/png", st.just(b"\x89PNG"))
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"file": {"type": "string"}, "size": {"type": "integer"}},
                            "required": ["file", "size"],
                        },
                        "encoding": {"file": {"contentType": "image/png"}},
                    }
                },
            },
        },
    )

    bodies = [case.body for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 200)]
    # Negative bodies may omit `file` or not be objects at all; where `file` is present, it keeps its media type.
    assert {body["file"] for body in bodies if isinstance(body, dict) and "file" in body} == {b"\x89PNG"}


@pytest.mark.hypothesis_nested
def test_case_insensitive_headers(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "parameters": [ctx.openapi.parameter("header", "X-id", {"type": "string"})],
        },
    )

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        assert "X-id" in case.headers
        case.headers["x-ID"] = "foo"
        assert len(case.headers) == 1
        assert case.headers["X-id"] == "foo"


def test_headers_set_to_none_stay_case_insensitive(ctx):
    case = ctx.openapi.load_operation("GET /data", {}).Case(headers={"X-Id": "1"})
    case.headers = None
    case.headers["X-Id"] = "2"
    assert case.headers["x-id"] == "2"


def test_iter_parameters(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data",
        {
            "parameters": [
                ctx.openapi.parameter("header", "X-id", {"type": "string"}),
                ctx.openapi.parameter("query", "q", {"type": "string"}),
            ],
        },
    )
    params = list(operation.iter_parameters())
    assert len(params) == 2
    assert params[0].name == "X-id"
    assert params[1].name == "q"


@pytest.mark.parametrize("factory_type", ["httpx", "httpx2", "requests", "wsgi"])
def test_checks_errors_deduplication(ctx, response_factory, factory_type):
    # See GH-1394
    operation = ctx.openapi.load_operation(
        "GET /data",
        {
            "responses": {"200": ctx.openapi.response({"type": "integer"})},
        },
    )
    case = operation.Case()
    response = getattr(response_factory, factory_type)(content=b"42", content_type=None)
    with pytest.raises(FailureGroup) as exc:
        case.validate_response(response, checks=(content_type_conformance, response_schema_conformance))
    assert len(exc.value.exceptions) == 1


def test_validate_response_failure_is_catchable_from_public_errors(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /data")
    case = operation.Case()
    with pytest.raises(schemathesis.errors.FailureGroup):
        case.validate_response(response_factory.requests(status_code=500))


def test_operation_hash(openapi_30):
    _ = {i.ok() for i in openapi_30.get_all_operations()}


def test_operation_and_case_never_equal_foreign_objects(ctx):
    operation = ctx.openapi.load_operation("GET /data")
    assert operation != "GET /data"
    assert operation.Case() != "GET /data"


def test_hypothesis_reports_omit_schema_and_parameter_sets(ctx):
    # Falsifying-example reports would otherwise dump whole schemas into the output.
    schema = ctx.openapi.load_schema({"/data": {"get": {}}})
    assert (pretty(schema), pretty(schema["/data"]["GET"].query)) == ("", "")


def test_operation_survives_deepcopy_as_the_same_object(ctx):
    operation = ctx.openapi.load_operation("GET /data")
    assert copy.deepcopy(operation) is operation  # noqa: TID251


@pytest.fixture
def echo_app(ctx):
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})

    @app.route("/users")
    def users():
        time.sleep(float(flask.request.args.get("delay", 0)))
        return flask.jsonify(
            {"headers": dict(flask.request.headers), "cookies": flask.request.cookies, "query": flask.request.args}
        )

    return app


@pytest.mark.parametrize("arg", ["headers", "cookies"])
def test_call_overrides(ctx, echo_app, arg):
    schema = ctx.openapi.load_app_schema(echo_app)
    original = {"A": "X", "B": "X"}
    case = schema["/users"]["GET"].Case(headers=original, cookies=original, query=original)
    received = case.call(**{arg: {"B": "Y"}}).json()[arg]
    assert {key: received[key] for key in original} == {"A": "X", "B": "Y"}


def _echo_cookies(ctx, transport):
    if transport == "asgi":
        asgi_app = FastAPI()

        @asgi_app.get("/users")
        def asgi_users(request: Request):
            return {"header": request.headers.get("Cookie"), "values": request.cookies}

        return schemathesis.openapi.from_asgi("/openapi.json", asgi_app)["/users"]["GET"]
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})

    @app.route("/users")
    def users():
        return flask.jsonify(header=flask.request.headers.get("Cookie"), values=flask.request.cookies)

    if transport == "wsgi":
        return schemathesis.openapi.from_wsgi("/openapi.json", app)["/users"]["GET"]
    return ctx.openapi.load_app_schema(app)["/users"]["GET"]


@pytest.mark.parametrize("transport", ["network", "asgi", "wsgi"])
@pytest.mark.parametrize(
    ("case_arguments", "call_arguments", "expected"),
    [
        ({}, {"headers": {"Cookie": "sid=a"}}, ["sid=a"]),
        ({"cookies": {"lang": "en"}}, {"headers": {"Cookie": "sid=a"}}, ["lang=en", "sid=a"]),
        ({"cookies": {"lang": "en"}}, {"headers": {"cookie": "sid=a;theme=dark"}}, ["lang=en", "sid=a", "theme=dark"]),
        ({"cookies": {"lang": "en"}}, {"headers": {"Cookie": "sid=a;"}}, ["lang=en", "sid=a"]),
        ({"cookies": {"lang": "en"}, "headers": {"Cookie": "sid=a"}}, {}, ["lang=en", "sid=a"]),
        ({"cookies": {"sid": "own", "lang": "en"}}, {"headers": {"Cookie": "sid=a"}}, ["lang=en", "sid=a"]),
        ({"headers": {"Cookie": "sid=a; lang=en"}}, {"headers": {"Cookie": "lang=de"}}, ["lang=de", "sid=a"]),
        ({"headers": {"Cookie": "sid=a"}}, {"headers": {"Cookie": None}, "cookies": {"lang": "en"}}, ["lang=en"]),
        ({}, {"headers": {"Cookie": "sid=a"}, "cookies": {"sid": "b"}}, ["sid=b"]),
        ({"cookies": {"lang": "en"}}, {"cookies": {"dark": True, "page": 2}}, ["dark=true", "lang=en", "page=2"]),
        ({}, {"headers": {"Cookie": "sid=a; flag"}}, ["flag", "sid=a"]),
        ({}, {"headers": {"Cookie": "sid=a; sid=b"}}, ["sid=a", "sid=b"]),
    ],
    ids=[
        "header-only",
        "next-to-case-cookies",
        "lowercase-several",
        "trailing-semicolon",
        "case-header",
        "replaces-generated",
        "case-and-passed-headers",
        "removed-with-none",
        "cookies-argument-wins",
        "boolean-and-number",
        "not-pairs",
        "repeated-name",
    ],
)
def test_call_sends_cookie_header_with_other_cookies(ctx, transport, case_arguments, call_arguments, expected):
    case = _echo_cookies(ctx, transport).Case(**case_arguments)
    response = case.call(**call_arguments)
    assert sorted(response.json()["header"].split("; ")) == expected
    assert sorted(response.request.headers["Cookie"].split("; ")) == expected


@pytest.mark.parametrize("transport", ["network", "asgi", "wsgi"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [("a%2C=,b==", "a%2C=,b=="), ('"a b=="', "a b==")],
    ids=["special-characters", "quoted"],
)
def test_call_sends_cookie_header_values_as_written(ctx, transport, value, expected):
    case = _echo_cookies(ctx, transport).Case(cookies={"lang": "en"})
    response = case.call(headers={"Cookie": f"sid={value}"})
    assert response.json()["values"] == {"lang": "en", "sid": expected}
    assert sorted(response.request.headers["Cookie"].split("; ")) == ["lang=en", f"sid={value}"]


@pytest.mark.parametrize("container", ["query", "headers", "cookies"])
def test_container_set_to_none_sends_no_values(ctx, echo_app, container):
    values = {"X-Key": "value"}
    case = ctx.openapi.load_app_schema(echo_app)["/users"]["GET"].Case(query=values, headers=values, cookies=values)
    setattr(case, container, None)

    received = case.call().json()

    assert {name for name in received if "X-Key" in received[name]} == {"query", "headers", "cookies"} - {container}


def test_body_set_to_none_is_sent_as_null(ctx):
    operation = ctx.openapi.load_operation(
        "POST /data", {"requestBody": ctx.openapi.request_body({"type": "object", "nullable": True})}
    )
    case = operation.Case(body={"key": "value"}, media_type="application/json")
    case.body = None
    assert case.as_transport_kwargs(base_url="http://127.0.0.1")["data"] == b"null"


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_serializes_container_headers(ctx, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "get": {
                    "parameters": [
                        {"name": "X-Array", "in": "header", "schema": {"type": "array"}},
                        {"name": "X-Object", "in": "header", "schema": {"type": "object"}},
                        {"name": "X-Exploded", "in": "header", "explode": True, "schema": {"type": "object"}},
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    @app.route("/users")
    def users():
        return flask.jsonify(dict(flask.request.headers))

    if transport == "requests":
        schema = ctx.openapi.load_app_schema(app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    case = schema["/users"]["GET"].Case(
        headers={"X-Array": ["a", "b"], "X-Object": {"k": "v", "k2": 1}, "X-Exploded": {"k": "v", "k2": 1}}
    )
    received = case.call().json()
    assert {name: received[name] for name in ("X-Array", "X-Object", "X-Exploded")} == {
        "X-Array": "a,b",
        "X-Object": "k,v,k2,1",
        "X-Exploded": "k=v,k2=1",
    }


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
@pytest.mark.parametrize("value", [["?"], ["#"], {"k": "?"}], ids=["question-mark", "hash", "object"])
def test_call_keeps_container_path_values_in_one_segment(ctx, transport, value):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{id}": {
                "get": {"parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}]}
            }
        }
    )

    @app.route("/items/<path:id>")
    def items(id):
        return flask.jsonify({"id": id, "query": flask.request.query_string.decode()})

    if transport == "requests":
        schema = ctx.openapi.load_app_schema(app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    case = schema["/items/{id}"]["GET"].Case(path_parameters={"id": value})
    assert case.call().json() == {"id": str(value), "query": ""}


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_percent_encodes_unsafe_cookie_values(ctx, echo_app, transport):
    if transport == "requests":
        schema = ctx.openapi.load_app_schema(echo_app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    case = schema["/users"]["GET"].Case(
        cookies={
            "ascii": "a%b",
            "encoded": "a%3Bb",
            "wide": "k,╯°□°%",
            "delimiter": "x; admin=1",
            "space": "a b%",
            "items": "1,2",
            "absent": None,
        }
    )
    assert case.call().json()["cookies"] == {
        "ascii": "a%b",
        "encoded": "a%3Bb",
        "wide": "k%2C%E2%95%AF%C2%B0%E2%96%A1%C2%B0%25",
        "delimiter": "x%3B%20admin=1",
        "space": "a%20b%25",
        "items": "1,2",
        "absent": "",
    }


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_drops_none_headers(ctx, echo_app, transport):
    if transport == "requests":
        schema = ctx.openapi.load_app_schema(echo_app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    case = schema["/users"]["GET"].Case(headers={"X-Absent": None, "X-Present": "a"})
    received = case.call().json()["headers"]
    assert "X-Absent" not in received
    assert received["X-Present"] == "a"


@pytest.fixture(params=["requests", "wsgi", "asgi"])
def echo_operation(request, ctx, echo_app):
    if request.param == "requests":
        schema = ctx.openapi.load_app_schema(echo_app)
    elif request.param == "wsgi":
        schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    else:
        app = FastAPI()

        @app.get("/users")
        def users(request: Request):
            return {"headers": dict(request.headers)}

        schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    return schema["/users"]["GET"]


@pytest.mark.parametrize("make_session", [lambda: None, requests.Session], ids=["no-session", "plain-session"])
def test_call_sends_case_headers_over_client_defaults(echo_operation, make_session):
    headers = {"User-Agent": "own/1.0", "Accept": "text/plain", "Accept-Encoding": "identity", "Connection": "close"}
    received = CaseInsensitiveDict(echo_operation.Case(headers=headers).call(session=make_session()).json()["headers"])
    assert {name: received[name] for name in headers} == headers


@pytest.mark.parametrize("name", ["User-Agent", "Accept-Encoding"])
def test_call_does_not_send_removed_headers(echo_operation, name):
    response = echo_operation.Case().call(headers={name: None})
    assert name not in CaseInsensitiveDict(response.json()["headers"])
    assert name not in response.request.headers


def test_failed_call_reports_request_without_removed_headers(ctx):
    operation = ctx.openapi.load_operation("GET /users", {})
    with refusing_url() as base_url, pytest.raises(requests.ConnectionError) as exc:
        operation.Case().call(base_url=base_url, headers={"User-Agent": None})
    assert "User-Agent" not in exc.value.request.headers


@pytest.mark.parametrize("name", ["User-Agent", "Accept"])
def test_call_sends_session_headers_over_case_ones(echo_operation, name):
    session = requests.Session()
    session.headers[name] = "kept"
    received = CaseInsensitiveDict(echo_operation.Case(headers={name: "own"}).call(session=session).json()["headers"])
    assert received[name] == "kept"


@pytest.mark.parametrize(
    ("schema", "explode", "value", "expected"),
    [
        ({"type": "object"}, True, {"k": "v", "n": 1}, "k=v,n=1"),
        ({"type": "object"}, False, {"k": "v", "n": 1}, "k,v,n,1"),
        ({"type": "array"}, False, ["x", True], "x,true"),
        ({"type": "object"}, True, {"k": "a;b", "n": "c d"}, "k=a%3Bb,n=c%20d"),
        ({"type": "object"}, False, {"k": "a;b", "n": 'q"r'}, "k,a%3Bb,n,q%22r"),
        ({"type": "array"}, False, ["a;b", "c d", 'q"r'], "a%3Bb,c%20d,q%22r"),
    ],
    ids=["object-explode", "object", "array", "object-explode-unsafe", "object-unsafe", "array-unsafe"],
)
@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_serializes_container_cookie_values(ctx, transport, schema, explode, value, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/cookies": {
                "get": {
                    "parameters": [{"name": "p", "in": "cookie", "schema": schema, "explode": explode}],
                }
            }
        }
    )

    @app.route("/cookies")
    def cookies():
        return flask.jsonify(flask.request.cookies)

    if transport == "requests":
        loaded = ctx.openapi.load_app_schema(app)
    else:
        loaded = schemathesis.openapi.from_wsgi("/openapi.json", app)
    case = loaded["/cookies"]["GET"].Case(cookies={"p": value, "plain": "kept"})
    assert case.call().json() == {"p": expected, "plain": "kept"}


UNSAFE_ITEMS = {"type": "array", "items": {"enum": ["a;b"]}, "minItems": 2, "maxItems": 2}
UNSAFE_PROPERTY = {
    "type": "object",
    "properties": {"k": {"enum": ["a;b"]}},
    "required": ["k"],
    "additionalProperties": False,
}
PERCENT_TEXT = {"type": "string", "pattern": "^a%3Bb$"}
PERCENT_ITEMS = {"type": "array", "items": PERCENT_TEXT, "minItems": 2, "maxItems": 2}


@pytest.mark.parametrize(
    ("version", "parameter", "expected"),
    [
        ("3.0.2", {"explode": False, "schema": UNSAFE_ITEMS}, "p=a%3Bb,a%3Bb"),
        ("3.0.2", {"schema": UNSAFE_PROPERTY}, "p=k=a%3Bb"),
        ("3.2.0", {"style": "cookie", "schema": UNSAFE_ITEMS}, "p=a%3Bb; p=a%3Bb"),
        ("3.0.2", {"schema": PERCENT_TEXT}, "p=a%253Bb"),
        ("3.0.2", {"schema": {**PERCENT_TEXT, "pattern": "^100%$"}}, "p=100%"),
        ("3.0.2", {"schema": PERCENT_ITEMS}, "p=a%253Bb,a%253Bb"),
        ("3.0.2", {"schema": {**UNSAFE_PROPERTY, "properties": {"k": PERCENT_TEXT}}}, "p=k=a%253Bb"),
        ("3.0.2", {"content": {"application/json": {"schema": PERCENT_TEXT}}}, "p=%22a%253Bb%22"),
        # Listed values may be written percent-encoded, and `cookie` style has no escaping.
        ("3.0.2", {"schema": {"type": "string", "enum": ["a%3Bb"]}}, "p=a%3Bb"),
        ("3.0.2", {"schema": {**PERCENT_ITEMS, "items": {"enum": ["a%3Bb"]}}}, "p=a%3Bb,a%3Bb"),
        ("3.2.0", {"style": "cookie", "schema": PERCENT_TEXT}, "p=a%3Bb"),
        ("3.2.0", {"style": "cookie", "schema": PERCENT_ITEMS}, "p=a%3Bb; p=a%3Bb"),
    ],
    ids=[
        "array",
        "object-explode",
        "cookie-style-array-explode",
        "percent-escape",
        "lone-percent",
        "percent-escape-array",
        "percent-escape-object",
        "percent-escape-json",
        "listed-percent-escape",
        "listed-percent-escape-array",
        "cookie-style-percent-escape",
        "cookie-style-percent-escape-array",
    ],
)
def test_call_encodes_generated_cookies(ctx, version, parameter, expected):
    app = ctx.openapi.make_flask_app(
        {"/cookies": {"get": {"parameters": [{"name": "p", "in": "cookie", "required": True, **parameter}]}}},
        version=version,
    )

    @app.route("/cookies")
    def cookies():
        return flask.request.headers["Cookie"]

    operation = ctx.openapi.load_app_schema(app)["/cookies"]["GET"]
    [case] = generate_many(operation.as_strategy(), 1)
    assert case.call().text == expected


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_sends_undeclared_container_cookies_as_json(ctx, echo_app, transport):
    if transport == "requests":
        schema = ctx.openapi.load_app_schema(echo_app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    case = schema["/users"]["GET"].Case(cookies={"obj": {"k": "v"}, "arr": ["x", 1]})
    assert case.call().json()["cookies"] == {"obj": "{%22k%22:%20%22v%22}", "arr": "[%22x%22%2C%201]"}


@pytest.mark.parametrize(
    ("value", "expected"), [(True, "true"), (False, "false"), (42, "42")], ids=["true", "false", "integer"]
)
@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_configured_scalar_parameters_use_json_text(ctx, transport, value, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{id}": {
                "get": {
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {}},
                        {"name": "flag", "in": "query", "required": True, "schema": {}},
                        {"name": "X-Flag", "in": "header", "required": True, "schema": {}},
                        {"name": "session", "in": "cookie", "required": True, "schema": {}},
                    ],
                }
            }
        }
    )

    @app.route("/items/<item_id>")
    def items(item_id):
        return flask.jsonify(
            {
                "path": item_id,
                "query": flask.request.args["flag"],
                "header": flask.request.headers["X-Flag"],
                "cookie": flask.request.cookies["session"],
            }
        )

    config = SchemathesisConfig.from_dict(
        {
            "parameters": {
                "path.id": value,
                "query.flag": value,
                "header.X-Flag": value,
                "cookie.session": value,
            }
        }
    )
    if transport == "requests":
        loaded = ctx.openapi.load_app_schema(app, config=config)
    else:
        loaded = schemathesis.openapi.from_wsgi("/openapi.json", app, config=config)
    operation = loaded["/items/{id}"]["GET"]
    (case,) = generate_many(operation.as_strategy(), 1)
    assert case.call().json() == {"path": expected, "query": expected, "header": expected, "cookie": expected}


@pytest.mark.parametrize("with_config", [True, False])
def test_call_verify_override(ctx, echo_app, with_config):
    schema = ctx.openapi.load_app_schema(echo_app)
    if with_config:
        schema.config.tls_verify = "/tmp"
    assert schema["/users"]["GET"].Case().call(verify=False).verify is False


def test_call_uses_configured_tls_verify(ctx, echo_app):
    schema = ctx.openapi.load_app_schema(echo_app)
    schema.config.tls_verify = False
    assert schema["/users"]["GET"].Case().call().verify is False


def _session_with_headers(headers, auth=None):
    session = requests.Session()
    session.headers.update(headers)
    session.auth = auth
    return session


# A netrc entry for the host replaces generated credentials, but not configured ones.
@pytest.mark.parametrize(
    ("config", "arguments", "expected"),
    [
        ({"basic_auth": ("user", "pass")}, {}, "Basic dXNlcjpwYXNz"),
        ({"headers": {"Authorization": "Bearer configured"}}, {}, "Bearer configured"),
        ({"headers": {"authorization": "Bearer configured"}}, {}, "Bearer configured"),
        ({}, {"headers": {"Authorization": "Bearer caller"}}, "Bearer caller"),
        ({}, {"session": _session_with_headers({"Authorization": "Bearer session"})}, "Bearer session"),
        (
            {},
            {"session": _session_with_headers({"Authorization": "Bearer session"}, ("user", "pass")), "auth": None},
            "Bearer session",
        ),
        ({}, {}, "Basic bmV0cmM6c2VjcmV0"),
    ],
    ids=[
        "configured",
        "configured-header",
        "configured-header-lowercase",
        "caller-header",
        "session-header",
        "session-header-without-auth",
        "generated",
    ],
)
def test_call_prefers_configured_auth_over_netrc(ctx, monkeypatch, tmp_path, config, arguments, expected):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc password secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    app = ctx.openapi.make_flask_app(
        {"/users": {"get": {}}},
        components={"securitySchemes": {"basic": {"type": "http", "scheme": "basic"}}},
        security=[{"basic": []}],
    )

    @app.route("/users")
    def users():
        return flask.jsonify(flask.request.headers.get("Authorization"))

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(**config)
    case = generate_many(schema["/users"]["GET"].as_strategy(), 1)[0]
    assert case.call(**arguments).json() == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"auth": None}, None),
        ({"headers": {"Authorization": "Bearer caller"}}, "Bearer caller"),
        ({}, "Basic bmV0cmM6c2VjcmV0"),
    ],
    ids=["without-auth", "caller-header", "netrc"],
)
def test_redirect_keeps_credentials_over_netrc(ctx, monkeypatch, tmp_path, arguments, expected):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc password secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    app = ctx.openapi.make_flask_app({"/users": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/users")
    def users():
        return flask.redirect("/users/")

    @app.route("/users/")
    def redirected():
        return flask.jsonify(flask.request.headers.get("Authorization"))

    schema = ctx.openapi.load_app_schema(app)
    assert schema["/users"]["GET"].Case().call(**arguments).json() == expected


@pytest.mark.parametrize(
    ("setting", "value", "base_url", "error", "match"),
    [
        ("request_timeout", 0.05, None, requests.exceptions.ReadTimeout, "timed out"),
        ("request_cert", "abc", "https://127.0.0.1:1", OSError, "invalid path: abc"),
        ("proxy", "http://127.0.0.1:1", None, requests.exceptions.ProxyError, "Unable to connect to proxy"),
    ],
    ids=["timeout", "cert", "proxy"],
)
def test_call_uses_configured_transport_settings(ctx, echo_app, setting, value, base_url, error, match):
    schema = ctx.openapi.load_app_schema(echo_app)
    setattr(schema.config, setting, value)
    with pytest.raises(error, match=match):
        schema["/users"]["GET"].Case(query={"delay": "0.2"}).call(base_url=base_url)


# The client certificate is loaded before connecting, so no server is needed.
@pytest.mark.parametrize("with_config", [True, False])
def test_call_cert_override(openapi_30, with_config):
    if with_config:
        openapi_30.config.request_cert = "/tmp"
    case = openapi_30["/users"]["GET"].Case()
    with pytest.raises(OSError, match="invalid path: abc"):
        case.call(cert="abc", base_url="https://127.0.0.1:1")


@pytest.mark.parametrize("with_config", [True, False])
def test_call_timeout_override(ctx, echo_app, with_config):
    schema = ctx.openapi.load_app_schema(echo_app)
    if with_config:
        schema.config.request_timeout = 0.05
    case = schema["/users"]["GET"].Case(query={"delay": "0.2"})
    assert case.call(timeout=42).status_code == 200


@contextmanager
def stalled_body_url() -> Iterator[str]:
    release = threading.Event()

    def stall(connection):
        with connection:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\n{")
            release.wait()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        accept_connections(listener, stall)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            release.set()


@pytest.mark.parametrize(
    ("server", "error", "expected"),
    [
        (
            refusing_url,
            requests.ConnectionError,
            "HTTPConnectionPool(host='127.0.0.1', port={port}): Max retries exceeded with url: /items?api_key=%5BFiltered%5D",
        ),
        (
            stalled_body_url,
            requests.ReadTimeout,
            "http://127.0.0.1:{port}/items?api_key=%5BFiltered%5D: Read timed out. (read timeout=0.5)",
        ),
    ],
    ids=["refused", "body-timeout"],
)
def test_call_network_error_masks_sensitive_query(ctx, server, error, expected):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [ctx.openapi.parameter("query", "api_key", {"type": "string"})],
        },
    )
    with server() as base_url, pytest.raises(error) as exc_info:
        operation.Case(query={"api_key": "s3cr3t"}).call(base_url=base_url, timeout=0.5)
    # The cause urllib3 appends to a connection error is worded differently on each platform
    message = str(exc_info.value).partition(" (Caused by")[0]
    assert [message, *exc_info.value.__notes__] == [
        expected.format(port=urlsplit(base_url).port),
        f"\nReproduce with:\n\n    curl -X GET '{base_url}/items?api_key=%5BFiltered%5D'",
    ]


@pytest.mark.parametrize("transport", ["requests", "wsgi", "asgi"])
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "-H 'x-tenant: session' {url}"),
        ({"headers": {"X-Tenant": "passed"}}, "-H 'X-Tenant: passed' {url}"),
        ({"headers": {"Cookie": "lang=passed"}}, "-H 'x-tenant: session' -H 'Cookie: lang=passed' {url}"),
        ({"cookies": {"lang": "passed"}}, "-H 'x-tenant: session' -H 'Cookie: lang=passed' {url}"),
        (
            {"headers": {"Cookie": "flag"}, "cookies": {"lang": "passed"}},
            "-H 'x-tenant: session' -H 'Cookie: [Filtered]' {url}",
        ),
        ({"params": {"page": "2"}}, "-H 'x-tenant: session' '{url}?page=2'"),
        ({"params": "api_key=s3cr3t"}, "-H 'x-tenant: session' '{url}?api_key=%5BFiltered%5D'"),
    ],
    ids=[
        "session",
        "session-and-call",
        "cookie-in-session-and-call",
        "cookies",
        "header-not-pairs-and-cookies",
        "params",
        "sensitive-params",
    ],
)
def test_reproduction_command_of_failed_call_has_session_and_passed_values(ctx, transport, arguments, expected):
    async def asgi_app(scope, receive, send):
        raise ZeroDivisionError

    def wsgi_app(environ, start_response):
        raise ZeroDivisionError

    session = requests.Session()
    session.headers.update({"Authorization": "Bearer s3cr3t", "x-tenant": "session"})
    if "Cookie" in arguments.get("headers", {}):
        session.headers["cookie"] = "lang=session"
    app = {"requests": None, "wsgi": wsgi_app, "asgi": asgi_app}[transport]
    case = ctx.openapi.load_operation("GET /items").Case()
    with refusing_url() as base_url, pytest.raises((requests.ConnectionError, ZeroDivisionError)) as exc_info:
        case.call(base_url=base_url, session=session, **arguments, **({"app": app} if app else {}))
    command = f"curl -X GET -H 'Authorization: [Filtered]' {expected.format(url=f'{base_url}/items')}"
    assert exc_info.value.__notes__ == [f"\nReproduce with:\n\n    {command}"]


def test_merge_at():
    data = {"params": {"A": 1}}
    merge_at(data, "params", {"B": 2})
    assert data == {"params": {"A": 1, "B": 2}}


@pytest.mark.parametrize("transport", ["requests", "wsgi"])
def test_call_headers_win_over_session_ones_in_other_case(ctx, echo_app, transport):
    if transport == "requests":
        schema = ctx.openapi.load_app_schema(echo_app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    session = requests.Session()
    session.headers["x-token"] = "session"
    headers = {"X-Token": "passed"}
    received = schema["/users"]["GET"].Case().call(session=session, headers=headers).json()["headers"]
    assert received["X-Token"] == "passed"
    # The same headers may go with another session next.
    assert headers == {"X-Token": "passed"}


@pytest.mark.parametrize(("call_arg", "received_as"), [("headers", "headers"), ("params", "query")])
def test_call_overrides_wsgi(echo_app, call_arg, received_as):
    schema = schemathesis.openapi.from_wsgi("/openapi.json", echo_app)
    original = {"A": "X", "B": "X"}
    case = schema["/users"]["GET"].Case(headers=original, query=original)
    received = case.call(**{call_arg: {"B": "Y"}}).json()[received_as]
    assert {key: received[key] for key in original} == {"A": "X", "B": "Y"}


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://tenant.example/api/v1/aas/X", "https://tenant.example/api/v1/aas/X/views"),
        ("/api/v1/aas/X", "http://localhost/api/v1/aas/X/views"),
    ],
)
def test_call_base_url_override_wsgi(base_url, expected):
    app = flask.Flask(__name__)

    @app.route("/<path:path>")
    def echo(path):
        return {"url": flask.request.url}

    schema = schemathesis.openapi.from_dict(
        {
            "openapi": "3.0.0",
            "info": {"title": "Test", "version": "1"},
            "paths": {"/views": {"get": {"responses": {"200": {"description": "OK"}}}}},
        }
    )
    schema.app = app
    schema.config.base_url = "http://localhost/api/v1"
    case = schema["/views"]["GET"].Case()

    response = case.call(base_url=base_url)

    assert (response.json(), response.request.url) == ({"url": expected}, expected)


def test_call_base_url_override_wsgi_graphql():
    schema = schemathesis.graphql.from_wsgi("/graphql", app=books().server)
    case = next(iter(schema.get_all_operations())).ok().Case(body="{ __typename }")

    response = case.call(base_url="http://localhost/prefix")

    assert (response.status_code, response.request.url) == (200, "http://localhost/graphql")


@pytest.mark.parametrize("from_config", [True, False], ids=["config", "call"])
@pytest.mark.parametrize(
    ("query", "params", "expected"),
    [
        ({}, None, "tenant=a%20b"),
        ({"page": 1, "tag": ["x", None], "absent": None}, None, "tenant=a%20b&page=1&tag=x"),
        ({"page": 1}, {"page": 2}, "tenant=a%20b&page=2"),
        ({"page": 1}, "sort=id", "tenant=a%20b&page=1&sort=id"),
    ],
    ids=["no-query", "case-query", "params", "raw-params"],
)
def test_call_wsgi_graphql_keeps_base_url_query(ctx, from_config, query, params, expected):
    app = flask.Flask(__name__)

    @app.route("/graphql", methods=["POST"])
    def echo():
        return {"query": flask.request.query_string.decode()}

    schema = ctx.graphql.load_sdl("type Query { hello: String }")
    schema.app = app
    base_url = "http://localhost/graphql?tenant=a%20b"
    if from_config:
        schema.config.update(base_url=base_url)
    case = schema["Query"]["hello"].Case(body="{ hello }", query=query)

    response = case.call(params=params, base_url=None if from_config else base_url)

    assert (response.json(), response.request.url) == ({"query": expected}, f"http://localhost/graphql?{expected}")


@pytest.mark.parametrize("base_url", [None, "http://localhost"], ids=["default", "call"])
def test_call_wsgi_keeps_query_declared_in_path(ctx, base_url):
    app = flask.Flask(__name__)

    @app.route("/items")
    def echo():
        return {"query": flask.request.query_string.decode()}

    case = ctx.openapi.load_operation("GET /items?action=list").Case(query={"page": 1})

    assert case.call(app=app, base_url=base_url).json() == {"query": "action=list&page=1"}


@pytest.mark.hypothesis_nested
def test_call_and_validate_refreshes_expired_graphql_token(ctx):
    app = flask.Flask(__name__)
    received = []

    @app.route("/graphql", methods=["POST"])
    def graphql_endpoint():
        received.append(flask.request.headers.get("Authorization"))
        if len(received) == 1:
            return flask.jsonify({"errors": [{"message": "Token expired"}]}), 401
        return flask.jsonify({"data": {"hello": "world"}})

    schema = ctx.graphql.load_sdl("type Query { hello: String }")
    issued = []

    @schema.auth(retry_on=[401])
    class TokenAuth:
        def get(self, case, ctx):
            issued.append(f"token-{len(issued)}")
            return issued[-1]

        def set(self, case, data, ctx):
            case.headers = {**(case.headers or {}), "Authorization": f"Bearer {data}"}

    @run_given(case=schema["Query"]["hello"].as_strategy(), max_examples=1, phases=[Phase.generate])
    def test(case):
        received.clear()
        case.call_and_validate(app=app, base_url="http://localhost/graphql")
        assert received == [f"Bearer {token}" for token in issued[-2:]]


@pytest.mark.parametrize(
    ("name", "location", "exists"),
    [
        ("X-Key", "header", True),
        ("X-Key2", "header", False),
        ("X-Key", "cookie", False),
        ("X-Key", "query", False),
        ("key", "query", True),
        ("bla", "body", False),
        ("body", "body", True),
        ("unknown", "unknown", False),
    ],
)
def test_get_parameter(ctx, name, location, exists):
    operation = ctx.openapi.load_operation(
        "GET /data/",
        {
            "parameters": [
                ctx.openapi.parameter("header", "X-Key", {"type": "string"}),
                ctx.openapi.parameter("query", "key", {"type": "string"}),
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "text/plain": {"schema": {"type": "string"}},
                    "application/json": {"schema": {"type": "array"}},
                },
            },
        },
        components={
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "name": "X-Key", "in": "header"},
            }
        },
        security=[{"ApiKeyAuth": []}],
    )

    parameter = operation.get_parameter(name, location)
    assert (parameter is not None) is exists
    if exists:
        assert parameter.name == name
        assert parameter.location == location


def test_parameter_containers_for_locations_without_parameters(ctx):
    operation = ctx.openapi.load_operation("GET /data")
    with pytest.raises(ValueError, match="`body` is not a parameter location"):
        operation.get_parameter_set(ParameterLocation.BODY)
    assert operation.Case().get_container(ParameterLocation.UNKNOWN) is None
    assert list(operation.get_bodies_for_media_type("application/json")) == []


@pytest.mark.parametrize("value", ["test", "{x}", "a}b"], ids=["plain", "braces", "closing-brace"])
def test_formatted_path(ctx, value):
    operation = ctx.openapi.load_operation("GET /users/{name}")
    case = operation.Case(path_parameters={"name": value})
    assert case.formatted_path == f"/users/{value}"


def test_formatted_path_missing_parameter(ctx):
    operation = ctx.openapi.load_operation(
        "GET /users/{name}",
        {
            "parameters": [ctx.openapi.parameter("path", "name", {"type": "string"})],
        },
    )
    case = operation.Case(path_parameters={})
    with pytest.raises(InvalidSchema, match="^Path parameter 'name' is not defined$"):
        assert case.formatted_path


# Location of a value: where the case keeps it, its name and the argument of `case.call` that sets it.
VALUE_LOCATIONS = {
    "header": ("headers", "X-Key", "headers"),
    "cookie": ("cookies", "sid", "cookies"),
    "query": ("query", "key", "params"),
    "authorization": ("headers", "Authorization", "headers"),
}
# The first of two sources in the list sets the value that is sent.
PRECEDENCE = {
    "header": ["hook-kwargs", "before-call", "call", "session", "map-case", "case"],
    "cookie": ["hook-kwargs", "call", "before-call", "map-case", "case", "session"],
    "query": ["hook-kwargs", "call", "before-call", "map-case", "case", "session"],
    "authorization": [
        "call-auth",
        "session-auth",
        "hook-kwargs",
        "before-call",
        "call",
        "session",
        "map-case",
        "configured-auth",
        "case",
    ],
}
# A configured header, which test runs also pass to every call, wins over the session, the session over `map_case`, and
# `map_case` over the configured header.
CONFIGURED_HEADER_ROWS = [
    ("config", ["config"]),
    ("config", ["config", "case"]),
    ("config", ["config", "session"]),
    ("map-case", ["config", "map-case"]),
    ("session", ["config", "map-case", "session"]),
    ("before-call", ["config", "before-call"]),
    ("hook-kwargs", ["config", "hook-kwargs"]),
]
# Sources whose value is sent in place of the one that a negative case leaves out or makes invalid.
REPLACES_LEFT_OUT = {
    "header": {"map-case", "before-call", "hook-kwargs"},
    "cookie": {"map-case", "before-call", "hook-kwargs", "call"},
    "query": {"map-case", "before-call", "hook-kwargs", "call"},
    "authorization": {"map-case", "before-call", "hook-kwargs", "call-auth"},
}
REPLACES_INVALID = {
    "header": {"config", "map-case", "before-call", "hook-kwargs", "call"},
    "cookie": {"map-case", "before-call", "hook-kwargs", "call"},
    "query": {"map-case", "before-call", "hook-kwargs", "call"},
}


def _value_rows():
    rows = []
    for location, order in PRECEDENCE.items():
        rows.extend((location, [source], None, source) for source in order)
        rows.extend((location, [winner, other], None, winner) for winner, other in combinations(order, 2))
    for location in ("header", "authorization"):
        rows.extend((location, sources, None, winner) for winner, sources in CONFIGURED_HEADER_ROWS)
    rows.extend(
        ("authorization", ["config", other], None, winner)
        for other, winner in [
            ("configured-auth", "config"),
            ("session-auth", "session-auth"),
            ("call-auth", "call-auth"),
        ]
    )
    for scenario, replacing in (
        (CoverageScenario.MISSING_PARAMETER, REPLACES_LEFT_OUT),
        (CoverageScenario.STRING_BELOW_MIN_LENGTH, REPLACES_INVALID),
    ):
        for location, winners in replacing.items():
            configured = ["config"] if location in ("header", "authorization") else []
            rows.extend(
                (location, ["case", source], scenario, source if source in winners else "case")
                for source in [*PRECEDENCE[location], *configured]
                if source != "case"
            )
    return [
        pytest.param(client, *row, id="-".join([client, row[0], "+".join(row[1]), *([row[2].value] if row[2] else [])]))
        for row in rows
        for client in _clients_for(row[0], row[1])
    ]


# Transports, and test clients passed as the session.
def _clients_for(location, sources):
    clients = ["network", "asgi", "wsgi"]
    if {"session", "session-auth"} & set(sources):
        clients.append("asgi-client")
        if location == "cookie":
            clients.append("wsgi-client")
    return clients


def _load_values_echo(ctx, client):
    parameters = [
        ctx.openapi.parameter(location, name, {"type": "string", "pattern": "^[a-z]*$", "minLength": 4})
        for location, (_, name, _) in VALUE_LOCATIONS.items()
        if location != "authorization"
    ]
    responses = {"200": {"description": "OK"}}
    paths = {
        "/declared": {"get": {"parameters": parameters, "security": [{"login": []}], "responses": responses}},
        "/undeclared": {"get": {"responses": responses}},
    }
    components = {"securitySchemes": {"login": {"type": "http", "scheme": "bearer"}}}

    def echo(headers, cookies, query):
        return {
            "header": headers.get("X-Key"),
            "cookie": cookies.get("sid"),
            "query": query.get("key"),
            "authorization": headers.get("Authorization"),
        }

    if client.startswith("asgi"):
        app = FastAPI(openapi_url=None)
        raw_schema = ctx.openapi.build_schema(paths, components=components)
        app.get("/openapi.json")(lambda: raw_schema)

        @app.get("/declared")
        @app.get("/undeclared")
        def asgi_values(request: Request):
            return echo(request.headers, request.cookies, request.query_params)

        return schemathesis.openapi.from_asgi("/openapi.json", app), app
    app = ctx.openapi.make_flask_app(paths, components=components)

    @app.route("/declared")
    @app.route("/undeclared")
    def values():
        return flask.jsonify(echo(flask.request.headers, flask.request.cookies, flask.request.args))

    if client.startswith("wsgi"):
        return schemathesis.openapi.from_wsgi("/openapi.json", app), app
    return ctx.openapi.load_app_schema(app), app


def _make_session(client, app, location, sources):
    _, name, _ = VALUE_LOCATIONS[location]
    if client == "wsgi-client":
        session = werkzeug.Client(app)
        session.set_cookie(name, "session")
        return session
    session = ASGIClient(app) if client == "asgi-client" else requests.Session()
    if "session-auth" in sources:
        session.auth = ("session-auth", "")
    if "session" in sources:
        if location == "cookie":
            session.cookies.set(name, "session")
        elif location == "query":
            session.params = {name: "session"}
        else:
            session.headers[name] = "session"
    return session


@pytest.mark.parametrize(("client", "location", "sources", "scenario", "winner"), _value_rows())
def test_value_sent_when_several_sources_set_it(ctx, client, location, sources, scenario, winner):
    container, name, argument = VALUE_LOCATIONS[location]
    schema, app = _load_values_echo(ctx, client)
    call_arguments = {}
    if "config" in sources:
        schema.config.update(headers={name: "config"})
        call_arguments["headers"] = {name: "config"}
    if "configured-auth" in sources:
        schema.config.update(basic_auth=("configured-auth", ""))
    if "call" in sources:
        call_arguments[argument] = {name: "call"}
    if "call-auth" in sources:
        call_arguments["auth"] = ("call-auth", "")
    if {"session", "session-auth"} & set(sources):
        call_arguments["session"] = _make_session(client, app, location, sources)

    if "map-case" in sources:

        @schemathesis.hook
        def map_case(context, case):
            getattr(case, container)[name] = "map-case"
            return case

    @schemathesis.hook
    def before_call(context, case, kwargs):
        if "before-call" in sources:
            getattr(case, container)[name] = "before-call"
        if "hook-kwargs" in sources:
            kwargs[argument] = {name: "hook-kwargs"}

    if scenario is not None:
        cases = collect_cases(schema["/declared"]["GET"], GenerationMode.NEGATIVE)
        case = next(
            case
            for case in cases
            if case.meta.phase.data.scenario == scenario and case.meta.phase.data.parameter == name
        )
    else:
        path = "/declared" if "case" in sources else "/undeclared"
        (case,) = generate_many(schema[path]["GET"].as_strategy(), 1)
    generated = getattr(case, container).get(name)
    if winner == "case":
        assert (generated is None) == (scenario == CoverageScenario.MISSING_PARAMETER)
    received = case.call(**call_arguments).json()[location]
    if received is not None and received.startswith("Basic "):
        received = base64.b64decode(received.removeprefix("Basic ")).decode().removesuffix(":")

    assert received == (generated if winner == "case" else winner)


@pytest.mark.parametrize(
    ("client", "expected"),
    [("network", [None, None, "own"]), ("asgi", [None, None, None]), ("wsgi", ["session", "session", "other"])],
    ids=["network", "asgi", "wsgi"],
)
def test_session_cookies_with_domain_or_path(ctx, client, expected):
    schema, _ = _load_values_echo(ctx, client)
    operation = schema["/undeclared"]["GET"]
    received = []
    for cookies in (
        [("session", {"domain": "other.example"})],
        [("session", {"path": "/other"})],
        [("own", {"domain": "127.0.0.1"}), ("other", {"domain": "other.example"})],
    ):
        session = requests.Session()
        for value, scope in cookies:
            session.cookies.set("sid", value, **scope)
        received.append(
            [operation.Case(cookies=own).call(session=session).json()["cookie"] for own in ({}, {"sid": "case"})]
        )
    assert received == [[value, "case"] for value in expected]


@pytest.mark.parametrize("client", ["network", "asgi", "wsgi"])
@pytest.mark.parametrize("params", ["key=session", [("key", "session")]], ids=["string", "pairs"])
def test_session_params_not_written_as_mapping(ctx, client, params):
    schema, _ = _load_values_echo(ctx, client)
    session = requests.Session()
    session.params = params
    received = [
        schema["/undeclared"]["GET"].Case(query=own).call(session=session).json()["query"]
        for own in ({}, {"key": "case"})
    ]
    assert (received, session.params) == ([None, "case"], params)
