from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
from fastapi import FastAPI, Request
from flask import jsonify, redirect, request
from requests.auth import HTTPBasicAuth

import schemathesis
from schemathesis.core.mutations import OperatorKind
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation import GenerationMode
from schemathesis.generation.meta import (
    CaseMetadata,
    ComponentInfo,
    CoveragePhaseData,
    CoverageScenario,
    FuzzingPhaseData,
    GenerationInfo,
    PhaseInfo,
    TestPhase,
    negated_parameters,
)
from schemathesis.specs.openapi.checks import negative_data_rejection, positive_data_acceptance
from schemathesis.specs.openapi.negative.mutations import Mutation, MutationChannel
from schemathesis.transport.prepare import get_removed_cookies, get_removed_headers
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import run_given


def _build_meta(phase_data, *, location=ParameterLocation.HEADER, mode=GenerationMode.NEGATIVE):
    phase = TestPhase.COVERAGE if isinstance(phase_data, CoveragePhaseData) else TestPhase.FUZZING
    return CaseMetadata(
        generation=GenerationInfo(time=0.0, mode=mode),
        components={location: ComponentInfo(mode=mode)},
        phase=PhaseInfo(name=phase, data=phase_data),
    )


def _fuzzing_data(**overrides):
    return FuzzingPhaseData(
        **{
            "description": None,
            "parameter": None,
            "parameter_location": ParameterLocation.HEADER,
            "location": "",
            "mutations": (),
            **overrides,
        }
    )


def _mutation(**overrides):
    return Mutation(
        **{
            "path": (),
            "parameter_location": ParameterLocation.HEADER,
            "schema_pointer": "",
            "channel": MutationChannel.SCHEMA,
            "keywords": ("required",),
            "original_value": None,
            "new_value": None,
            **overrides,
        }
    )


def test_negate_required_with_multiple_headers_excludes_omitted(case_factory):
    # `len(required) > 1` sets parameter=None; the original list is needed to know which header was dropped.
    mutation = _mutation(
        operator=OperatorKind.NEGATE_CONSTRAINTS, parameter=None, original_value=["Authorization", "X-Custom"]
    )
    meta = _build_meta(_fuzzing_data(mutations=(mutation,)))
    case = case_factory(headers={"X-Custom": "x"}, _meta=meta)
    assert get_removed_headers(case) == ["Authorization"]


def test_nested_header_mutation_does_not_drop_unrelated_headers(case_factory):
    # A nested property named "Authorization" must not shadow the real top-level header.
    mutation = _mutation(
        path=("X-Token",),
        schema_pointer="/properties/X-Token/properties/Authorization",
        operator=OperatorKind.REMOVE_REQUIRED_PROPERTY,
        parameter="Authorization",
    )
    meta = _build_meta(
        _fuzzing_data(
            parameter="Authorization", location="/properties/X-Token/properties/Authorization", mutations=(mutation,)
        )
    )
    case = case_factory(headers={"X-Token": '{"value": "x"}', "Authorization": "Bearer real"}, _meta=meta)
    assert get_removed_headers(case) == []


def test_no_meta_returns_empty(case_factory):
    assert get_removed_headers(case_factory(_meta=None)) == []


def test_positive_mode_returns_empty(case_factory):
    # Positive cases must keep all default/session headers.
    meta = _build_meta(_fuzzing_data(parameter="Authorization"), mode=GenerationMode.POSITIVE)
    assert get_removed_headers(case_factory(_meta=meta)) == []


def test_non_header_location_returns_empty(case_factory):
    meta = _build_meta(
        _fuzzing_data(parameter="page", parameter_location=ParameterLocation.QUERY, location="/properties/page"),
        location=ParameterLocation.QUERY,
    )
    assert get_removed_headers(case_factory(_meta=meta)) == []


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [("X-Token", ["X-Token"]), (None, [])],
    ids=["named", "unnamed"],
)
def test_coverage_missing_parameter(case_factory, parameter, expected):
    meta = _build_meta(
        CoveragePhaseData(
            scenario=CoverageScenario.MISSING_PARAMETER,
            description="missing",
            location="",
            parameter=parameter,
            parameter_location=ParameterLocation.HEADER,
        ),
    )
    assert get_removed_headers(case_factory(_meta=meta)) == expected


