import json
import time
from contextlib import nullcontext
from typing import Annotated

import pytest
import requests
from fastapi import FastAPI, Header, HTTPException, Security, status
from fastapi.security import APIKeyHeader, APIKeyQuery, HTTPAuthorizationCredentials, HTTPBearer
from flask import jsonify, redirect, request
from hypothesis import Phase, given, settings
from hypothesis import strategies as st

import schemathesis
from schemathesis.auths import AuthStorage, GeneratedCredential, apply_configured_auth
from schemathesis.config._auth import AuthConfig, WFCAuthConfig
from schemathesis.core.failures import AuthScenario, FailureGroup, IgnoredAuth
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transport import Response
from schemathesis.engine import Status
from schemathesis.engine.events import ScenarioFinished
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import negated_parameters
from schemathesis.python.asgi import ASGIClient
from schemathesis.schemas import BaseSchema
from schemathesis.specs.openapi._auth_retry import build_retry_transport_kwargs, remove_auth
from schemathesis.specs.openapi.adapter.security import SecurityParameter
from schemathesis.specs.openapi.checks import AuthKind, _request_auth_kind, ignored_auth
from schemathesis.wfc.escalation import restore_identity_assignments
from schemathesis.wfc.integration import register_wfc_auth
from test.apps.catalog.openapi import basic
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import EventStream, check_context, run_given


def api_key(name, location):
    return SecurityParameter(
        name=name,
        location=ParameterLocation(location),
        scheme_type="apiKey",
        definition={"name": name, "in": location},
    )


def run(schema, **config):
    if not isinstance(schema, BaseSchema):
        schema = schemathesis.openapi.from_url(schema)
    stream = EventStream(
        schema,
        phases=[PhaseName.FUZZING],
        checks=[ignored_auth],
        **config,
    ).execute()
    return stream.find(ScenarioFinished)


@pytest.mark.parametrize("with_generated", [True, False])
def test_auth_is_not_checked(ctx, with_generated):
    api = ctx.openapi.apps.ignored_auth()
    kwargs = {}
    if not with_generated:
        kwargs["with_security_parameters"] = False
    # The endpoint declares auth but does not check it
    event = run(api.schema_url, **kwargs)
    recorder = event.recorder
    case = list(recorder.cases.values())[-1].value
    check = recorder.checks[case.id][-1]
    assert check.status == Status.FAILURE
    assert check.name == "ignored_auth"
    headers = recorder.cases[case.id].value.headers or {}
    response = recorder.interactions[case.id].response
    if with_generated:
        assert "Authorization" in headers
        assert response.json() == {"has_auth": True}
    else:
        assert "Authorization" not in headers
        assert response.json() == {"has_auth": False}


def test_auth_is_checked(ctx):
    api = ctx.openapi.apps.basic()
    event = run(api.schema_url, headers={"Authorization": "Basic dGVzdDp0ZXN0"})
    assert event.status == Status.SUCCESS


def test_no_failure(ctx):
    api = ctx.openapi.apps.success()
    event = run(api.schema_url)
    assert event.status == Status.SUCCESS


def _https_api_stalling_without_auth(ctx, app_runner, *, stall):
    # Untrusted certificate: only unverified clients connect. Requests without auth stall, so only the
    # check's unauthenticated retries are slow.
    app = ctx.openapi.make_flask_app(
        {"/api/ignored_auth": {"get": {"security": [{"basicAuth": []}]}}},
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )
    received = []

    @app.route("/api/ignored_auth")
    def endpoint():
        received.append("Authorization" in request.headers)
        if "Authorization" not in request.headers:
            time.sleep(stall)
        return jsonify({"has_auth": "Authorization" in request.headers})

    port = app_runner.run_https_flask_app(app)
    return schemathesis.openapi.from_url(f"https://127.0.0.1:{port}/openapi.json", verify=False), received


@pytest.mark.parametrize(
    ("stall", "request_timeout", "expected"),
    [(1, 30, Status.FAILURE), (5, 3, Status.ERROR)],
    ids=["retry-completes", "retry-times-out"],
)
def test_keep_tls_verification(ctx, app_runner, stall, request_timeout, expected):
    # See GH-2613: the check's unauthenticated retries keep `verify` and `timeout`.
    schema, received = _https_api_stalling_without_auth(ctx, app_runner, stall=stall)
    event = run(
        schema,
        max_examples=1,
        request_timeout=request_timeout,
        tls_verify=False,
        headers={"Authorization": "Basic dGVzdDp0ZXN0"},
    )
    assert event.status == expected
    assert False in received


