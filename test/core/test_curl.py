import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field

import pytest
import requests
from _pytest.main import ExitCode
from fastapi import FastAPI
from flask import jsonify, redirect, request
from hypothesis import HealthCheck, settings
from werkzeug.exceptions import InternalServerError

import schemathesis
from schemathesis import Case
from schemathesis.auths import AuthContext
from schemathesis.core.failures import FailureGroup
from schemathesis.core.parameters import RAW_QUERY_STRING_KEY, ParameterLocation, RawQueryString
from schemathesis.core.shell import MAX_SHELL_SCAN_BYTES, ShellType
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    CoverageScenario,
    FuzzingPhaseData,
    GenerationInfo,
    PhaseInfo,
    TestPhase,
)
from schemathesis.generation.modes import GenerationMode
from test.apps.builders import make_permissive_flask_app
from test.apps.catalog.openapi import users
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import run_given


def _make_get_users_app() -> FastAPI:
    app = FastAPI()

    @app.get("/users")
    async def root() -> dict:
        return {"success": True}

    return app


app = _make_get_users_app()
schema = schemathesis.openapi.from_dict(app.openapi())
schema.config.generation.update(modes=[GenerationMode.POSITIVE])


@dataclass
class CurlWrapper:
    testdir: field()

    def run(self, command: str):
        if "⚠️" in command:
            command = command.split("⚠️")[0].strip()
        return self.testdir.run(*shlex.split(command))

    def assert_valid(self, command: str):
        result = self.run(command)
        if result.ret != 0:
            assert "Failed to connect" in result.stderr.lines[-1]


@pytest.fixture
def curl(testdir):
    return CurlWrapper(testdir)


@pytest.fixture
def loose_schema(ctx, app_runner):
    paths = {
        "/test/{key}": {
            "post": {
                "parameters": [{"name": "key", "in": "path"}],
                "responses": {"default": {"description": "OK"}},
            }
        }
    }
    schema = ctx.openapi.load_schema(paths, version="2.0")
    # A live server responds to every generated command, so only a malformed one can make curl fail.
    app = make_permissive_flask_app(ctx.openapi.build_schema(paths, version="2.0"))
    schema.config.update(base_url=app_runner.openapi_url(app, path="/api"))
    return schema


@pytest.mark.parametrize("headers", [None, {"X-Key": "42"}, {"X-Key": ""}])
@schema.parametrize()
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
def test_as_curl_command(case: Case, headers, curl):
    case.operation.schema.config.output.sanitization.update(enabled=False)
    command = case.as_curl_command(headers)
    expected_headers = ""
    if headers:
        for name, value in headers.items():
            if not value:
                expected_headers += f" -H '{name};'"
            else:
                expected_headers += f" -H '{name}: {value}'"
    assert command == f"curl -X GET{expected_headers} http://localhost/users"
    curl.assert_valid(command)


def test_non_utf_8_body(curl):
    case = schema["/users"]["GET"].Case(body=b"42\xff", media_type="application/octet-stream")
    command = case.as_curl_command()
    assert command == "curl -X GET -H 'Content-Type: application/octet-stream' -d '42�' http://localhost/users"
    curl.assert_valid(command)


def test_body_starting_with_at_sign_is_sent_literally(curl):
    case = schema["/users"]["GET"].Case(body="@etc-passwd", media_type="text/plain")
    command = case.as_curl_command()
    assert command == "curl -X GET -H 'Content-Type: text/plain' --data-raw @etc-passwd http://localhost/users"
    curl.assert_valid(command)


def test_json_payload(curl):
    schema = schemathesis.openapi.from_dict(users.crud_asgi().spec)
    case = schema["/users/"]["POST"].Case(body={"foo": 42}, media_type="application/json")
    command = case.as_curl_command()
    assert command == "curl -X POST -H 'Content-Type: application/json' -d '{\"foo\": 42}' http://localhost/users/"
    curl.assert_valid(command)


@pytest.mark.parametrize("loader", ["from_file", "from_path"])
def test_graphql_schema_loaded_from_file(ctx, curl, loader):
    sdl = "type Query { hello: String }"
    if loader == "from_path":
        schema = schemathesis.graphql.from_path(ctx.graphql.write_sdl(sdl))
    else:
        schema = ctx.graphql.load_sdl(sdl)
    case = schema["Query"]["hello"].Case(body="{ hello }")
    command = case.as_curl_command()
    assert (
        command == "curl -X POST -H 'Content-Type: application/json' -d '{\"query\": \"{ hello }\"}' http://localhost/"
    )
    curl.assert_valid(command)