def test_negate_constraints_without_required_keyword_excludes_nothing(case_factory):
    # Pattern negation sends a violating value, so the header must stay.
    mutation = _mutation(operator=OperatorKind.NEGATE_CONSTRAINTS, keywords=("pattern",), parameter="X-Token")
    meta = _build_meta(_fuzzing_data(parameter="X-Token", mutations=(mutation,)))
    assert get_removed_headers(case_factory(headers={"X-Token": "bad"}, _meta=meta)) == []


def test_remove_required_property_excludes_named_header(case_factory):
    mutation = _mutation(
        schema_pointer="/properties/X-Token", operator=OperatorKind.REMOVE_REQUIRED_PROPERTY, parameter="X-Token"
    )
    meta = _build_meta(_fuzzing_data(parameter="X-Token", location="/properties/X-Token", mutations=(mutation,)))
    assert get_removed_headers(case_factory(headers={}, _meta=meta)) == ["X-Token"]


def _required_negated(location, *names, path=()):
    return _mutation(
        path=path,
        parameter_location=location,
        operator=OperatorKind.NEGATE_CONSTRAINTS,
        parameter=names[0] if len(names) == 1 else None,
        original_value=list(names),
    )


COOKIE_NEGATED = _required_negated(ParameterLocation.COOKIE, "login")
SEVERAL_COOKIES_NEGATED = _required_negated(ParameterLocation.COOKIE, "login", "theme")
NESTED_PROPERTY_NEGATED = _required_negated(ParameterLocation.COOKIE, "login", path=("theme",))
QUERY_NEGATED = _required_negated(ParameterLocation.QUERY, "login")


def _missing_in_coverage(location, parameter):
    return CoveragePhaseData(
        scenario=CoverageScenario.MISSING_PARAMETER,
        description="missing",
        location="",
        parameter=parameter,
        parameter_location=location,
    )


def _logged_in_session(domain=""):
    session = requests.Session()
    session.cookies.set("login", "valid", domain=domain)
    return session


def _connect_over_network(app, app_runner):
    return schemathesis.openapi.from_url(app_runner.openapi_url(app)), _logged_in_session()


def _connect_to_wsgi_app(app, app_runner):
    return schemathesis.openapi.from_wsgi("/openapi.json", app), _logged_in_session()


def _connect_with_flask_client(app, app_runner):
    client = app.test_client()
    client.set_cookie("login", "valid")
    return schemathesis.openapi.from_wsgi("/openapi.json", app), client


CLIENTS = pytest.mark.parametrize(
    "connect",
    [_connect_over_network, _connect_to_wsgi_app, _connect_with_flask_client],
    ids=["network-session", "wsgi-session", "flask-client"],
)


@pytest.mark.parametrize(
    ("phase_data", "login"),
    [
        (_fuzzing_data(parameter_location=ParameterLocation.COOKIE, mutations=(COOKIE_NEGATED,)), {}),
        (_fuzzing_data(parameter_location=None, mutations=(QUERY_NEGATED, COOKIE_NEGATED)), {}),
        (_fuzzing_data(parameter_location=ParameterLocation.COOKIE, mutations=(SEVERAL_COOKIES_NEGATED,)), {}),
        (_missing_in_coverage(ParameterLocation.COOKIE, "login"), {}),
        (_missing_in_coverage(ParameterLocation.QUERY, "login"), {"login": "valid"}),
        (
            _fuzzing_data(parameter_location=ParameterLocation.COOKIE, mutations=(NESTED_PROPERTY_NEGATED,)),
            {"login": "valid"},
        ),
        (
            _fuzzing_data(parameter_location=ParameterLocation.QUERY, mutations=(QUERY_NEGATED,)),
            {"login": "valid"},
        ),
    ],
    ids=["cookie", "cookie-and-query", "several-cookies", "coverage", "query-in-coverage", "nested-property", "query"],
)
@CLIENTS
def test_client_does_not_send_its_login_in_place_of_removed_cookie(ctx, app_runner, connect, phase_data, login):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.cookies.to_dict())
        return jsonify({})

    schema, client = connect(app, app_runner)
    operation = schema["/me"]["GET"]
    case = operation.Case(cookies={"theme": "dark"}, _meta=_build_meta(phase_data, location=ParameterLocation.COOKIE))

    case.call(session=client)
    case.call(session=client, cookies={"login": "passed"})
    operation.Case().call(session=client, headers={"Cookie": "login=passed"})
    operation.Case().call(session=client)

    assert sent == [
        {"theme": "dark", **login},
        {"theme": "dark", "login": "passed"},
        {"login": "passed"},
        {"login": "valid"},
    ]