def test_keep_tls_verification_in_call_and_validate(ctx, app_runner):
    schema, received = _https_api_stalling_without_auth(ctx, app_runner, stall=5)

    @run_given(schema["/api/ignored_auth"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        with pytest.raises(requests.exceptions.ReadTimeout):
            case.call_and_validate(verify=False, timeout=3, headers={"Authorization": "Basic dGVzdDp0ZXN0"})

    assert received[:2] == [True, False]


def test_file_loaded_schema_requires_explicit_base_url(ctx, tmp_path):
    # See GH-3318
    api = ctx.openapi.apps.ignored_auth()
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(api.spec))
    schema = schemathesis.openapi.from_path(schema_path)
    case = schema["/api/ignored_auth"]["get"].Case(headers={"Authorization": "Basic dGVzdDp0ZXN0"})
    with pytest.raises(FailureGroup) as exc_info:
        case.call_and_validate(base_url=api.base_url, checks=[ignored_auth])
    assert any(isinstance(failure, IgnoredAuth) for failure in exc_info.value.exceptions)


def _call(case, base_url, headers):
    return case.call(base_url=base_url, headers=headers)


def _send(case, base_url, headers):
    return requests.get(f"{base_url}{case.formatted_path}", headers=headers)


@pytest.mark.parametrize("send", [_call, _send])
@pytest.mark.parametrize("redirects", [False, True], ids=["direct", "same-host-redirect"])
@pytest.mark.parametrize("enforces_auth", [True, False], ids=["enforces-auth", "ignores-auth"])
def test_validate_response_probes_the_server_that_responded(ctx, app_runner, enforces_auth, redirects, send):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                    "security": [{"basicAuth": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        servers=[{"url": "/v1"}],
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )

    @app.route("/v1/items/<int:item_id>")
    def item(item_id):
        if redirects:
            return redirect(f"/v1/items/{item_id}/")
        return item_with_slash(item_id)

    @app.route("/v1/items/<int:item_id>/")
    def item_with_slash(item_id):
        if enforces_auth and request.headers.get("Authorization") != "Basic dGVzdDp0ZXN0":
            return jsonify({"detail": "Unauthorized"}), 401
        return jsonify({"id": item_id})

    base_url = app_runner.openapi_url(app, path="/v1")
    schema = schemathesis.openapi.from_dict(app.config["spec"])
    headers = {"Authorization": "Basic dGVzdDp0ZXN0"}
    case = schema["/items/{item_id}"]["GET"].Case(path_parameters={"item_id": 42})
    response = send(case, base_url, headers)
    if enforces_auth:
        case.validate_response(response, checks=[ignored_auth], headers=headers, transport_kwargs={"headers": headers})
    else:
        with pytest.raises(FailureGroup) as exc_info:
            case.validate_response(
                response, checks=[ignored_auth], headers=headers, transport_kwargs={"headers": headers}
            )
        assert [type(failure) for failure in exc_info.value.exceptions] == [IgnoredAuth]
        assert str(exc_info.value.exceptions[0]).startswith("API accepts requests without authentication")


@pytest.mark.parametrize(
    ("location", "generated", "request_kwargs", "expected"),
    [
        ("header", "V", {"headers": {"A": "V"}}, AuthKind.GENERATED),
        ("header", "V", {"headers": {"A": "other"}}, AuthKind.EXPLICIT),
        ("header", "V", {"headers": {"B": "V"}}, None),
        ("query", "V", {"params": {"A": "V"}}, AuthKind.GENERATED),
        ("query", "V", {"params": {"A": "other"}}, AuthKind.EXPLICIT),
        ("query", "V", {"params": {"A": ["V", "other"]}}, AuthKind.EXPLICIT),
        ("query", "V", {"params": {"B": "V"}}, None),
        ("cookie", "V", {"cookies": {"A": "V"}}, AuthKind.GENERATED),
        ("cookie", "V", {"cookies": {"A": "other"}}, AuthKind.EXPLICIT),
        ("cookie", "V", {"headers": {"Cookie": "A=other"}}, AuthKind.EXPLICIT),
        ("cookie", "V", {"cookies": {"B": "V"}}, None),
        # A generated value containing `; $` makes the outgoing `Cookie` header unparsable by the stdlib parser.
        ("cookie", "a; $=b", {"cookies": {"A": "a; $=b"}}, AuthKind.GENERATED),
        ("cookie", "V", {"headers": {"Cookie": "B=a; $=b"}}, None),
    ],
)
def test_request_auth_kind(location, generated, request_kwargs, expected, response_factory, case_factory):
    parameter = api_key("A", location)
    case = case_factory(**{parameter.location.container_name: {"A": generated}})
    case._generated_credentials = [
        GeneratedCredential(parameter.location, "A", generated, is_alternative=False, may_be_hooked=False)
    ]
    response = response_factory.requests()
    response.request = requests.Request("GET", "https://example.com", **request_kwargs).prepare()
    assert (
        _request_auth_kind(check_context(), case, Response.from_requests(response, verify=True), [parameter])
        == expected
    )


@pytest.mark.parametrize(
    ("key", "parameters"),
    [
        ("headers", [api_key("A", "header")]),
        ("query", [api_key("A", "query")]),
        ("cookies", [api_key("A", "cookie")]),
    ],
)
def test_remove_auth_from_case(ctx, key, parameters):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    case = schema["/api/success"]["GET"].Case(**{key: {"A": "V"}})
    case = remove_auth(case, parameters)
    assert not getattr(case, key)


@pytest.mark.parametrize(
    ("cookie_header", "param_name", "expected_cookie_header"),
    [
        # A lone security cookie removes the Cookie header
        ("session=abc", "session", None),
        # Other cookies stay; only the security one is stripped
        ("session=abc; other=xyz", "session", "other=xyz"),
        # An unparsable header is dropped, so the retry has no auth cookie
        ("session=a; $=b", "session", None),
    ],
    ids=["only-param", "mixed", "unparsable"],
)
def test_remove_auth_strips_cookie_from_headers(ctx, case_factory, cookie_header, param_name, expected_cookie_header):
    api = ctx.openapi.apps.success()
    schema = schemathesis.openapi.from_url(api.schema_url)
    case = case_factory(operation=schema["/api/success"]["GET"], headers={"Cookie": cookie_header})
    result = remove_auth(case, [api_key(param_name, "cookie")])
    assert result.headers.get("Cookie") == expected_cookie_header


@pytest.mark.parametrize(
    ("location", "kwargs", "expected"),
    [
        ("cookie", {"headers": {"Cookie": "sid=abc"}}, {"headers": {}}),
        (
            "cookie",
            {"headers": {"Cookie": "sid=abc; theme=dark", "X-Trace": "1"}},
            {"headers": {"Cookie": "theme=dark", "X-Trace": "1"}},
        ),
        ("cookie", {"headers": {"cookie": "sid=abc; theme=dark"}}, {"headers": {"cookie": "theme=dark"}}),
        ("cookie", {"headers": {"Cookie": "sid=a; $=b"}}, {"headers": {}}),
        ("query", {"params": "?a=%20&sid=1&flag&s%69d=2&sid"}, {"params": "a=%20&flag"}),
    ],
    ids=["only-param", "mixed", "lowercase", "unparsable", "query-string"],
)
def test_retry_transport_kwargs_strip_credentials_from_text(location, kwargs, expected):
    assert build_retry_transport_kwargs(kwargs, [api_key("sid", location)]) == expected


@pytest.mark.parametrize("ignores_auth", [True, False])
def test_proper_session(ignores_auth):
    app = FastAPI()

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}, 403: {"model": {}}})
    def root(api_key: Annotated[str, Security(APIKeyHeader(name="x-api-key"))]):
        if not ignores_auth and api_key != "super-secret":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect key")

        return {"message": "Hello world"}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @given(case=schema["/"]["GET"].as_strategy())
    @settings(max_examples=3, phases=[Phase.generate])
    def test(case):
        client = ASGIClient(app)
        case.call_and_validate(session=client)

    if ignores_auth:
        with pytest.raises(FailureGroup) as exc:
            test()
        assert str(exc.value.exceptions[0]).startswith("API accepts invalid authentication")
    else:
        test()


@pytest.mark.parametrize(
    ["ignores_auth", "expected"],
    [
        (True, "API accepts requests without authentication"),
        (False, "API accepts invalid authentication"),
    ],
)
def test_accepts_any_auth_if_explicit_is_present(ignores_auth, expected):
    app = FastAPI()

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}, 403: {"model": {}}})
    async def root(
        credentials: HTTPAuthorizationCredentials | None = Security(APIKeyHeader(name="x-api-key", auto_error=False)),
    ):
        # Accept any auth, but raise an error if Authorization header is missing
        if not ignores_auth and credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authorization header is missing",
            )
        return {"message": "Hello world"}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    with pytest.raises(FailureGroup) as exc:

        @run_given(case=schema["/"]["GET"].as_strategy(), max_examples=3, phases=[Phase.generate])
        def test(case):
            client = ASGIClient(app)
            case.call_and_validate(session=client, headers={"x-api-key": "INCORRECT"})

    assert str(exc.value.exceptions[0]).startswith(expected)


def test_ignored_auth_with_cookie_jar_kwarg():
    app = FastAPI()

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}, 403: {"model": {}}})
    async def root(credentials: str | None = Security(APIKeyHeader(name="x-api-key", auto_error=False))):
        return {"message": "Hello world"}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    case = schema["/"]["GET"].Case()
    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(
            session=ASGIClient(app),
            headers={"x-api-key": "INCORRECT"},
            cookies=requests.cookies.cookiejar_from_dict({"theme": "dark"}),
            checks=[ignored_auth],
        )
    assert [str(error) for error in exc.value.exceptions] == [
        "API accepts requests without authentication\n\nExpected 401 or 403, got `200 OK` for `GET /`"
    ]


