import pytest
import requests
from flask import jsonify, request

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
)
from schemathesis.specs.openapi.checks import negative_data_rejection
from schemathesis.specs.openapi.negative.mutations import Mutation, MutationChannel
from schemathesis.transport.prepare import get_exclude_headers, get_removed_cookies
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
    assert get_exclude_headers(case) == ["Authorization"]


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
    assert get_exclude_headers(case) == []


def test_no_meta_returns_empty(case_factory):
    assert get_exclude_headers(case_factory(_meta=None)) == []


def test_positive_mode_returns_empty(case_factory):
    # Positive cases must keep all default/session headers.
    meta = _build_meta(_fuzzing_data(parameter="Authorization"), mode=GenerationMode.POSITIVE)
    assert get_exclude_headers(case_factory(_meta=meta)) == []


def test_non_header_location_returns_empty(case_factory):
    meta = _build_meta(
        _fuzzing_data(parameter="page", parameter_location=ParameterLocation.QUERY, location="/properties/page"),
        location=ParameterLocation.QUERY,
    )
    assert get_exclude_headers(case_factory(_meta=meta)) == []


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
    assert get_exclude_headers(case_factory(_meta=meta)) == expected


def test_negate_constraints_without_required_keyword_excludes_nothing(case_factory):
    # Pattern negation sends a violating value, so the header must stay.
    mutation = _mutation(operator=OperatorKind.NEGATE_CONSTRAINTS, keywords=("pattern",), parameter="X-Token")
    meta = _build_meta(_fuzzing_data(parameter="X-Token", mutations=(mutation,)))
    assert get_exclude_headers(case_factory(headers={"X-Token": "bad"}, _meta=meta)) == []


def test_remove_required_property_excludes_named_header(case_factory):
    mutation = _mutation(
        schema_pointer="/properties/X-Token", operator=OperatorKind.REMOVE_REQUIRED_PROPERTY, parameter="X-Token"
    )
    meta = _build_meta(_fuzzing_data(parameter="X-Token", location="/properties/X-Token", mutations=(mutation,)))
    assert get_exclude_headers(case_factory(headers={}, _meta=meta)) == ["X-Token"]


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
def test_wsgi_client_does_not_send_its_login_in_place_of_removed_cookie(ctx, phase_data, login):
    app = ctx.openapi.make_flask_app({"/me": {"get": {"responses": {"200": {"description": "OK"}}}}})
    sent = []

    @app.route("/me")
    def me():
        sent.append(request.cookies.to_dict())
        return jsonify({})

    client = app.test_client()
    client.set_cookie("login", "valid")
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/me"]["GET"]
    case = operation.Case(cookies={"theme": "dark"}, _meta=_build_meta(phase_data, location=ParameterLocation.COOKIE))

    case.call(session=client)
    case.call(session=client, cookies={"login": "passed"})
    client.get("/me")

    assert sent == [{"theme": "dark", **login}, {"theme": "dark", "login": "passed"}, {"login": "valid"}]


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
    [("x-api-key", {"X-API-Key": "valid"}, None), ("authorization", {}, ("user", "secret"))],
    ids=["session-header", "session-auth"],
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