def test_present_cookie_is_not_removed(case_factory):
    meta = _build_meta(_fuzzing_data(mutations=(SEVERAL_COOKIES_NEGATED,)), location=ParameterLocation.COOKIE)
    assert get_removed_cookies(case_factory(cookies={"theme": "dark"}, _meta=meta)) == ["login"]


TRANSPORTS = pytest.mark.parametrize("transport", ["network", "wsgi"])


def _load(app, app_runner, transport):
    if transport == "network":
        return schemathesis.openapi.from_url(app_runner.openapi_url(app))
    return schemathesis.openapi.from_wsgi("/openapi.json", app)


@TRANSPORTS
def test_negative_data_rejection_with_valid_header_kept_in_session(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [
                        {
                            "name": "X-Token",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string", "pattern": "^good"},
                        }
                    ],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Invalid token"}},
                }
            }
        }
    )

    @app.route("/me")
    def me():
        return jsonify({}), 200 if request.headers.get("X-Token", "").startswith("good") else 400

    operation = _load(app, app_runner, transport)["/me"]["GET"]
    session = requests.Session()
    session.headers["X-Token"] = "good-session"
    sent_with_token = []

    def check(case):
        sent_with_token.append("X-Token" in case.headers)
        case.call_and_validate(session=session, checks=[negative_data_rejection])

    run_given(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=20, derandomize=True)(check)
    assert any(sent_with_token)


@TRANSPORTS
@pytest.mark.parametrize(
    ("declared", "headers", "auth"),
    [
        ("x-api-key", {"X-API-Key": "valid"}, None),
        ("cookie", {"Cookie": "login=valid"}, None),
        ("authorization", {}, ("user", "secret")),
        ("authorization", {}, HTTPBasicAuth("user", "secret")),
    ],
    ids=["session-header", "session-cookie-header", "session-auth", "session-auth-object"],
)
def test_session_does_not_send_left_out_header_declared_in_another_case(
    ctx, app_runner, transport, declared, headers, auth
):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.headers.get(declared))
        return jsonify({})

    session = requests.Session()
    session.headers.update(headers)
    session.auth = auth
    meta = _build_meta(_missing_in_coverage(ParameterLocation.HEADER, declared), location=ParameterLocation.HEADER)
    case = _load(app, app_runner, transport)["/me"]["GET"].Case(_meta=meta)

    case.call(session=session)

    assert sent == [None]
    assert session.auth == auth


@TRANSPORTS
def test_login_in_session_does_not_repair_negative_cases(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "tenant", {"type": "string", "minLength": 2})],
                    "security": [{"basic": []}],
                    "responses": {"200": {"description": "OK"}, "4XX": {"description": "Rejected"}},
                }
            }
        },
        components={"securitySchemes": {"basic": {"type": "http", "scheme": "basic"}}},
    )
    rejected = set()

    @app.route("/me")
    def me():
        if request.authorization is None:
            rejected.add("login")
            return jsonify({}), 401
        if len(request.args.get("tenant", "")) < 2:
            rejected.add("tenant")
            return jsonify({}), 400
        return jsonify({})

    operation = _load(app, app_runner, transport)["/me"]["GET"]
    session = requests.Session()
    session.auth = HTTPBasicAuth("user", "secret")
    session.params = {"tenant": "acme"}

    for case in collect_cases(operation, GenerationMode.NEGATIVE):
        case.call_and_validate(session=session, checks=[negative_data_rejection])

    assert rejected == {"login", "tenant"}