def _api_with_basic_auth(*, missing=401, invalid=401, documented=(200, 401)):
    app = FastAPI()
    api_key = APIKeyHeader(name="Authorization", auto_error=False)

    @app.get("/", responses={status_code: {"model": {}} for status_code in documented})
    def root(credentials: Annotated[str | None, Security(api_key)]):
        if credentials is None:
            raise HTTPException(status_code=missing)
        if credentials != "Basic dGVzdDp0ZXN0":
            raise HTTPException(status_code=invalid)
        return {"message": "OK"}

    return app


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("enforces_auth", [True, False], ids=["enforced", "ignored"])
def test_probe_keeps_header_set_by_hook_over_configured_one(ctx, enforces_auth):
    app = ctx.openapi.make_flask_app(
        {
            "/orders": {
                "get": {
                    "security": [{"bearer": []}],
                    "responses": {code: {"description": "OK"} for code in ("200", "401", "404")},
                }
            }
        },
        components={"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
    )

    @app.route("/orders")
    def orders():
        if request.headers["X-Tenant"] != "hook":
            return jsonify({}), 404
        if enforces_auth and request.headers.get("Authorization") != "Bearer secret":
            return jsonify({}), 401
        return jsonify([])

    @schemathesis.hook
    def map_case(context, case):
        case.headers["X-Tenant"] = "hook"
        return case

    schema = ctx.openapi.load_app_schema(app)
    schema.config.update(headers={"X-Tenant": "config"})
    schema.config.auth = AuthConfig.from_dict({"openapi": {"bearer": {"bearer": "secret"}}})
    (case,) = generate_many(schema["/orders"]["GET"].as_strategy(), 1)
    expected = (
        nullcontext()
        if enforces_auth
        else pytest.raises(FailureGroup, match="API accepts requests without authentication")
    )

    with expected:
        assert case.call_and_validate(headers={"X-Tenant": "config"}, checks=[ignored_auth]).status_code == 200


# Frameworks whose first authentication scheme offers no challenge return 403 instead of 401.
def test_forbidden_response_counts_as_enforced_auth():
    app = _api_with_basic_auth(missing=403, invalid=403, documented=(200, 401, 403))
    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    schema["/"]["GET"].Case().call_and_validate(session=ASGIClient(app), auth=("test", "test"), checks=[ignored_auth])


@pytest.mark.hypothesis_nested
def test_login_redirect_counts_as_enforced_auth(ctx):
    app = ctx.openapi.make_flask_app(
        {"/me": {"get": {"security": [{"session": []}]}}},
        components={"securitySchemes": {"session": {"type": "apiKey", "in": "cookie", "name": "session"}}},
    )

    @app.route("/me", methods=["GET"])
    def me():
        if request.cookies.get("session") != "valid":
            return redirect("/login")
        return jsonify({"user": "alice"})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

    @schema.auth()
    class Session:
        def get(self, case, context):
            return "valid"

        def set(self, case, data, context):
            case.cookies = {"session": data}

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        assert case.call_and_validate(checks=[ignored_auth]).json() == {"user": "alice"}


def _login_headers(operation):
    return {"Authorization": "Bearer valid"} if operation.path == "/undeclared" else {"X-Key": "valid"}


def _login_in_case(context, case):
    case.headers.update(_login_headers(case.operation))
    case.cookies["sid"] = "valid"
    case.query["key"] = "valid"
    return case


def _login_in_case_with_query_string(context, case):
    _login_in_case(context, case)
    case.query = "page=1&key=valid"
    return case


def _login_in_case_with_query_pairs(context, case):
    _login_in_case(context, case)
    case.query = [("page", "1"), ("key", "valid")]
    return case


def _login_before_call(context, case, kwargs):
    _login_in_case(context, case)


def _login_in_kwargs(context, case, kwargs):
    kwargs["headers"] = _login_headers(case.operation)
    kwargs["cookies"] = {"sid": "valid"}
    kwargs["params"] = {"key": "valid"}


def _login_in_headers(context, headers):
    return {**(headers or {}), **_login_headers(context.operation)}


def _login_in_cookies(context, cookies):
    return {**(cookies or {}), "sid": "valid"}


def _login_in_query(context, query):
    return {**(query or {}), "key": "valid"}


def _api_with_every_credential_location(ctx, logged_in, *, enforces_auth):
    app = ctx.openapi.make_flask_app(
        {
            f"/{name}": {
                "get": {
                    "operationId": name,
                    "security": [{name: []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
            for name in ("header", "cookie", "query", "undeclared")
        },
        components={
            "securitySchemes": {
                "header": {"type": "apiKey", "in": "header", "name": "X-Key"},
                "cookie": {"type": "apiKey", "in": "cookie", "name": "sid"},
                "query": {"type": "apiKey", "in": "query", "name": "key"},
                # The server checks the `Authorization` header instead.
                "undeclared": {"type": "apiKey", "in": "header", "name": "X-Other"},
            }
        },
    )

    @app.route("/<name>")
    def protected(name):
        sent = {
            "header": request.headers.get("X-Key"),
            "cookie": request.cookies.get("sid"),
            "query": request.args.get("key"),
            "undeclared": request.headers.get("Authorization", "").removeprefix("Bearer "),
        }
        if sent[name] == "valid":
            logged_in.add(name)
        return jsonify({}), 401 if enforces_auth and sent[name] != "valid" else 200

    return app


@pytest.mark.parametrize("enforces_auth", [True, False], ids=["enforced", "ignored"])
@pytest.mark.parametrize(
    "hooks",
    [
        {"map_case": _login_in_case},
        {"map_case": _login_in_case_with_query_string},
        {"map_case": _login_in_case_with_query_pairs},
        {"map_headers": _login_in_headers, "map_cookies": _login_in_cookies, "map_query": _login_in_query},
        {"before_call": _login_before_call},
        {"before_call": _login_in_kwargs},
    ],
    ids=["map-case", "query-string", "query-pairs", "map-containers", "before-call", "before-call-kwargs"],
)
def test_credentials_set_by_hooks(ctx, hooks, enforces_auth):
    for name, hook in hooks.items():
        schemathesis.hook(name)(hook)
    logged_in = set()
    app = _api_with_every_credential_location(ctx, logged_in, enforces_auth=enforces_auth)
    schema = ctx.openapi.load_app_schema(app)

    stream = EventStream(schema, phases=[PhaseName.FUZZING], checks=[ignored_auth], max_examples=1).execute()

    assert logged_in == {"header", "cookie", "query", "undeclared"}
    found = {
        (event.label, check.failure_info.failure.scenario)
        for event in stream.find_all(ScenarioFinished)
        for checks in event.recorder.checks.values()
        for check in checks
        if check.failure_info is not None
    }
    expected = {(f"GET /{name}", AuthScenario.NO_AUTH) for name in ("header", "cookie", "query")}
    assert found == (set() if enforces_auth else expected)


def test_credentials_passed_through_links(ctx):
    logged_in = set()
    app = _api_with_every_credential_location(ctx, logged_in, enforces_auth=True)
    app.config["spec"]["paths"]["/login"] = {
        "post": {
            "responses": {
                "201": {
                    "description": "Created",
                    "links": {
                        name: {"operationId": name, "parameters": {f"{name}.{parameter}": "$response.body#/token"}}
                        for name, parameter in (("header", "X-Key"), ("cookie", "sid"), ("query", "key"))
                    },
                }
            }
        }
    }

    @app.route("/login", methods=["POST"])
    def login():
        return jsonify({"token": "valid"}), 201

    stream = EventStream(
        ctx.openapi.load_app_schema(app),
        phases=[PhaseName.STATEFUL_TESTING],
        checks=[ignored_auth],
        max_examples=10,
        seed=1,
    ).execute()

    assert logged_in == {"header", "cookie", "query"}
    assert [
        check
        for event in stream.find_all(ScenarioFinished)
        for checks in event.recorder.checks.values()
        for check in checks
        if check.failure_info is not None
    ] == []


@pytest.mark.hypothesis_nested
def test_enforced_auth_is_probed_once_per_operation(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/secured": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"})],
                    "security": [{"bearerAuth": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    probes = []

    @app.route("/secured")
    def secured():
        token = request.headers.get("Authorization")
        if token != "Bearer good":
            probes.append(token)
            return jsonify({"detail": "Unauthorized"}), 401
        return jsonify({})

    schema = ctx.openapi.load_app_schema(app)
    queries = set()

    @run_given(case=schema["/secured"]["GET"].as_strategy(), max_examples=10)
    def test(case):
        queries.add(case.query["q"])
        case.call_and_validate(headers={"Authorization": "Bearer good"}, checks=[ignored_auth])

    assert len(queries) > 1
    assert probes == [None, "Bearer SCHEMATHESIS-INVALID-VALUE"]


OAUTH2_SCHEME = {
    "type": "oauth2",
    "flows": {"clientCredentials": {"tokenUrl": "https://example.com/token", "scopes": {}}},
}
OPENID_CONNECT_SCHEME = {
    "type": "openIdConnect",
    "openIdConnectUrl": "https://example.com/.well-known/openid-configuration",
}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize(
    ("scheme", "security", "enforces_auth", "expected"),
    [
        pytest.param(OAUTH2_SCHEME, [{"token": []}, {"session": []}], True, [], id="oauth2-beside-cookie"),
        pytest.param(
            OPENID_CONNECT_SCHEME, [{"token": []}, {"session": []}], True, [], id="openid-connect-beside-cookie"
        ),
        pytest.param(OAUTH2_SCHEME, [{"token": []}], True, [], id="oauth2-enforced"),
        pytest.param(
            OAUTH2_SCHEME,
            [{"token": []}],
            False,
            ["API accepts requests without authentication\n\nExpected 401 or 403, got `200 OK` for `GET /items`"],
            id="oauth2-ignored",
        ),
    ],
)
def test_configured_bearer_token_for_token_schemes(ctx, scheme, security, enforces_auth, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": security,
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={
            "securitySchemes": {"token": scheme, "session": {"type": "apiKey", "in": "cookie", "name": "session"}}
        },
    )

    @app.route("/items")
    def items():
        if enforces_auth and request.headers.get("Authorization") != "Bearer good-token":
            return jsonify({"detail": "Unauthorized"}), 401
        return jsonify([])

    schema = ctx.openapi.load_app_schema(app)
    schema.config.auth = AuthConfig.from_dict({"openapi": {"token": {"bearer": "good-token"}}})
    failures = []

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        try:
            case.call_and_validate(checks=[ignored_auth])
        except FailureGroup as exc:
            failures.extend(str(failure) for failure in exc.exceptions)

    assert failures == expected


def test_server_error_without_auth_is_reported():
    app = _api_with_basic_auth(missing=500, invalid=500)
    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    with pytest.raises(FailureGroup) as exc:
        schema["/"]["GET"].Case().call_and_validate(
            session=ASGIClient(app), auth=("test", "test"), checks=[ignored_auth]
        )
    assert str(exc.value.exceptions[0]) == (
        "Unexpected response to a request without authentication\n\n"
        "Expected 401 or 403, got `500 Internal Server Error` for `GET /`"
    )


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (300, []),
        (399, []),
        (400, ["400 Bad Request"]),
        (422, ["422 Unprocessable Content"]),
        (500, ["500 Internal Server Error"]),
        (599, ["599 Unknown"]),
    ],
    ids=["redirect", "last-redirect-status", "bad-request", "unprocessable", "server-error", "unknown-status"],
)
def test_invalid_auth_probe_response(status_code, expected):
    app = _api_with_basic_auth(invalid=status_code)
    case = schemathesis.openapi.from_asgi("/openapi.json", app)["/"]["GET"].Case()
    try:
        case.call_and_validate(session=ASGIClient(app), auth=("test", "test"), checks=[ignored_auth])
    except FailureGroup as exc:
        failures = list(exc.exceptions)
    else:
        failures = []
    assert [(str(failure), failure.operation, failure.scenario) for failure in failures] == [
        (
            "Unexpected response to invalid authentication\n\n"
            f"Expected 401 or 403, got `{response}` for `GET /` (invalid credentials provided)",
            "GET /",
            AuthScenario.INVALID_AUTH,
        )
        for response in expected
    ]
    assert all(failure.case_id is not None for failure in failures)


# An explicit `Authorization` header the schema does not declare may be the real credential.
def test_explicit_authorization_header_beside_other_declared_scheme():
    app = FastAPI()
    api_key = APIKeyHeader(name="X-API-Key", auto_error=False)

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}})
    def root(credentials: Annotated[str | None, Security(api_key)]):
        return {"message": "OK"}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    schema["/"]["GET"].Case().call_and_validate(
        session=ASGIClient(app), headers={"Authorization": "Bearer secret"}, checks=[ignored_auth]
    )