def test_explicit_headers(curl):
    # `Accept` is ignored by default, but an explicit value still reaches the command.
    name = "Accept"
    value = "application/json"
    case = schema["/users"]["GET"].Case(headers={name: value})
    command = case.as_curl_command()
    assert command == f"curl -X GET -H '{name}: {value}' http://localhost/users"
    curl.assert_valid(command)


def test_as_curl_command_sanitizes_string_query_params(curl):
    # A fresh schema avoids state left by tests that disable sanitization.
    local_schema = schemathesis.openapi.from_dict(app.openapi())
    case = local_schema["/users"]["GET"].Case(
        query={RAW_QUERY_STRING_KEY: RawQueryString("payload"), "api_key": "super-secret-token"}
    )
    command = case.as_curl_command()
    assert "payload" in command
    assert "api_key=%5BFiltered%5D" in command
    assert "super-secret-token" not in command
    curl.assert_valid(command)


class _QueryKeyAuth(requests.auth.AuthBase):
    def __call__(self, request):
        request.prepare_url(request.url, {"api_key": "query-secret"})
        return request


@pytest.mark.parametrize(
    ("auth", "secret"),
    [
        (requests.auth.HTTPBasicAuth("user", "basic-secret"), "Basic "),
        (_QueryKeyAuth(), "query-secret"),
    ],
    ids=["header", "query"],
)
def test_as_curl_command_sanitizes_credentials_from_requests_auth(curl, auth, secret):
    local_schema = schemathesis.openapi.from_dict(app.openapi())
    local_schema.auth.set_from_requests(auth)
    operation = local_schema["/users"]["GET"]
    case = operation.Case()
    local_schema.auth.set(case, AuthContext(operation=operation, app=None))
    command = case.as_curl_command()
    assert secret not in command
    assert "[Filtered]" in command or "%5BFiltered%5D" in command
    curl.assert_valid(command)


@pytest.mark.parametrize(
    ("name", "raw_query", "expected"),
    [
        ("token", "token=se=cret&&flag", "token=%5BFiltered%5D&&flag"),
        ("token", "token=secret&page=2", "token=%5BFiltered%5D&page=2"),
        ("api key", "api%20key=secret&page=2", "api%20key=%5BFiltered%5D&page=2"),
        ("token", "to%6Ben=secret&page=2", "token=%5BFiltered%5D&page=2"),
    ],
    ids=["empty-segments", "non-sensitive-pairs", "encoded-sensitive-key", "encoded-letter-in-sensitive-key"],
)
def test_as_curl_command_sanitizes_raw_query(ctx, name, raw_query, expected):
    operation = ctx.openapi.load_operation(
        "GET /q",
        {
            "parameters": [ctx.openapi.parameter("query", name, {"type": "string"}, required=None)],
        },
    )
    case = operation.Case(query={RAW_QUERY_STRING_KEY: RawQueryString(raw_query)})
    assert case.as_curl_command() == f"curl -X GET 'http://localhost/q?{expected}'"