def _invalid_value(*path):
    return _mutation(path=path, operator=OperatorKind.CHANGE_TYPE, keywords=("type",), parameter=path[-1])


def _invalid_in_coverage(parameter):
    return CoveragePhaseData(
        scenario=CoverageScenario.INVALID_PATTERN,
        description="invalid",
        location="",
        parameter=parameter,
        parameter_location=ParameterLocation.HEADER,
    )


@pytest.mark.parametrize("source", ["url", "netrc"])
def test_login_of_host_does_not_repair_negative_authorization_header(ctx, app_runner, monkeypatch, tmp_path, source):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [
                        {
                            "in": "header",
                            "name": "Authorization",
                            "required": True,
                            "schema": {"type": "string", "minLength": 5},
                        }
                    ],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        }
    )

    @app.route("/me")
    def me():
        return jsonify({}), 200 if request.headers.get("Authorization") == "Basic dXNlcjpwYXNz" else 401

    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login user password pass\n" if source == "netrc" else "")
    monkeypatch.setenv("NETRC", str(netrc))
    operation = _load(app, app_runner, "network")["/me"]["GET"]
    base_url = operation.base_url
    if source == "url":
        base_url = base_url.replace("://", "://user:pass@")
    left_out = []
    for case in collect_cases(operation, GenerationMode.NEGATIVE):
        if ("Authorization", ParameterLocation.HEADER) in negated_parameters(case.meta):
            left_out.append("Authorization" not in case.headers)
            case.call_and_validate(base_url=base_url, checks=[negative_data_rejection])

    assert set(left_out) == {True, False}


@TRANSPORTS
@pytest.mark.parametrize(
    ("phase_data", "mode", "token"),
    [
        (_fuzzing_data(mutations=(_invalid_value("X-Token"),)), GenerationMode.NEGATIVE, "own"),
        (_fuzzing_data(mutations=(_invalid_value("X-Token", "id"),)), GenerationMode.NEGATIVE, "own"),
        (_invalid_in_coverage("X-Token"), GenerationMode.NEGATIVE, "own"),
        # A property inside another header shares the name.
        (_fuzzing_data(mutations=(_invalid_value("X-Team", "X-Token"),)), GenerationMode.NEGATIVE, "session"),
        (_invalid_in_coverage("X-Team"), GenerationMode.NEGATIVE, "session"),
        (_fuzzing_data(), GenerationMode.POSITIVE, "session"),
    ],
    ids=["fuzzing", "nested", "coverage", "property-of-other-header", "other-header-in-coverage", "valid"],
)
def test_session_header_replaces_only_valid_values(ctx, app_runner, transport, phase_data, mode, token):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.headers["X-Token"])
        return jsonify({})

    session = requests.Session()
    session.headers["x-token"] = "session"
    operation = _load(app, app_runner, transport)["/me"]["GET"]
    case = operation.Case(headers={"X-Token": "own"}, _meta=_build_meta(phase_data, mode=mode))

    case.call(session=session)
    case.call(session=session, headers={"x-token": "passed"})

    assert sent == [token, "passed"]
    assert session.headers["x-token"] == "session"


@TRANSPORTS
@pytest.mark.parametrize("auth", [("user", "pass"), HTTPBasicAuth("user", "pass")], ids=["tuple", "object"])
@pytest.mark.parametrize(
    ("phase_data", "mode", "expected"),
    [
        (_fuzzing_data(mutations=(_invalid_value("authorization"),)), GenerationMode.NEGATIVE, "own"),
        (_invalid_in_coverage("Authorization"), GenerationMode.NEGATIVE, "own"),
        (_invalid_in_coverage("X-Team"), GenerationMode.NEGATIVE, "Basic dXNlcjpwYXNz"),
        (_fuzzing_data(), GenerationMode.POSITIVE, "Basic dXNlcjpwYXNz"),
    ],
    ids=["fuzzing", "coverage", "other-header", "valid"],
)
def test_login_in_session_replaces_only_valid_authorization_header(
    ctx, app_runner, transport, auth, phase_data, mode, expected
):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.headers["Authorization"])
        return jsonify({})

    session = requests.Session()
    session.auth = auth
    operation = _load(app, app_runner, transport)["/me"]["GET"]
    case = operation.Case(headers={"Authorization": "own"}, _meta=_build_meta(phase_data, mode=mode))

    case.call(session=session)
    case.call(session=session, auth=("passed", "pass"))

    assert sent == [expected, "Basic cGFzc2VkOnBhc3M="]
    assert session.auth == auth