# A probe missing another required parameter gets a validation error instead of an auth verdict.
@pytest.mark.parametrize(("scheme", "argument"), [(APIKeyHeader, "headers"), (APIKeyQuery, "params")])
def test_invalid_auth_probe_keeps_other_parameters(scheme, argument):
    app = FastAPI()
    api_key = scheme(name="X-API-Key", auto_error=False)

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}})
    def root(x_tenant: Annotated[str, Header()], page: int, credentials: Annotated[str | None, Security(api_key)]):
        if credentials != "valid":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        return {"tenant": x_tenant, "page": page}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    schema["/"]["GET"].Case(headers={"x-tenant": "acme"}, query="page=1").call_and_validate(
        session=ASGIClient(app), checks=[ignored_auth], **{argument: {"X-API-Key": "valid"}}
    )


def test_accepts_any_well_formed_bearer_token():
    app = FastAPI()

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}})
    async def root(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))],
    ):
        if credentials is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
        return {"token": credentials.credentials}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    with pytest.raises(FailureGroup) as exc:

        @run_given(case=schema["/"]["GET"].as_strategy(), max_examples=3, phases=[Phase.generate])
        def test(case):
            client = ASGIClient(app)
            case.call_and_validate(session=client, headers={"Authorization": "Bearer secret"})

    assert str(exc.value.exceptions[0]).startswith("API accepts invalid authentication")