@pytest.mark.parametrize("container", [list, tuple])
def test_as_curl_command_sanitizes_query_pairs(ctx, container):
    operation = ctx.openapi.load_operation("GET /q", {})
    query = container([("page", 1), ("api_key", "first"), ("page", 2), ("api_key", "second"), ("token", ["third"])])
    case = operation.Case()
    case.query = query
    assert case.as_curl_command() == (
        "curl -X GET 'http://localhost/q?"
        "page=1&api_key=%5BFiltered%5D&page=2&api_key=%5BFiltered%5D&token=%5BFiltered%5D'"
    )
    # The request itself is still sent with the original values
    assert case.query == query


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"email": "a@b.c", "password": "hunter2"}, '{"email": "a@b.c", "password": "[Filtered]"}'),
        ([{"password": "hunter2"}], '[{"password": "[Filtered]"}]'),
    ],
    ids=["object", "array"],
)
def test_as_curl_command_sanitizes_json_body(ctx, body, expected):
    operation = ctx.openapi.load_operation(
        "POST /sign-in",
        {
            "requestBody": ctx.openapi.request_body({}, required=None),
        },
    )
    case = operation.Case(body=body, media_type="application/json")
    assert case.as_curl_command() == (
        f"curl -X POST -H 'Content-Type: application/json' -d '{expected}' http://localhost/sign-in"
    )
    assert case.body == body


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        ("application/x-www-form-urlencoded", "-d 'email=a%40b.c&password=%5BFiltered%5D'"),
        ("multipart/form-data", '\\r\\nContent-Disposition: form-data; name="password"\\r\\n\\r\\n[Filtered]\\r\\n'),
    ],
    ids=["urlencoded", "multipart"],
)
def test_as_curl_command_sanitizes_form_body(ctx, media_type, expected):
    operation = ctx.openapi.load_operation(
        "POST /sign-in",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "object", "properties": {"email": {"type": "string"}, "password": {"type": "string"}}},
                media_type=media_type,
            ),
        },
    )
    body = {"email": "a@b.c", "password": "hunter2"}
    case = operation.Case(body=body, media_type=media_type)
    command = case.as_curl_command()
    assert "hunter2" not in command
    assert expected in command
    assert case.body == body


@pytest.mark.parametrize("container", [list, tuple])
def test_as_curl_command_sanitizes_form_pairs_from_custom_serializer(ctx, container):
    @schemathesis.serializer("application/x-www-form-urlencoded")
    def serialize_pairs(ctx, value):
        return container((name, item) for name, items in value.items() for item in items)

    operation = ctx.openapi.load_operation(
        "POST /sign-in",
        {
            "requestBody": ctx.openapi.request_body({}, media_type="application/x-www-form-urlencoded"),
        },
    )
    case = operation.Case(
        body={"password": ["first", "second"], "page": [1, 2]}, media_type="application/x-www-form-urlencoded"
    )
    assert case.as_curl_command() == (
        "curl -X POST -H 'Content-Type: application/x-www-form-urlencoded' "
        "-d 'password=%5BFiltered%5D&password=%5BFiltered%5D&page=1&page=2' http://localhost/sign-in"
    )


@pytest.mark.parametrize(
    ("case_kwargs", "headers", "sanitization", "expected"),
    [
        ({"cookies": {"sessionid": "abc", "lang": "en"}}, None, {}, "sessionid=[Filtered]; lang=en"),
        ({}, {"Cookie": "sessionid=abc; lang=en"}, {}, "sessionid=[Filtered]; lang=en"),
        ({"headers": {"Cookie": "lang=en;sessionid=abc"}}, None, {}, "lang=en; sessionid=[Filtered]"),
        ({}, {"Cookie": "lang=en; flag"}, {}, "[Filtered]"),
        (
            {},
            {"Cookie": "sessionid=abc; lang=en; theme=dark"},
            {"keys-to-sanitize": ["lang"]},
            "sessionid=[Filtered]; lang=[Filtered]; theme=dark",
        ),
        ({}, {"Cookie": "sessionid=abc; lang=en"}, {"enabled": False}, "sessionid=abc; lang=en"),
    ],
    ids=["cookie-parameters", "sent-header", "case-header", "unparsable", "custom-keys", "disabled"],
)
def test_as_curl_command_sanitizes_cookies_by_name(ctx, case_kwargs, headers, sanitization, expected):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "parameters": [
                ctx.openapi.parameter("cookie", "sessionid", {"type": "string"}, required=None),
                ctx.openapi.parameter("cookie", "lang", {"type": "string"}, required=None),
            ],
        },
        config=schemathesis.Config.from_dict({"output": {"sanitization": sanitization}}),
    )
    case = operation.Case(**case_kwargs)
    assert case.as_curl_command(headers=headers) == f"curl -X GET -H 'Cookie: {expected}' http://localhost/items"


def test_cli_output(ctx, cli, curl):
    api = ctx.openapi.apps.failure()
    result = cli.run_and_assert(api.schema_url, exit_code=ExitCode.TESTS_FAILED)
    lines = result.stdout.splitlines()
    assert "Reproduce with:" in lines
    line = f"    curl -X GET {api.base_url}/api/failure"
    assert line in lines
    command = line.strip()
    curl.assert_valid(command)


