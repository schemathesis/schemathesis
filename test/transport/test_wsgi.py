from __future__ import annotations

import hashlib
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from unittest.mock import ANY

import pytest
import requests
from flask import Flask, Response, abort, got_request_exception, jsonify, request
from requests.auth import HTTPBasicAuth
from werkzeug import Client
from werkzeug.datastructures import Authorization
from werkzeug.exceptions import HTTPException

import schemathesis
from schemathesis.core import NOT_SET
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import to_wire_string
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import negated_parameters
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import run_given


def test_plain_wsgi_app_exception_reaches_the_caller(ctx):
    def app(environ, start_response):
        raise ValueError("something broke")

    operation = ctx.openapi.load_operation("GET /api/crash")
    with pytest.raises(ValueError, match="something broke"):
        operation.Case().call(app=app)


PLAIN_WSGI_APP_WITHOUT_MODULE = """
import json
import sys

sys.modules[sys.argv[1]] = None
import schemathesis

SCHEMA = {"openapi": "3.0.2", "info": {"title": "Test", "version": "1"}, "paths": {"/users": {"get": {}}}}


def app(environ, start_response):
    if environ["PATH_INFO"] == "/openapi.json":
        start_response("200 OK", [("Content-Type", "application/json")])
        return [json.dumps(SCHEMA).encode()]
    if environ["PATH_INFO"] == "/users":
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"Alice"]
    start_response("400 Bad Request", [])
    return [b""]


schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
print(schema["/users"]["GET"].Case().call().text)
try:
    schemathesis.openapi.from_wsgi("/unknown.json", app)
except schemathesis.errors.LoaderError as exc:
    print(exc)
"""


@pytest.mark.parametrize("module", ["flask", "django"])
def test_plain_wsgi_app_without_web_framework_installed(module):
    result = subprocess.run(
        [sys.executable, "-c", PLAIN_WSGI_APP_WITHOUT_MODULE, module], capture_output=True, text=True
    )
    assert result.stdout.splitlines() == [
        "Alice",
        "Failed to load schema due to client error (HTTP 400 Bad Request)",
    ], result.stderr


@pytest.mark.hypothesis_nested
def test_wsgi_reraises_server_exception(ctx):
    app = Flask(__name__)

    @app.route("/api/crash", methods=["GET"])
    def crash():
        raise ValueError("something broke")

    operation = ctx.openapi.load_operation("GET /api/crash")
    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=1)
    def test(case):
        with pytest.raises(ValueError, match="something broke"):
            case.call(app=app)


def test_wsgi_server_exception_keeps_its_own_notes(ctx):
    app = Flask(__name__)

    @app.route("/api/crash", methods=["GET"])
    def crash():
        error = ValueError("something broke")
        error.add_note("Raised by the app")
        raise error

    schema = ctx.openapi.load_schema({"/api/crash": {"get": {}}})
    with pytest.raises(ValueError, match="something broke") as exc_info:
        schema["/api/crash"]["GET"].Case().call(app=app)
    assert exc_info.value.__notes__ == [
        "Raised by the app",
        "\nReproduce with:\n\n    curl -X GET http://localhost/api/crash",
    ]


def test_wsgi_response_decodes_declared_charset(ctx):
    app = Flask(__name__)

    @app.route("/api/text", methods=["GET"])
    def text():
        return Response("café".encode("latin-1"), content_type="text/plain; charset=latin-1")

    operation = ctx.openapi.load_operation("GET /api/text")
    response = operation.Case().call(app=app)

    assert (response.message, response.encoding, response.text) == ("OK", "latin-1", "café")


def test_wsgi_returns_response_for_handled_http_exception(ctx):
    # Some extensions emit the exception signal even for errors they already turned into a response
    app = Flask(__name__)

    @app.route("/api/users", methods=["GET"])
    def users():
        abort(404, "No such user")

    @app.errorhandler(HTTPException)
    def handle_http_exception(error):
        got_request_exception.send(app, exception=error)
        return jsonify({"message": error.description}), error.code

    operation = ctx.openapi.load_operation("GET /api/users", {"responses": {"404": {"description": "Missing"}}})
    response = operation.Case().call(app=app)

    assert (response.status_code, response.json()) == (404, {"message": "No such user"})