def test_explicit_auth_cli(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.basic()
    assert (
        cli.run(api.schema_url, "-c", "ignored_auth", "--auth=test:test", "--max-examples=1", "--mode=positive")
        == snapshot_cli
    )


@pytest.mark.parametrize("factory", [basic.basic, basic.ignored_auth], ids=["enforces-auth", "ignores-auth"])
def test_in_process_wsgi_app_cli(ctx, cli, snapshot_cli, factory):
    module = ctx.write_pymodule(
        f"from test.apps.catalog.openapi import basic\napp = basic.{factory.__name__}().server",
        filename="app_with_auth",
    )
    assert (
        cli.run(
            "/openapi.json",
            f"--app={module}:app",
            "-c",
            "ignored_auth",
            "--auth=test:test",
            "--max-examples=1",
            "--mode=positive",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("header_name", ["Cookie", "cookie"], ids=["canonical", "lowercase"])
def test_explicit_cookie_header_cli(ctx, cli, snapshot_cli, header_name):
    app = ctx.openapi.make_flask_app(
        {
            "/cookie": {
                "get": {
                    "security": [{"cookieAuth": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"cookieAuth": {"type": "apiKey", "in": "cookie", "name": "sid"}}},
    )

    @app.route("/cookie")
    def cookie():
        if request.cookies.get("sid") != "abc":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({})

    assert (
        cli.run_openapi_app(
            app,
            "-H",
            f"{header_name}: sid=abc; theme=dark",
            "-c",
            "ignored_auth",
            "--phases=fuzzing",
            "--max-examples=3",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("with_error", [True, False])
def test_stateful_in_cli_no_error(ctx, cli, with_error, snapshot_cli):
    api = ctx.openapi.apps.success_and_basic()
    target = "ignored" if with_error else "valid"
    schema_path = ctx.openapi.write_schema(
        {
            "/basic": {
                "get": {
                    "operationId": "valid",
                    "security": [{"basicAuth": []}],
                }
            },
            "/ignored_auth": {
                "get": {
                    "operationId": "ignored",
                    "security": [{"heisenAuth": []}],
                },
            },
            "/users/": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "first_name": {"enum": ["John"]},
                                "last_name": {"enum": ["Doe"]},
                            },
                            "required": ["first_name", "last_name"],
                            "additionalProperties": False,
                        }
                    ),
                    "responses": {
                        "201": {
                            "description": "OK",
                            "links": {
                                "TestLink": {"operationId": target, "parameters": {}},
                            },
                        }
                    },
                }
            },
        },
        components={
            "securitySchemes": {
                "basicAuth": {"scheme": "basic", "type": "http"},
                "heisenAuth": {"scheme": "basic", "type": "http"},
            },
        },
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "-c",
            "ignored_auth",
            "--header=Authorization: Basic dGVzdDp0ZXN0",
            "--max-examples=10",
            "--phases=stateful",
            "--mode=positive",
        )
        == snapshot_cli
    )


def test_custom_auth():
    app = FastAPI()
    token = "TEST"

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}, 403: {"model": {}}})
    async def root(
        credentials: HTTPAuthorizationCredentials = Security(APIKeyHeader(name="x-api-key", auto_error=False)),
    ):
        if credentials != token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )
        return {"message": "Hello world"}

    schema = schemathesis.openapi.from_asgi("/openapi.json", app)

    @schema.auth()
    class Auth:
        def get(self, case, context):
            return token

        def set(self, case, data, context):
            case.headers = case.headers or {}
            case.headers["x-api-key"] = data

    @run_given(case=schema["/"]["GET"].as_strategy(), max_examples=10)
    def test(case):
        client = ASGIClient(app)
        case.call_and_validate(session=client)


def _undeclared_credentials_api(ctx, *, enforces_auth):
    # The schema declares `Authorization`, while the API reads its credentials from elsewhere.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"declared": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"declared": {"type": "apiKey", "in": "header", "name": "Authorization"}}},
    )

    @app.route("/items")
    def items():
        accepted = {request.headers.get("X-Key"), request.args.get("key"), request.cookies.get("key")}
        if enforces_auth and accepted.isdisjoint({"first", "second"}):
            return jsonify({}), 401
        return jsonify({})

    return ctx.openapi.load_app_schema(app)


def _assert_ignored_auth_failures(schema, expected, *, before=None, auth_storage=None):
    @run_given(case=schema["/items"]["GET"].as_strategy(auth_storage=auth_storage), max_examples=1)
    def test(case):
        if before is not None:
            before()
        failures = []
        try:
            case.call_and_validate(checks=[ignored_auth])
        except FailureGroup as exc:
            failures = [str(failure) for failure in exc.exceptions]
        assert failures == expected


UNDECLARED_CREDENTIALS_EXPECTED = pytest.mark.parametrize(
    ("enforces_auth", "expected"),
    [
        (True, []),
        (
            False,
            ["API accepts requests without authentication\n\nExpected 401 or 403, got `200 OK` for `GET /items`"],
        ),
    ],
    ids=["enforced", "ignored"],
)


@pytest.mark.hypothesis_nested
@UNDECLARED_CREDENTIALS_EXPECTED
@pytest.mark.parametrize("container", ["headers", "query", "query-string", "cookies"])
def test_undeclared_credentials_from_custom_auth(ctx, container, enforces_auth, expected):
    schema = _undeclared_credentials_api(ctx, enforces_auth=enforces_auth)

    @schema.auth()
    class Auth:
        def get(self, case, context):
            return "first"

        def set(self, case, data, context):
            if container == "query-string":
                case.query = f"page=1&key={data}"
            else:
                getattr(case, container)["X-Key" if container == "headers" else "key"] = data

    _assert_ignored_auth_failures(schema, expected)


@pytest.mark.hypothesis_nested
@UNDECLARED_CREDENTIALS_EXPECTED
def test_undeclared_credentials_from_auth_of_one_test(ctx, enforces_auth, expected):
    schema = _undeclared_credentials_api(ctx, enforces_auth=enforces_auth)
    auth_storage = AuthStorage()

    @auth_storage.auth()
    class Auth:
        def get(self, case, context):
            return "first"

        def set(self, case, data, context):
            case.headers["X-Key"] = data

    _assert_ignored_auth_failures(schema, expected, auth_storage=auth_storage)


@pytest.mark.hypothesis_nested
@UNDECLARED_CREDENTIALS_EXPECTED
@pytest.mark.parametrize("names", [["first"], ["first", "second"]], ids=["one-user", "two-users"])
def test_undeclared_credentials_from_wfc_auth(ctx, tmp_path, names, enforces_auth, expected):
    schema = _undeclared_credentials_api(ctx, enforces_auth=enforces_auth)
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps({"auth": [{"name": name, "fixedHeaders": [{"name": "X-Key", "value": name}]} for name in names]})
    )
    register_wfc_auth(schema, WFCAuthConfig(path=str(path)))

    _assert_ignored_auth_failures(schema, expected)


@pytest.mark.hypothesis_nested
def test_undeclared_credentials_of_another_wfc_user(ctx, tmp_path):
    schema = _undeclared_credentials_api(ctx, enforces_auth=True)
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps(
            {
                "auth": [
                    {"name": "first", "fixedHeaders": [{"name": "X-Key", "value": "first"}]},
                    {"name": "second", "fixedHeaders": [{"name": "X-Other", "value": "second"}]},
                ]
            }
        )
    )
    register_wfc_auth(schema, WFCAuthConfig(path=str(path)))

    # The operation has moved to the second user since the case was generated.
    _assert_ignored_auth_failures(
        schema, [], before=lambda: restore_identity_assignments(schema, {"GET /items": "second"})
    )


@pytest.mark.hypothesis_nested
def test_undeclared_header_beside_declared_credentials_is_kept(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"declared": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"declared": {"type": "apiKey", "in": "header", "name": "Authorization"}}},
    )

    @app.route("/items")
    def items():
        if request.headers.get("X-Tenant") is None:
            return jsonify({}), 400
        return jsonify({}), 200 if request.headers.get("Authorization") == "good" else 401

    schema = ctx.openapi.load_app_schema(app)

    @schema.auth()
    class Auth:
        def get(self, case, context):
            return "good"

        def set(self, case, data, context):
            case.headers["Authorization"] = data
            case.headers["X-Tenant"] = "acme"

    _assert_ignored_auth_failures(schema, [])


def make_app(auth_location):
    if auth_location == "query":
        cls = "APIKeyQuery"
    elif auth_location == "cookie":
        cls = "APIKeyCookie"
    elif auth_location == "header":
        cls = "APIKeyHeader"
    else:
        raise ValueError(f"Unknown auth location: {auth_location}")
    return f"""
from fastapi import FastAPI, Depends, HTTPException, Security
from fastapi.security import {cls}


app = FastAPI()

API_KEY = "42"
API_KEY_NAME = "api_key"

api_key = {cls}(name=API_KEY_NAME, auto_error=False)

async def get_api_key(api_key: str = Security(api_key)):
    if api_key == API_KEY:
        return api_key
    raise HTTPException(status_code=401, detail="Could not validate credentials")

@app.get("/data")
async def data(api_key: str = Depends(get_api_key)):
    return {{"message": "Authenticated"}}
        """