def test_cli_output_includes_insecure(ctx, cli, curl):
    api = ctx.openapi.apps.failure()
    result = cli.run_and_assert(api.schema_url, "--tls-verify=false", exit_code=ExitCode.TESTS_FAILED)
    lines = result.stdout.splitlines()
    line = f"    curl -X GET --insecure {api.base_url}/api/failure"
    assert line in lines
    command = line.strip()
    curl.assert_valid(command)


def _call_and_validate(case, base_url):
    case.call_and_validate(base_url=base_url)


def _call_then_validate(case, base_url):
    response = case.call(base_url=base_url)
    case.validate_response(response, transport_kwargs={"base_url": base_url})


def _send_then_validate(case, base_url):
    response = requests.get(f"{base_url}{case.formatted_path}")
    case.validate_response(response)


def _send_then_validate_with_base_url(case, base_url):
    response = requests.get(f"{base_url}{case.formatted_path}")
    case.validate_response(response, transport_kwargs={"base_url": base_url})


@pytest.mark.parametrize(
    "validate", [_call_and_validate, _call_then_validate, _send_then_validate, _send_then_validate_with_base_url]
)
def test_reproduce_with_overridden_base_url(ctx, tmp_path, validate):
    api = ctx.openapi.apps.failure()
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(api.spec))
    schema = schemathesis.openapi.from_path(path)
    case = schema["/api/failure"]["GET"].Case()
    with pytest.raises(FailureGroup) as exc_info:
        validate(case, api.base_url)
    assert exc_info.value.message == (
        "Schemathesis found 1 distinct failure\n\n- ST101 Server error\n\n[500] Internal Server Error:\n\n"
        f"    `500: Internal Server Error`\n\nReproduce with:\n\n    curl -X GET {api.base_url}/api/failure\n\n"
    )


@pytest.mark.parametrize("in_process", [False, True], ids=["network", "wsgi"])
def test_reproduce_validated_response_after_another_call(ctx, in_process):
    api = ctx.openapi.apps.failure()
    case = schemathesis.openapi.from_url(api.schema_url)["/api/failure"]["GET"].Case(query={"page": "1", "size": "5"})
    session = requests.Session()
    session.params = {"tenant": "a"}
    kwargs = {"session": session, "app": api.wsgi_app} if in_process else {"session": session}
    params, cookies = {"page": "2"}, {"lang": "en"}
    response = case.call(params=params, cookies=cookies, **kwargs)
    params["page"] = cookies["lang"] = "changed"
    case.call(params={"page": "3"}, cookies={"lang": "de"}, **kwargs)
    with pytest.raises(FailureGroup) as exc_info:
        case.validate_response(response)
    insecure = " --insecure" if in_process else ""
    assert exc_info.value.message == (
        "Schemathesis found 1 distinct failure\n\n- ST101 Server error\n\n[500] Internal Server Error:\n\n"
        "    `500: Internal Server Error`\n\nReproduce with:\n\n"
        f"    curl -X GET -H 'Cookie: lang=en'{insecure} '{api.base_url}/api/failure?tenant=a&page=2&size=5'\n\n"
    )


@pytest.mark.parametrize("validate", [_call_then_validate, _send_then_validate])
def test_reproduce_after_same_host_redirect(ctx, app_runner, validate):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                    "responses": {"500": {"description": "Error"}},
                }
            }
        },
        servers=[{"url": "/v1"}],
    )

    @app.route("/v1/items/<int:item_id>")
    def item(item_id):
        return redirect(f"/v1/items/{item_id}/")

    @app.route("/v1/items/<int:item_id>/")
    def item_with_slash(item_id):
        raise InternalServerError

    base_url = app_runner.openapi_url(app, path="/v1")
    schema = schemathesis.openapi.from_dict(app.config["spec"])
    case = schema["/items/{item_id}"]["GET"].Case(path_parameters={"item_id": 42})
    with pytest.raises(FailureGroup) as exc_info:
        validate(case, base_url)
    assert exc_info.value.message == (
        "Schemathesis found 1 distinct failure\n\n- ST101 Server error\n\n[500] Internal Server Error:\n\n"
        f"    `500: Internal Server Error`\n\nReproduce with:\n\n    curl -X GET {base_url}/items/42\n\n"
    )