@TRANSPORTS
def test_client_keeps_login_received_in_place_of_removed_cookie(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.cookies.to_dict())
        response = jsonify({})
        if "login" not in request.cookies:
            response.set_cookie("login", f"login-{len(sent)}")
        return response

    client = requests.Session() if transport == "network" else app.test_client()
    operation = _load(app, app_runner, transport)["/me"]["GET"]
    meta = _build_meta(_missing_in_coverage(ParameterLocation.COOKIE, "login"), location=ParameterLocation.COOKIE)

    operation.Case().call(session=client)
    operation.Case(cookies={"theme": "dark"}, _meta=meta).call(session=client)
    operation.Case().call(session=client)

    assert sent == [{}, {"theme": "dark"}, {"login": "login-2"}]


def _load_recording_cookies(ctx, respond):
    paths = ["/me", "/redirect"]
    app = ctx.openapi.make_flask_app({path: {"get": {"responses": {"200": {"description": "OK"}}}} for path in paths})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.headers.get("Cookie"))
        return respond(jsonify({}))

    @app.route("/redirect")
    def redirect_to_me():
        sent.append(request.headers.get("Cookie"))
        return respond(redirect("/me"))

    return ctx.openapi.load_app_schema(app), sent


LOGIN_REPLACED_FOR_ONE_CALL = pytest.mark.parametrize(
    ("case_arguments", "call_arguments", "expected"),
    [
        ({"cookies": {"login": "own"}}, {}, "login=own"),
        ({}, {"cookies": {"login": "passed"}}, "login=passed"),
        (
            {
                "_meta": _build_meta(
                    _missing_in_coverage(ParameterLocation.COOKIE, "login"), location=ParameterLocation.COOKIE
                )
            },
            {},
            None,
        ),
    ],
    ids=["set-on-case", "call-argument", "removed"],
)


@pytest.mark.parametrize(
    ("response_cookie", "kept"),
    [({}, "login=valid"), ({"value": "renewed"}, "login=renewed"), ({"max_age": 0}, None)],
    ids=["same-login", "new-login", "logout"],
)
@LOGIN_REPLACED_FOR_ONE_CALL
def test_login_set_by_server_is_replaced_for_one_call(
    ctx, case_arguments, call_arguments, expected, response_cookie, kept
):
    def respond(response):
        if response_cookie:
            response.set_cookie("login", **response_cookie)
        return response

    schema, sent = _load_recording_cookies(ctx, respond)
    session = _logged_in_session("127.0.0.1")
    operation = schema["/me"]["GET"]

    operation.Case(**case_arguments).call(session=session, **call_arguments)
    operation.Case().call(session=session)

    assert sent == [expected, kept]


@pytest.mark.parametrize("domain", ["127.0.0.1", ""], ids=["server-host", "any-host"])
@LOGIN_REPLACED_FOR_ONE_CALL
def test_login_in_session_stays_replaced_after_redirect(ctx, case_arguments, call_arguments, expected, domain):
    schema, sent = _load_recording_cookies(ctx, lambda response: response)
    session = _logged_in_session(domain)

    schema["/redirect"]["GET"].Case(**case_arguments).call(session=session, **call_arguments)
    schema["/me"]["GET"].Case().call(session=session)

    assert sent == [expected, expected, "login=valid"]


INVALID_COOKIE = _mutation(
    path=("login",),
    parameter_location=ParameterLocation.COOKIE,
    operator=OperatorKind.CHANGE_TYPE,
    keywords=("type",),
    parameter="login",
)