def _session_with_auth(auth):
    session = requests.Session()
    session.auth = auth
    return session


def _call_and_validate_with_auth(case, auth):
    case.call_and_validate(auth=auth, checks=[ignored_auth])


def _call_and_validate_with_session_auth(case, auth):
    case.call_and_validate(session=_session_with_auth(auth), checks=[ignored_auth])


def _validate_call_with_auth(case, auth):
    case.validate_response(case.call(auth=auth), checks=[ignored_auth])


def _validate_call_with_session_auth(case, auth):
    case.validate_response(case.call(session=_session_with_auth(auth)), checks=[ignored_auth])


def _cookie_login_app(ctx, sent, *, enforces_auth, parameters=()):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": list(parameters),
                    "security": [{"login": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"login": {"type": "apiKey", "in": "cookie", "name": "sid"}}},
    )

    @app.route("/me")
    def me():
        sent.append(request.cookies.get("sid"))
        return jsonify({}), 401 if enforces_auth and sent[-1] != "valid" else 200

    return app


@pytest.mark.parametrize("enforces_auth", [True, False], ids=["enforced", "ignored"])
@pytest.mark.parametrize("login", ["config", "session"])
def test_request_sent_without_auth_is_not_probed(ctx, login, enforces_auth):
    sent = []
    schema = schemathesis.openapi.from_wsgi("/openapi.json", _cookie_login_app(ctx, sent, enforces_auth=enforces_auth))
    if login == "config":
        schema.config.auth = AuthConfig.from_dict({"openapi": {"login": {"api_key": "valid"}}})
        session = None
    else:
        session = _session_with_auth(("user", "secret"))
    case = schema["/me"]["GET"].Case()
    apply_configured_auth(case)

    if enforces_auth:
        case.call_and_validate(session=session, auth=None, checks=[ignored_auth])
    else:
        with pytest.raises(FailureGroup, match="API accepts requests without authentication"):
            case.call_and_validate(session=session, auth=None, checks=[ignored_auth])

    assert sent == [None]


def _network_session(ctx, app):
    return ctx.openapi.load_app_schema(app), requests.Session()


def _wsgi_session(ctx, app):
    return schemathesis.openapi.from_wsgi("/openapi.json", app), requests.Session()


def _flask_client(ctx, app):
    return schemathesis.openapi.from_wsgi("/openapi.json", app), app.test_client()


def _login(client):
    if isinstance(client, requests.Session):
        # Like a login set by the server, it belongs to the server's host.
        client.cookies.set("sid", "valid", domain="127.0.0.1")
    else:
        client.set_cookie("sid", "valid")


IGNORED_AUTH_MESSAGE = "API accepts requests without authentication\n\nExpected 401 or 403, got `200 OK` for `GET /me`"


@pytest.mark.parametrize(
    ("enforces_auth", "expected", "expected_sent"),
    [
        (True, [], ["valid", None, "SCHEMATHESIS-INVALID-VALUE"]),
        (False, [IGNORED_AUTH_MESSAGE], ["valid", None]),
    ],
    ids=["enforced", "ignored"],
)
@pytest.mark.parametrize(
    "validate",
    [
        lambda case, client: case.call_and_validate(session=client, checks=[ignored_auth]),
        lambda case, client: case.validate_response(case.call(session=client), checks=[ignored_auth]),
    ],
    ids=["call-and-validate", "validate-response"],
)
@pytest.mark.parametrize(
    "connect", [_network_session, _wsgi_session, _flask_client], ids=["network-session", "wsgi-session", "flask-client"]
)
def test_login_cookie_kept_in_client(ctx, connect, validate, enforces_auth, expected, expected_sent):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=enforces_auth))
    _login(client)
    failures = []

    try:
        validate(schema["/me"]["GET"].Case(), client)
    except FailureGroup as exc:
        failures.extend(str(failure) for failure in exc.exceptions)

    assert (failures, sent) == (expected, expected_sent)


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("connect", [_network_session, _wsgi_session], ids=["network", "wsgi"])
@pytest.mark.parametrize(("location", "name"), [("cookie", "sid"), ("header", "X-Key")], ids=["cookie", "header"])
def test_session_credentials_replace_generated_ones(ctx, connect, location, name):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "security": [{"login": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"login": {"type": "apiKey", "in": location, "name": name}}},
    )

    @app.route("/me")
    def me():
        sent = request.cookies if location == "cookie" else request.headers
        return jsonify({}), 200 if sent.get(name) == "valid" else 401

    schema, session = connect(ctx, app)
    (session.cookies if location == "cookie" else session.headers)[name] = "valid"
    statuses = set()

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=3)
    def test(case):
        assert name in (case.cookies if location == "cookie" else case.headers)
        statuses.add(case.call_and_validate(session=session, checks=[ignored_auth]).status_code)

    assert statuses == {200}


def _validate_call(case, **arguments):
    response = case.call(**arguments)
    assert response.status_code == 200
    case.validate_response(response, checks=[ignored_auth])


def _validate_call_with_its_arguments(case, **arguments):
    case.validate_response(case.call(**arguments), checks=[ignored_auth], transport_kwargs=arguments)


def _call_and_validate(case, **arguments):
    assert case.call_and_validate(checks=[ignored_auth], **arguments).status_code == 200


@pytest.mark.parametrize(
    "send",
    [_validate_call, _validate_call_with_its_arguments, _call_and_validate],
    ids=["call", "call-transport-kwargs", "call-and-validate"],
)
@pytest.mark.parametrize(
    ("location", "arguments"),
    [
        ("cookie", {"cookies": {"X-Key": "valid"}}),
        ("header", {"headers": {"X-Key": "valid"}}),
        ("query", {"params": {"X-Key": "valid"}}),
        ("query", {"params": [("X-Key", "valid")]}),
        ("query", {"params": "X-Key=valid"}),
        ("query", {"params": b"?X%2DKey=valid"}),
    ],
    ids=["cookies", "headers", "params", "params-pairs", "params-string", "params-encoded-bytes"],
)
def test_credentials_passed_to_wsgi_call(ctx, location, arguments, send):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "security": [{"login": []}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"login": {"type": "apiKey", "in": location, "name": "X-Key"}}},
    )

    @app.route("/me")
    def me():
        sent = {"cookie": request.cookies, "header": request.headers, "query": request.args}[location]
        return jsonify({}), 200 if sent.get("X-Key") == "valid" else 401

    case = schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"].Case()
    send(case, **arguments)