def test_reproduce_when_validated_response_has_no_request_url(ctx, response_factory):
    operation = ctx.openapi.load_operation("GET /items")
    case = operation.Case()
    response = response_factory.requests(status_code=500, content=b"Error", content_type="text/plain", method="GET")
    response.request.url = None

    with pytest.raises(FailureGroup) as exc_info:
        case.validate_response(response)
    assert (
        exc_info.value.message.rstrip().splitlines()[-1]
        == "    curl -X GET -H 'Content-Type: text/plain' http://localhost/items"
    )


@pytest.mark.hypothesis_nested
def test_curl_command_validity(curl, loose_schema):
    @run_given(case=loose_schema["/test/{key}"]["POST"].as_strategy(), max_examples=30)
    def test(case):
        command = case.as_curl_command()
        curl.assert_valid(command)


@pytest.mark.parametrize(
    ("shell_type", "case_kwargs", "expected_command"),
    [
        pytest.param(
            ShellType.BASH,
            {"headers": {"X-Test": "value\x1f"}},
            "curl -X GET -H $'X-Test: value\\x1f' http://localhost/users",
            id="bash-header-control-char",
        ),
        # Fish interprets hex escapes only outside quotes.
        pytest.param(
            ShellType.FISH,
            {"headers": {"X-Test": "value\x1f"}},
            "curl -X GET -H 'X-Test: value'\\x1f http://localhost/users",
            id="fish-header-control-char",
        ),
        # Fish reads a backslash inside single quotes as an escape.
        pytest.param(
            ShellType.FISH,
            {"body": r"C:\temp", "media_type": "text/plain"},
            r"curl -X GET -H 'Content-Type: text/plain' -d 'C:\\temp' http://localhost/users",
            id="fish-printable-body-backslash",
        ),
        pytest.param(
            ShellType.BASH,
            {"body": "test\x00data", "media_type": "text/plain"},
            "curl -X GET -H 'Content-Type: text/plain' -d $'test\\x00data' http://localhost/users",
            id="bash-body-null-byte",
        ),
        pytest.param(
            ShellType.BASH,
            {"body": "line1\nline2\ttab", "media_type": "text/plain"},
            "curl -X GET -H 'Content-Type: text/plain' -d $'line1\\nline2\\ttab' http://localhost/users",
            id="bash-body-tab-newline",
        ),
        pytest.param(
            ShellType.ZSH,
            {"headers": {"X-Test": "value\x1f"}},
            "curl -X GET -H $'X-Test: value\\x1f' http://localhost/users",
            id="zsh-header-control-char",
        ),
        pytest.param(
            None,
            {"headers": {"X-Test": "normal value"}},
            "curl -X GET -H 'X-Test: normal value' http://localhost/users",
            id="printable-header",
        ),
    ],
)
def test_shell_aware_escaping(curl, monkeypatch, shell_type, case_kwargs, expected_command):
    if shell_type is not None:
        monkeypatch.setenv("SHELL", f"/bin/{shell_type.value}")

    case = schema["/users"]["GET"].Case(**case_kwargs)
    command = case.as_curl_command()

    assert command == expected_command
    curl.assert_valid(command)


@pytest.mark.parametrize(
    "shell_type",
    [ShellType.BASH, ShellType.ZSH, ShellType.FISH, ShellType.UNKNOWN],
    ids=["bash", "zsh", "fish", "unknown"],
)
def test_truncated_printable_body_is_quoted(monkeypatch, shell_type):
    # Unquoted, the truncation marker's `<` would be read as a shell redirect
    monkeypatch.setenv("SHELL", f"/bin/{shell_type.value}")
    body = "a" * (MAX_SHELL_SCAN_BYTES + 1)
    case = schema["/users"]["GET"].Case(body=body, media_type="text/plain")
    command = case.as_curl_command()
    quoted_body = f"'{'a' * MAX_SHELL_SCAN_BYTES} <...truncated, {MAX_SHELL_SCAN_BYTES + 1} bytes total>'"
    expected_command = (
        f"curl -X GET -H 'Content-Type: text/plain' -d {quoted_body} http://localhost/users"
        "\n\n⚠️  Request body was truncated for shell display."
    )
    assert command == expected_command