@TRANSPORTS
@pytest.mark.parametrize("source", ["passed", "session", "case"])
@pytest.mark.parametrize(
    ("phase_data", "cookies", "expected"),
    [
        (_missing_in_coverage(ParameterLocation.COOKIE, "login"), {}, {}),
        (_fuzzing_data(parameter_location=ParameterLocation.COOKIE, mutations=(COOKIE_NEGATED,)), {}, {}),
        (
            _fuzzing_data(parameter_location=ParameterLocation.COOKIE, mutations=(INVALID_COOKIE,)),
            {"login": "0"},
            {"login": "0"},
        ),
        (_missing_in_coverage(ParameterLocation.QUERY, "login"), {"login": "own"}, {"login": "valid"}),
    ],
    ids=["left-out-in-coverage", "left-out-in-fuzzing", "invalid", "other-location"],
)
def test_cookie_header_does_not_repair_negative_cookies(
    ctx, app_runner, transport, source, phase_data, cookies, expected
):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.cookies.to_dict())
        return jsonify({})

    headers = {"Cookie": "login=valid; theme=dark"}
    session = requests.Session()
    if source == "session":
        session.headers.update(headers)
    case = _load(app, app_runner, transport)["/me"]["GET"].Case(
        cookies=cookies,
        headers=headers if source == "case" else {},
        _meta=_build_meta(phase_data, location=ParameterLocation.COOKIE),
    )

    case.call(session=session, headers=headers if source == "passed" else None)

    assert sent == [{**expected, "theme": "dark"}]


@TRANSPORTS
def test_passed_cookie_header_sent_over_session_one(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/me")
    def me():
        return jsonify(request.cookies)

    session = requests.Session()
    session.headers["cookie"] = "login=session"
    case = _load(app, app_runner, transport)["/me"]["GET"].Case()

    assert case.call(session=session, headers={"Cookie": "login=passed"}).json() == {"login": "passed"}


@TRANSPORTS
def test_cookie_header_set_by_hook_sent_over_passed_one(ctx, app_runner, transport):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/me")
    def me():
        return jsonify(request.cookies)

    @schemathesis.hook
    def before_call(context, case, kwargs):
        kwargs["headers"] = {"cookie": "login=hook"}

    case = _load(app, app_runner, transport)["/me"]["GET"].Case()

    assert case.call(headers={"Cookie": "login=passed"}).json() == {"login": "hook"}


@TRANSPORTS
@pytest.mark.parametrize(
    ("mode", "cookie_header"),
    [(GenerationMode.POSITIVE, "login=valid"), (GenerationMode.NEGATIVE, "login=valid; lang=en")],
    ids=["valid", "invalid"],
)
def test_configured_cookie_header_with_correct_server(ctx, app_runner, transport, mode, cookie_header):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("cookie", "login", {"type": "string", "minLength": 2}),
                        ctx.openapi.parameter("cookie", "lang", {"enum": ["en", "de"]}),
                    ],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Invalid cookies"}},
                }
            }
        }
    )
    sent = []

    @app.route("/me")
    def me():
        login = request.cookies.get("login", "")
        sent.append(login)
        is_valid = len(login) >= 2 and request.cookies.get("lang") in ("en", "de")
        return jsonify({}), 200 if is_valid else 400

    schema = _load(app, app_runner, transport)
    headers = {"Cookie": cookie_header}
    schema.config.update(headers=headers)
    operation = schema["/me"]["GET"]

    def check(case):
        case.call_and_validate(headers=headers, checks=[negative_data_rejection, positive_data_acceptance])

    run_given(operation.as_strategy(generation_mode=mode), max_examples=20, derandomize=True)(check)
    assert "valid" in sent


def test_session_auth_object_is_not_sent_to_asgi_app_in_place_of_left_out_header():
    meta = _build_meta(
        _missing_in_coverage(ParameterLocation.HEADER, "Authorization"), location=ParameterLocation.HEADER
    )
    operation = _load_asgi_echo()["/me"]["GET"]
    session = requests.Session()
    session.auth = HTTPBasicAuth("user", "secret")

    assert operation.Case(_meta=meta).call(session=session).json()["authorization"] is None
    assert operation.Case().call(session=session).json()["authorization"] is not None