LOGGED_IN_CLIENTS = pytest.mark.parametrize(
    "connect", [_network_session, _wsgi_session, _flask_client], ids=["network-session", "wsgi-session", "flask-client"]
)


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
def test_login_cookie_kept_in_client_sent_over_generated_one(ctx, connect):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=True))
    _login(client)

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=3)
    def test(case):
        assert "sid" in case.cookies
        assert case.call_and_validate(session=client, checks=[ignored_auth]).status_code == 200

    # The check repeats each request without credentials and with invalid ones.
    assert set(sent) == {"valid", None, "SCHEMATHESIS-INVALID-VALUE"}


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
def test_generated_cookie_sent_without_login_cookie_in_client(ctx, connect):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False))

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=3)
    def test(case):
        case.call(session=client)

    assert sent
    assert None not in sent


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
def test_login_cookie_next_to_configured_auth(ctx, connect):
    sent = []
    parameter = ctx.openapi.parameter("cookie", "sid", {"type": "string", "enum": ["generated"]})
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False, parameters=[parameter]))
    schema.config.update(basic_auth=("user", "password"))

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        case.call(session=client)
        _login(client)
        case.call(session=client)

    assert set(sent) == {"generated", "valid"}


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
@pytest.mark.parametrize(
    ("generation", "edit", "arguments"),
    [
        ({}, {}, {"cookies": {"sid": "chosen"}}),
        ({}, {}, {"headers": {"Cookie": "sid=chosen"}}),
        ({}, {"sid": "chosen"}, {}),
        ({"cookies": {"sid": "chosen"}}, {}, {}),
    ],
    ids=["call-argument", "cookie-header", "set-on-case", "strategy-argument"],
)
def test_chosen_cookie_sent_over_login_cookie(ctx, connect, generation, edit, arguments):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False))
    _login(client)

    @run_given(case=schema["/me"]["GET"].as_strategy(**generation), max_examples=1)
    def test(case):
        case.cookies.update(edit)
        case.call(session=client, **arguments)

    assert set(sent) == {"chosen"}


@pytest.mark.hypothesis_nested
@pytest.mark.parametrize("connect", [_network_session, _wsgi_session], ids=["network", "wsgi"])
def test_cookie_header_of_session_sent_over_login_cookie(ctx, connect):
    sent = []
    schema, session = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False))
    _login(session)
    session.headers["Cookie"] = "sid=chosen"

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        case.call(session=session)

    assert set(sent) == {"chosen"}


def _choose_in_strategy(context, strategy):
    return strategy.map(lambda cookies: {**cookies, "sid": "chosen"})


def _choose_in_cookies(context, cookies):
    return {**cookies, "sid": "chosen"}


def _choose_in_new_strategy(context, cookies):
    return st.just({**cookies, "sid": "chosen"})


def _choose_in_case(context, case):
    case.cookies["sid"] = "chosen"
    return case


def _choose_before_call(context, case, kwargs):
    case.cookies["sid"] = "chosen"


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
@pytest.mark.parametrize(
    ("name", "hook"),
    [
        ("before_generate_cookies", _choose_in_strategy),
        ("map_cookies", _choose_in_cookies),
        ("flatmap_cookies", _choose_in_new_strategy),
        ("map_case", _choose_in_case),
        ("before_call", _choose_before_call),
    ],
    ids=["before-generate-cookies", "map-cookies", "flatmap-cookies", "map-case", "before-call"],
)
def test_cookie_set_by_hook_sent_over_login_cookie(ctx, connect, name, hook):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False))
    _login(client)
    schemathesis.hook(name)(hook)

    @run_given(case=schema["/me"]["GET"].as_strategy(), max_examples=1)
    def test(case):
        case.call(session=client)

    assert set(sent) == {"chosen"}


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
def test_cookie_set_by_hook_sent_over_login_cookie_in_coverage(ctx, connect):
    sent = []
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False))
    schemathesis.hook("map_case")(_choose_in_case)

    for case in collect_cases(schema["/me"]["GET"], GenerationMode.NEGATIVE):
        _login(client)
        case.call(session=client)

    assert set(sent) == {"chosen"}


@pytest.mark.hypothesis_nested
@LOGGED_IN_CLIENTS
def test_invalid_cookie_sent_over_login_cookie(ctx, connect):
    sent = []
    parameter = ctx.openapi.parameter("cookie", "sid", {"type": "string", "enum": ["valid"]})
    schema, client = connect(ctx, _cookie_login_app(ctx, sent, enforces_auth=False, parameters=[parameter]))

    for case in collect_cases(schema["/me"]["GET"], GenerationMode.NEGATIVE):
        if ("sid", ParameterLocation.COOKIE) in negated_parameters(case.meta) and "sid" in case.cookies:
            _login(client)
            case.call(session=client)

    assert sent
    assert "valid" not in sent


@pytest.mark.parametrize("connect", [_network_session, _wsgi_session], ids=["network", "wsgi"])
def test_accepted_invalid_authorization_header_with_login_in_session(ctx, connect):
    parameter = ctx.openapi.parameter("header", "Authorization", {"type": "string", "minLength": 5})
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [parameter],
                    "security": [{"basic": []}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        components={"securitySchemes": {"basic": {"type": "http", "scheme": "basic"}}},
    )

    @app.route("/me")
    def me():
        return jsonify({}), 200 if "Authorization" in request.headers else 401

    schema, session = connect(ctx, app)
    session.auth = ("user", "pass")
    scenarios = set()
    for case in collect_cases(schema["/me"]["GET"], GenerationMode.NEGATIVE):
        is_negated = ("Authorization", ParameterLocation.HEADER) in negated_parameters(case.meta)
        if is_negated and "Authorization" in case.headers:
            response = case.call(session=session)
            with pytest.raises(FailureGroup) as exc:
                case.validate_response(response, checks=[ignored_auth])
            scenarios.update(failure.scenario for failure in exc.value.exceptions)

    assert scenarios == {AuthScenario.GENERATED_AUTH}


SEND_WITH_AUTH = pytest.mark.parametrize(
    "send",
    [
        _call_and_validate_with_auth,
        _call_and_validate_with_session_auth,
        _validate_call_with_auth,
        _validate_call_with_session_auth,
    ],
    ids=["call-and-validate-auth", "call-and-validate-session-auth", "call-auth", "call-session-auth"],
)


def _load_over_network(ctx, app):
    return schemathesis.openapi.from_url(ctx.openapi.serve(app).schema_url)


def _load_wsgi(ctx, app):
    return schemathesis.openapi.from_wsgi("/openapi.json", app.server)


ENFORCEMENT = pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (basic.basic, []),
        (
            basic.ignored_auth,
            [
                "API accepts requests without authentication\n\nExpected 401 or 403, got `200 OK` for `GET /api/ignored_auth`"
            ],
        ),
    ],
    ids=["enforces-auth", "ignores-auth"],
)


@SEND_WITH_AUTH
@pytest.mark.parametrize("load", [_load_over_network, _load_wsgi], ids=["network", "wsgi"])
@ENFORCEMENT
def test_credentials_passed_at_send_time(ctx, factory, expected, load, send):
    app = factory()
    schema = load(ctx, app)
    (path,) = app.spec["paths"]
    failures = []

    @run_given(schema[path]["GET"].as_strategy(), max_examples=1)
    def test(case):
        try:
            send(case, ("test", "test"))
        except FailureGroup as exc:
            failures.extend(str(error) for error in exc.exceptions)

    assert failures == expected


@pytest.mark.parametrize("source", ["url", "netrc"])
@pytest.mark.parametrize(
    "arguments", [{}, {"headers": {"Authorization": "Basic dGVzdDp0ZXN0"}}], ids=["no-arguments", "header"]
)
@ENFORCEMENT
def test_login_of_host(ctx, monkeypatch, tmp_path, factory, expected, arguments, source):
    api = ctx.openapi.serve(factory())
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login test password test\n" if source == "netrc" else "")
    monkeypatch.setenv("NETRC", str(netrc))
    (path,) = api.spec["paths"]
    case = schemathesis.openapi.from_url(api.schema_url)[path]["GET"].Case()
    base_url = api.base_url.replace("://", "://test:test@") if source == "url" else api.base_url
    failures = []
    try:
        case.call_and_validate(base_url=base_url, checks=[ignored_auth], **arguments)
    except FailureGroup as exc:
        failures.extend(str(error) for error in exc.exceptions)
    assert failures == expected