TRUNCATED_BACKSLASHES = "\\" * (MAX_SHELL_SCAN_BYTES + 1)


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("a\\\\b", "a\\\\b"),
        ("it\\'s", "it\\'s"),
        (
            TRUNCATED_BACKSLASHES,
            f"{TRUNCATED_BACKSLASHES[:MAX_SHELL_SCAN_BYTES]} <...truncated, {MAX_SHELL_SCAN_BYTES + 1} bytes total>",
        ),
    ],
    ids=["double-backslash", "backslash-before-quote", "truncated"],
)
def test_printable_body_round_trips_through_shell(monkeypatch, shell, body, expected):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    command = schema["/users"]["GET"].Case(body=body, media_type="text/plain").as_curl_command()
    argument = command.split("\n\n")[0].split(" -d ", 1)[1].removesuffix(" http://localhost/users")
    # Read from stdin: an escaped truncated body exceeds the size limit of a single command-line argument
    printed = subprocess.run([executable], input=f"printf %s {argument}".encode(), capture_output=True, check=False)
    assert printed.stderr == b""
    assert printed.stdout.decode() == expected


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
@pytest.mark.parametrize(
    "method", ["GET'", "GET`ID`", "GET|ID", "GET&ID"], ids=["quote", "backtick", "pipe", "ampersand"]
)
def test_method_round_trips_through_shell(ctx, monkeypatch, shell, method):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    operation = ctx.openapi.load_schema(
        {"/users": {"additionalOperations": {method: {"responses": {"200": {"description": "OK"}}}}}}, version="3.2.0"
    )["/users"][method]
    # An unbalanced quote in the method would turn the header value into shell code
    command = operation.Case(headers={"X-Trace": "a;echo injected;#"}).as_curl_command()
    arguments = command.removeprefix("curl ")
    printed = subprocess.run(
        [executable, "-c", f"printf '%s\\n' {arguments}"], capture_output=True, text=True, check=False
    )
    assert printed.stderr == ""
    assert printed.stdout.splitlines() == ["-X", method, "-H", "X-Trace: a;echo injected;#", "http://localhost/users"]


def test_multipart_with_array_of_bytes_body(ctx, curl):
    multipart_schema = schemathesis.openapi.from_dict(
        {
            "openapi": "3.0.0",
            "info": {"title": "Test", "version": "1.0"},
            "paths": {
                "/upload": {
                    "post": {
                        "requestBody": ctx.openapi.request_body(
                            {
                                "type": "object",
                                "properties": {
                                    "files": {
                                        "type": "array",
                                        "items": {"type": "string", "format": "binary"},
                                    }
                                },
                                "required": ["files"],
                            },
                            media_type="multipart/form-data",
                        ),
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    )
    multipart_schema.config.update(base_url="http://127.0.0.1")
    operation = multipart_schema["/upload"]["POST"]
    meta = CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=GenerationMode.POSITIVE),
        components={ParameterLocation.BODY: ComponentInfo(mode=GenerationMode.POSITIVE)},
        phase=PhaseInfo(
            name=TestPhase.FUZZING,
            data=FuzzingPhaseData(
                description="",
                parameter=None,
                parameter_location=None,
                location=None,
            ),
        ),
    )
    meta.mark_dirty(ParameterLocation.BODY)
    case = operation.Case(
        body={"files": [b"\x89PNG\r\n\x1a\n", b"\x89PNG\r\n\x1a\n"]},
        media_type="multipart/form-data",
        _meta=meta,
    )
    command = case.as_curl_command()
    curl.assert_valid(command)


RAW_MULTIPART_PATHS = {
    "/upload": {
        "post": {
            "requestBody": {"content": {"multipart/form-data": {"schema": {"type": "object"}}}},
            "responses": {"200": {"description": "OK"}},
        }
    }
}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            b'--abc\r\nContent-Disposition: form-data; name="a"\r\n\r\nb\r\n--abc--\r\n',
            "curl -X POST -H 'Content-Type: multipart/mixed; boundary=358a4fc91df79a930693beca09e4057c' "
            '-d $\'--358a4fc91df79a930693beca09e4057c\\r\\nContent-Disposition: form-data; name="a"\\r\\n\\r\\nb\\r\\n'
            "--358a4fc91df79a930693beca09e4057c--\\r\\n' http://localhost/upload",
        ),
        (b"--\r\n", "curl -X POST -H 'Content-Type: multipart/mixed' -d $'--\\r\\n' http://localhost/upload"),
    ],
    ids=["header-without-boundary", "no-boundary-in-body"],
)
def test_raw_multipart_bytes_body_boundary(ctx, monkeypatch, body, expected):
    monkeypatch.setenv("SHELL", "/bin/bash")
    schema = ctx.openapi.load_schema(RAW_MULTIPART_PATHS)
    case = schema["/upload"]["POST"].Case(
        body=body, media_type="multipart/form-data", headers={"Content-Type": "multipart/mixed"}
    )
    assert case.as_curl_command() == expected