@pytest.mark.parametrize("own_error", [None, ValueError("own")], ids=["plain-500", "crash"])
def test_wsgi_crash_of_concurrent_request_is_not_reported(ctx, own_error):
    app = Flask(__name__)
    other_error = KeyError("other")
    handled = threading.Event()
    other_crashed = threading.Event()

    @app.route("/api/slow", methods=["GET"])
    def slow():
        if own_error is not None:
            raise own_error
        return jsonify({"error": "database is down"}), 500

    @app.route("/api/crash", methods=["GET"])
    def crash():
        raise other_error

    @app.teardown_request
    def stay_in_flight(_):
        if request.path == "/api/slow":
            handled.set()
            other_crashed.wait(timeout=30)

    schema = ctx.openapi.load_schema({"/api/slow": {"get": {}}, "/api/crash": {"get": {}}})
    schema.raise_app_exceptions = False
    with ThreadPoolExecutor(max_workers=1) as executor:
        slow_call = executor.submit(schema["/api/slow"]["GET"].Case().call, app=app)
        assert handled.wait(timeout=30)
        crash_response = schema["/api/crash"]["GET"].Case().call(app=app)
        other_crashed.set()
        slow_response = slow_call.result(timeout=30)

    assert (slow_response.status_code, slow_response.app_exception) == (500, own_error)
    assert (crash_response.status_code, crash_response.app_exception) == (500, other_error)


def test_wsgi_crash_of_nested_request_is_not_reported(ctx):
    app = Flask(__name__)

    @app.route("/api/crash", methods=["GET"])
    def crash():
        raise ValueError("something broke")

    @app.route("/api/status", methods=["GET"])
    def status():
        return jsonify({"crash": app.test_client().get("/api/crash").status_code})

    operation = ctx.openapi.load_operation("GET /api/status")
    response = operation.Case().call(app=app)

    assert (response.status_code, response.json()) == (200, {"crash": 500})


@pytest.mark.hypothesis_nested
def test_cookies(ctx):
    app = Flask(__name__)

    @app.route("/cookies", methods=["GET"])
    def cookies():
        return jsonify(request.cookies)

    operation = ctx.openapi.load_operation(
        "GET /cookies",
        {
            "parameters": [ctx.openapi.parameter("cookie", "token", {"type": "string", "enum": ["test"]})],
        },
    )

    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=3)
    def test(case):
        response = case.call(app=app)
        assert response.status_code == 200
        assert response.json() == {"token": "test"}