# The login belongs to a proxy in front of the API, which itself ignores the key.
def test_login_of_host_not_declared_in_schema(ctx):
    app = ctx.openapi.make_flask_app(
        {"/me": {"get": {"security": [{"key": []}], "responses": {"200": {"description": "OK"}}}}},
        components={"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-Key"}}},
    )

    @app.route("/me")
    def me():
        return jsonify({}), 200 if request.headers.get("Authorization") == "Basic dGVzdDp0ZXN0" else 401

    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/me"]["GET"]

    with pytest.raises(FailureGroup) as exc:
        operation.Case().call_and_validate(
            base_url=operation.base_url.replace("://", "://test:test@"),
            headers={"X-Key": "valid"},
            checks=[ignored_auth],
        )

    assert [failure.scenario for failure in exc.value.exceptions] == [AuthScenario.NO_AUTH]


@ENFORCEMENT
def test_credentials_in_session_of_validated_response(ctx, factory, expected):
    api = ctx.openapi.serve(factory())
    (path,) = api.spec["paths"]
    case = schemathesis.openapi.from_url(api.schema_url)[path]["GET"].Case()
    session = _session_with_auth(("test", "test"))
    response = session.get(f"{api.base_url}{path}")
    failures = []
    try:
        case.validate_response(response, checks=[ignored_auth], transport_kwargs={"session": session})
    except FailureGroup as exc:
        failures.extend(str(error) for error in exc.exceptions)
    assert failures == expected


@pytest.mark.parametrize(
    "auth", [("test", "test"), requests.auth.HTTPBasicAuth("test", "test")], ids=["tuple", "auth-object"]
)
@SEND_WITH_AUTH
def test_credentials_passed_at_send_time_asgi(send, auth):
    app = _api_with_basic_auth()
    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    send(schema["/"]["GET"].Case(), auth)


@pytest.mark.parametrize(("location", "argument"), [("query", "params"), ("cookie", "cookies"), ("header", "headers")])
def test_passed_key_equal_to_generated_one(ctx, location, argument):
    valid_keys = set()
    app = ctx.openapi.make_flask_app(
        {"/me": {"get": {"security": [{"key": []}], "responses": {"200": {"description": "OK"}}}}},
        components={"securitySchemes": {"key": {"type": "apiKey", "in": location, "name": "X-Key"}}},
    )

    @app.route("/me")
    def me():
        sent = {"query": request.args, "cookie": request.cookies, "header": request.headers}[location]
        return jsonify({}), 200 if sent.get("X-Key") in valid_keys else 401

    def generated_key(case):
        return case.as_transport_kwargs()[argument]["X-Key"]

    schema = ctx.openapi.load_app_schema(app)

    # An empty key counts as no credentials.
    @run_given(schema["/me"]["GET"].as_strategy().filter(generated_key), max_examples=1)
    def test(case):
        key = generated_key(case)
        valid_keys.add(key)
        case.call_and_validate(checks=[ignored_auth], **{argument: {"X-Key": key}})


@pytest.mark.parametrize("location", ["query", "cookie", "header"])
def test_auth_via_setitem(testdir, location):
    app = make_app(location)
    if location == "query":
        container = "query"
    elif location == "cookie":
        container = "cookies"
    elif location == "header":
        container = "headers"
    else:
        raise ValueError(f"Unknown auth location: {location}")
    testdir.makepyfile(
        f"""
{app}
from hypothesis import settings
import schemathesis
from schemathesis import GenerationMode
from schemathesis.specs.openapi.checks import ignored_auth

schema = schemathesis.openapi.from_asgi("/openapi.json", app)
schema.config.generation.update(modes=[GenerationMode.POSITIVE])

@schema.parametrize()
@settings(max_examples=3)
def test_update(case):
    case.{container}["api_key"] = "42"
    case.call_and_validate()

@schema.parametrize()
@settings(max_examples=3)
def test_replace(case):
    case.{container} = None
    case.{container} = {{"api_key": "42"}}
    case.call_and_validate()


@schema.parametrize()
@settings(max_examples=3)
def test_explicit(case):
    if "{container}" == "query":
        key = "params"
    else:
        key = "{container}"
    case.call_and_validate(checks=[ignored_auth], **{{key: {{"api_key": "42"}}}})

schema2 = schemathesis.openapi.from_asgi("/openapi.json", app)
schema2.config.generation.update(modes=[GenerationMode.POSITIVE])
schema2.config.update(parameters={{"api_key": "42"}})

@schema2.parametrize()
@settings(max_examples=3)
def test_override(case):
    case.call_and_validate()
""",
    )
    result = testdir.runpytest("-v", "-s")
    result.assert_outcomes(passed=4)


ITEM_WITH_API_KEY = {
    "/items/{item_id}": {
        "get": {
            "security": [{"apiKey": []}],
            "parameters": [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
        }
    }
}
API_KEY_SCHEME = {"securitySchemes": {"apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}}


@pytest.mark.parametrize("enforces_auth", [True, False], ids=["login-redirect", "ignores-auth"])
def test_redirect_to_login_page_without_auth(ctx, cli, snapshot_cli, enforces_auth):
    app = ctx.openapi.make_flask_app(ITEM_WITH_API_KEY, components=API_KEY_SCHEME)

    @app.route("/items/<int:item_id>")
    def item(item_id):
        if enforces_auth and request.headers.get("X-API-Key") != "secret":
            return redirect(f"/login?next=/items/{item_id}")
        return jsonify({"id": item_id})

    @app.route("/login")
    def login():
        return "<!doctype html><title>Sign in</title>", 200, {"Content-Type": "text/html"}

    assert (
        cli.run_openapi_app(app, "-c", "ignored_auth", "--phases=fuzzing", "--mode=positive", "--max-examples=3")
        == snapshot_cli
    )


def test_invalid_path_parameter_missing_the_route(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(ITEM_WITH_API_KEY, components=API_KEY_SCHEME)

    @app.route("/items/<int:item_id>")
    def item(item_id):
        if "X-API-Key" not in request.headers:
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"id": item_id})

    @app.route("/items/<path:rest>")
    def catch_all(rest):
        return "<!doctype html><title>App</title>", 200, {"Content-Type": "text/html"}

    assert (
        cli.run_openapi_app(app, "-c", "ignored_auth", "--phases=coverage", "--mode=negative", "--max-examples=10")
        == snapshot_cli
    )


def test_explicit_api_key_header_in_other_case_cli(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(ITEM_WITH_API_KEY, components=API_KEY_SCHEME)

    @app.route("/items/<int:item_id>")
    def item(item_id):
        if request.headers.get("X-API-Key") != "secret":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"id": item_id})

    assert (
        cli.run_openapi_app(
            app,
            "-H",
            "x-api-key: secret",
            "-c",
            "ignored_auth",
            "--phases=coverage,fuzzing",
            "--mode=positive",
            "--max-examples=3",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("source", ["case", "call"])
def test_explicit_api_key_header_in_other_case(source):
    app = FastAPI()
    api_key = APIKeyHeader(name="X-API-Key", auto_error=False)

    @app.get("/", responses={200: {"model": {}}, 401: {"model": {}}})
    def root(credentials: Annotated[str | None, Security(api_key)]):
        if credentials != "secret":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        return {"message": "OK"}

    headers = {"x-api-key": "secret"}
    operation = schemathesis.openapi.from_asgi("/openapi.json", app)["/"]["GET"]
    if source == "case":
        operation.Case(headers=headers).call_and_validate(session=ASGIClient(app), checks=[ignored_auth])
    else:
        operation.Case().call_and_validate(session=ASGIClient(app), headers=headers, checks=[ignored_auth])