def test_requests_auth_does_not_repair_negative_authorization_header(ctx, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/me": {
                "get": {
                    "parameters": [
                        {"in": "header", "name": "Authorization", "required": True, "type": "string", "maxLength": 40}
                    ],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        version="2.0",
    )

    @app.route("/api/me")
    def me():
        return jsonify({}), 200 if request.headers.get("Authorization") == "Basic dXNlcjpwYXNz" else 401

    schema = _load(app, app_runner, "network")
    schema.auth.set_from_requests(HTTPBasicAuth("user", "pass"))
    statuses = {}
    for mode in (GenerationMode.POSITIVE, GenerationMode.NEGATIVE):
        statuses[mode] = {
            case.call_and_validate(checks=[negative_data_rejection]).status_code
            for case in collect_cases(schema["/me"]["GET"], mode)
            if mode == GenerationMode.POSITIVE
            or ("Authorization", ParameterLocation.HEADER) in negated_parameters(case.meta)
        }

    assert statuses == {GenerationMode.POSITIVE: {200}, GenerationMode.NEGATIVE: {401}}


LEFT_OUT_IN_COVERAGE = _build_meta(
    _missing_in_coverage(ParameterLocation.QUERY, "tenant"), location=ParameterLocation.QUERY
)
LEFT_OUT_IN_FUZZING = _build_meta(
    _fuzzing_data(
        parameter_location=ParameterLocation.QUERY,
        mutations=(_required_negated(ParameterLocation.QUERY, "tenant", "q"),),
    ),
    location=ParameterLocation.QUERY,
)


def _load_asgi_echo():
    asgi_app = FastAPI()

    @asgi_app.get("/me")
    def me(request: Request):
        return {"query": dict(request.query_params), "authorization": request.headers.get("Authorization")}

    return schemathesis.openapi.from_asgi("/openapi.json", asgi_app)


@pytest.mark.parametrize("transport", ["network", "asgi", "wsgi"])
@pytest.mark.parametrize(
    ("case_arguments", "call_arguments", "expected"),
    [
        ({}, {}, {"tenant": "session", "page": "1"}),
        ({"query": {"tenant": "own", "q": "a"}}, {}, {"tenant": "own", "page": "1", "q": "a"}),
        ({}, {"params": {"tenant": "passed"}}, {"tenant": "passed", "page": "1"}),
        ({}, {"params": {"tenant": None}}, {"page": "1"}),
        ({}, {"params": "tenant=passed"}, {"tenant": "passed"}),
        ({}, {"params": ""}, {"tenant": "session", "page": "1"}),
        ({"_meta": LEFT_OUT_IN_COVERAGE}, {}, {"page": "1"}),
        ({"_meta": LEFT_OUT_IN_FUZZING}, {}, {"page": "1"}),
        ({"_meta": LEFT_OUT_IN_COVERAGE}, {"params": {"tenant": "passed"}}, {"tenant": "passed", "page": "1"}),
    ],
    ids=[
        "added",
        "set-on-case",
        "call-argument",
        "removed-with-none",
        "query-string",
        "empty-query-string",
        "left-out-in-coverage",
        "left-out-in-fuzzing",
        "left-out-and-call-argument",
    ],
)
def test_session_params(ctx, app_runner, transport, case_arguments, call_arguments, expected):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/me")
    def me():
        return jsonify(query=request.args)

    if transport == "asgi":
        schema = _load_asgi_echo()
    else:
        schema = _load(app, app_runner, transport)
    params = {"tenant": "session", "page": 1}
    session = requests.Session()
    session.params = dict(params)

    response = schema["/me"]["GET"].Case(**case_arguments).call(session=session, **call_arguments)

    assert response.json()["query"] == expected
    assert dict(parse_qsl(urlsplit(response.request.url).query)) == expected
    assert session.params == params