@pytest.mark.parametrize("method", ["call", "call_and_validate"])
@pytest.mark.parametrize("make_client", [Client, Flask.test_client], ids=["werkzeug", "flask"])
def test_wsgi_client_keeps_cookies_between_calls(ctx, make_client, method):
    app = ctx.openapi.make_flask_app({"/visits": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/visits")
    def visits():
        count = int(request.cookies.get("visits", 0)) + 1
        response = jsonify(count)
        response.set_cookie("visits", str(count))
        return response

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/visits"]["GET"]
    client = make_client(app)

    assert [getattr(operation.Case(), method)(session=client).json() for _ in range(2)] == [1, 2]


@pytest.mark.parametrize(
    "arguments",
    [
        {"base_url": "http://localhost:81"},
        {"base_url": "http://127.0.0.1"},
        {"base_url": "http://api.Example.com:8080"},
        {"base_url": "http://[::1]"},
        {"base_url": "http://my_service"},
        {"base_url": "http://127.0.0.1", "headers": {"host": "api.example.com:8080"}},
    ],
    ids=["port", "ip-address", "domain", "ipv6-address", "underscore", "host-header"],
)
@pytest.mark.parametrize(
    "make_session",
    [lambda app: None, Flask.test_client, lambda app: requests.Session()],
    ids=["default", "flask", "requests"],
)
def test_cookies_reach_the_app_on_any_host(ctx, make_session, arguments):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/me")
    def me():
        return jsonify(request.cookies)

    case = schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"].Case(cookies={"theme": "dark"})
    response = case.call(session=make_session(app), cookies={"login": "passed"}, **arguments)

    assert response.json() == {"theme": "dark", "login": "passed"}


def _client_with_cookie(app, name, value):
    client = Client(app)
    client.set_cookie(name, value)
    return client


def _session_with_cookie(app, name, value):
    session = requests.Session()
    session.cookies.set(name, value)
    return session


@pytest.mark.parametrize(
    ("connect", "received"),
    [(_client_with_cookie, "\u0141\u00f3d\u017a"), (_session_with_cookie, "%C5%81%C3%B3d%C5%BA")],
    ids=["wsgi-client", "network-session"],
)
def test_non_latin_cookies_of_session_are_reported_percent_encoded(ctx, connect, received):
    app = ctx.openapi.make_flask_app({"/cookies": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/cookies")
    def cookies():
        return jsonify(request.cookies)

    session = connect(app, "city", "\u0141\u00f3d\u017a")

    response = schemathesis.openapi.from_wsgi("/openapi.json", app)["/cookies"]["GET"].Case().call(session=session)

    assert response.json() == {"city": received}
    assert response.request.headers["Cookie"] == "city=%C5%81%C3%B3d%C5%BA"


def test_cookies_set_for_call_with_malformed_host_header(ctx):
    def app(environ, start_response):
        start_response("204 NO CONTENT", [])
        return []

    case = ctx.openapi.load_operation("GET /me").Case(cookies={"theme": "dark"})

    assert case.call(app=app, headers={"Host": "a..b"}).status_code == 204


def test_wsgi_client_keeps_no_cookies_set_for_call_to_non_ascii_host(ctx):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    client = app.test_client()
    case = schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"].Case(cookies={"theme": "dark"})

    case.call(base_url="http://b\u00fccher.example", session=client)

    assert client.get_cookie("theme", domain="xn--bcher-kva.example") is None


HOSTS = pytest.mark.parametrize("host", ["localhost", "api.example.com"])


def _login_app(ctx, respond, host):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    app.add_url_rule("/me", view_func=respond)
    # Errors reach the client instead of becoming a 500 response.
    app.testing = True
    client = app.test_client()
    # 2100-01-01
    expiry = {"max_age": 60, "expires": 4102444800}
    client.set_cookie(
        "login", "valid", domain=host, origin_only=False, secure=True, httponly=True, samesite="Lax", **expiry
    )
    return client, schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"].Case()


def _respond_with_cookie(**kwargs):
    response = jsonify({})
    response.set_cookie("login", **kwargs)
    return response


@HOSTS
@pytest.mark.parametrize("crashes", [False, True], ids=["success", "crash"])
def test_wsgi_client_stays_logged_in_after_call_with_other_cookies(ctx, crashes, host):
    sent = []

    def respond():
        sent.append(request.cookies.to_dict())
        if crashes:
            raise ValueError("something broke")
        return jsonify({})

    client, case = _login_app(ctx, respond, host)
    login = client.get_cookie("login", domain=host)
    cookies = {"login": "other", "theme": "dark"}

    with pytest.raises(ValueError, match="something broke") if crashes else nullcontext():
        case.call(base_url=f"http://{host}", session=client, cookies=cookies)

    assert (sent, client.get_cookie("login", domain=host)) == ([cookies], login)
    assert client.get_cookie("theme", domain=host) is None


@HOSTS
@pytest.mark.parametrize(
    ("response_cookie", "expected"),
    [({"value": "renewed"}, {"login": "renewed"}), ({"value": "other"}, {"login": "other"}), ({"max_age": 0}, {})],
    ids=["new-login", "same-value", "logout"],
)
def test_wsgi_client_keeps_login_changes_made_by_app(ctx, response_cookie, expected, host):
    sent = []

    def respond():
        sent.append(request.cookies.to_dict())
        return _respond_with_cookie(**response_cookie)

    client, case = _login_app(ctx, respond, host)
    case.call(base_url=f"http://{host}", session=client, cookies={"login": "other"})
    case.call(base_url=f"http://{host}", session=client)

    assert sent == [{"login": "other"}, expected]


@pytest.mark.hypothesis_nested
@HOSTS
@pytest.mark.parametrize(
    ("mode", "is_login_sent"),
    [(GenerationMode.POSITIVE, True), (GenerationMode.NEGATIVE, False)],
    ids=["valid", "invalid"],
)
def test_wsgi_client_login_replaces_only_valid_generated_one(ctx, mode, is_login_sent, host):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [ctx.openapi.parameter("cookie", "login", {"type": "string", "pattern": "^good"})],
                    "security": [{"login": []}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        components={"securitySchemes": {"login": {"type": "apiKey", "in": "cookie", "name": "login"}}},
    )
    sent = set()

    @app.route("/me")
    def me():
        sent.add(request.cookies.get("login") == "valid")
        return jsonify({})

    client = app.test_client()
    client.set_cookie("login", "valid", domain=host)

    for case in collect_cases(schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"], mode):
        if mode == GenerationMode.POSITIVE or ("login", ParameterLocation.COOKIE) in negated_parameters(case.meta):
            case.call(base_url=f"http://{host}", session=client)

    assert sent == {is_login_sent}


def sign_request(request):
    request.headers["X-Signature"] = f"{request.method} {request.url}"
    return request


@pytest.mark.parametrize("base_url", [None, "http://api.example.com/v1"], ids=["default-host", "base-url"])
def test_session_auth_reaches_the_app(ctx, base_url):
    app = Flask(__name__)

    @app.route("/v1/items", methods=["POST"])
    @app.route("/items", methods=["POST"])
    def items():
        return jsonify(
            {
                "signature": request.headers.get("X-Signature"),
                "body": request.get_json(),
            }
        )

    operation = ctx.openapi.load_operation(
        "POST /items",
        {
            "requestBody": ctx.openapi.request_body({"type": "object"}, required=None),
        },
    )
    session = requests.Session()
    session.auth = sign_request
    response = operation.Case(body={"id": 1}).call(app=app, session=session, base_url=base_url)
    url = f"{base_url or 'http://localhost'}/items"
    assert response.json() == {"signature": f"POST {url}", "body": {"id": 1}}


@pytest.mark.parametrize("auth", [("user", "pass"), HTTPBasicAuth("user", "pass")], ids=["pair", "object"])
def test_auth_passed_to_call_replaces_session_one(ctx, auth):
    app = Flask(__name__)

    @app.route("/me")
    def me():
        return jsonify([request.headers.get("Authorization"), request.headers.get("X-Signature")])

    session = requests.Session()
    session.auth = sign_request

    response = ctx.openapi.load_operation("GET /me").Case().call(app=app, session=session, auth=auth)

    expected = ["Basic dXNlcjpwYXNz", None]
    assert response.json() == expected
    assert [response.request.headers.get(name) for name in ("Authorization", "X-Signature")] == expected


def test_werkzeug_auth_passed_to_call_replaces_session_one(ctx):
    app = Flask(__name__)

    @app.route("/me")
    def me():
        return jsonify([request.headers.get("Authorization"), request.headers.get("X-Signature")])

    session = requests.Session()
    session.auth = sign_request
    auth = Authorization("basic", {"username": "user", "password": "pass"})

    response = ctx.openapi.load_operation("GET /me").Case().call(app=app, session=session, auth=auth)

    assert response.json() == ["Basic dXNlcjpwYXNz", None]


def add_token(request):
    # A new token for each call, a signature of everything else, and a change to every part of the request.
    body = request.body.encode() if isinstance(request.body, str) else request.body or b""
    request.headers["X-Token"] = uuid.uuid4().hex
    request.headers["X-Signature"] = hashlib.sha256(body).hexdigest() + request.headers["X-Id"] + request.url
    request.prepare_url(request.url, {"key": "1"})
    request.body = body + b" "
    return request


@pytest.mark.parametrize("auth_source", ["session", "case", "call"])
@pytest.mark.parametrize(
    ("media_type", "body"),
    [
        ("application/json", {"id": "1"}),
        ("application/x-www-form-urlencoded", {"id": "1"}),
        ("multipart/form-data", {"id": "1"}),
        ("application/json", NOT_SET),
    ],
    ids=["json", "form", "multipart", "absent"],
)
def test_auth_reads_and_changes_the_whole_request(ctx, media_type, body, auth_source):
    app = Flask(__name__)
    received = {}

    @app.route("/items", methods=["POST"])
    def items():
        received.update(
            body=request.get_data(),
            url=request.url,
            content_type=request.content_type,
            token=request.headers["X-Token"],
            signature=request.headers["X-Signature"],
        )
        return jsonify({})

    operation = ctx.openapi.load_operation(
        "POST /items", {"requestBody": {"content": {media_type: {"schema": {"type": "object"}}}}}
    )
    case = operation.Case(body=body, media_type=media_type, query={"q": "a b"}, headers={"X-Id": "7"})
    session = requests.Session()
    arguments = {}
    if auth_source == "session":
        session.auth = add_token
    elif auth_source == "case":
        case._auth = add_token
    else:
        arguments["auth"] = add_token
    sent = case.call(app=app, session=session, **arguments).request
    assert received["body"].endswith(b" ")
    assert received["url"] == "http://localhost/items?q=a+b&key=1"
    signature = hashlib.sha256(received["body"][:-1]).hexdigest() + "7http://localhost/items?q=a+b"
    assert received["signature"] == signature
    assert received == {
        "body": sent.body,
        "url": sent.url,
        "content_type": sent.headers.get("Content-Type"),
        "token": sent.headers["X-Token"],
        "signature": sent.headers["X-Signature"],
    }


@pytest.mark.hypothesis_nested
def test_form_data(ctx):
    api = ctx.openapi.apps.multipart()
    schema = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)
    strategy = schema["/api/multipart"]["POST"].as_strategy()

    @run_given(case=strategy, max_examples=3)
    def test(case):
        response = case.call()
        assert response.status_code == 200
        assert response.json() == {key: to_wire_string(value) for key, value in case.body.items()}


@pytest.mark.hypothesis_nested
def test_binary_body(ctx):
    api = ctx.openapi.apps.upload_file()
    operation = ctx.openapi.load_operation(
        "POST /api/upload_file",
        {
            "requestBody": ctx.openapi.request_body(
                {"format": "binary", "type": "string"}, media_type="application/octet-stream", required=None
            ),
        },
    )
    strategy = operation.as_strategy()

    @run_given(case=strategy, max_examples=3)
    def test(case):
        response = case.call(app=api.wsgi_app)
        assert response.status_code == 200
        assert response.json() == {"size": ANY}