MULTIPART_PATHS = {
    "/upload": {
        "post": {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {"file": {"type": "string", "format": "binary"}},
                            "required": ["file"],
                        }
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        }
    },
    "/raw": {
        "post": {
            "requestBody": {
                "required": True,
                "content": {"multipart/form-data": {"schema": {"type": "string"}}},
            },
            "responses": {"200": {"description": "OK"}},
        }
    },
}
HEADER_BOUNDARY = re.compile(r"Content-Type: multipart/form-data; boundary=([^']+)'")
BODY_BOUNDARY = re.compile(r"-d \$'--([^\\]+)\\r")


@pytest.fixture
def multipart_schema(ctx):
    app = ctx.openapi.make_flask_app(MULTIPART_PATHS)

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify({"success": True})

    @app.route("/raw", methods=["POST"])
    def raw():
        return jsonify({"success": True})

    return ctx.openapi.load_app_schema(app)


@pytest.mark.parametrize(
    ("path", "body"),
    [("/upload", {"file": b"00"}), ("/raw", "00")],
    ids=["dict-body", "non-dict-body"],
)
def test_multipart_boundary_matches_between_header_and_body(multipart_schema, monkeypatch, path, body):
    monkeypatch.setenv("SHELL", "/bin/bash")
    case = multipart_schema[path]["POST"].Case(body=body, media_type="multipart/form-data")
    response = case.call()
    command = case.as_curl_command(headers=dict(response.request.headers))
    assert HEADER_BOUNDARY.search(command)[1] == BODY_BOUNDARY.search(command)[1]


@pytest.mark.parametrize(
    ("path", "body"),
    [("/upload", {"file": b"00"}), ("/raw", "00")],
    ids=["dict-body", "non-dict-body"],
)
def test_multipart_curl_command_is_stable(multipart_schema, path, body):
    case = multipart_schema[path]["POST"].Case(body=body, media_type="multipart/form-data")
    assert case.as_curl_command() == case.as_curl_command()


def test_empty_multipart_curl_body_keeps_closing_delimiter(multipart_schema, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/bash")
    case = multipart_schema["/upload"]["POST"].Case(body={}, media_type="multipart/form-data")
    command = case.as_curl_command()
    boundary = HEADER_BOUNDARY.search(command)[1]
    assert f"-d $'--{boundary}--\\r\\n'" in command, command


def test_head_request_reproduced_with_head_option(ctx, app_runner, curl):
    operation = ctx.openapi.load_operation("HEAD /users")
    app = make_permissive_flask_app(operation.schema.raw_schema)
    command = operation.Case().as_curl_command(base_url=app_runner.openapi_url(app, path=""))
    assert curl.run(command).ret == 0
    assert command.startswith("curl -I ")


@pytest.mark.parametrize(
    ("name", "media_type", "body", "expected"),
    [
        ("User-Agent", "text/plain", "a", "a"),
        ("Accept", "text/plain", "a", "a"),
        ("Content-Type", "text/plain", "a", "a"),
        ("Content-Type", "application/json", {"a": 1}, '{"a": 1}'),
        ("Content-Type", "application/x-www-form-urlencoded", {"a": 1}, "a=1"),
    ],
)
def test_command_leaves_out_headers_that_curl_adds(ctx, app_runner, curl, name, media_type, body, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "parameters": [ctx.openapi.parameter("header", name, {"type": "string"})],
                    "requestBody": {"required": True, "content": {media_type: {"schema": {}}}},
                }
            }
        }
    )
    received = []

    @app.route("/items", methods=["POST"])
    def items():
        received.append((name in request.headers, request.get_data(as_text=True)))
        return ""

    operation = schemathesis.openapi.from_url(app_runner.openapi_url(app))["/items"]["POST"]
    case = next(
        case
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if case.meta.phase.data.scenario == CoverageScenario.MISSING_PARAMETER
        and case.meta.phase.data.parameter == name
    )
    case.body, case.media_type = body, media_type
    command = case.as_curl_command()
    assert curl.run(command).ret == 0
    assert received[-1] == (False, expected), command
