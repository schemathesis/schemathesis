from __future__ import annotations

import asyncio
import itertools
import json
import os
import threading
import time
from collections import Counter
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from flask import Flask, jsonify, redirect, request

import schemathesis
from schemathesis.auths import AuthContext
from schemathesis.core.cache import Manifest, write
from schemathesis.core.cache.models import FORMAT_VERSION
from schemathesis.core.errors import LoaderError
from schemathesis.core.time_budget import BudgetExpired, TimeBudget
from schemathesis.specs.openapi.object_authorization import apply_as
from schemathesis.wfc.converter import wfc_to_auth_provider
from schemathesis.wfc.errors import WFCLoginError, WFCTokenExtractionError, WFCValidationError
from schemathesis.wfc.escalation import escalating_provider, identity_assignments, restore_identity_assignments
from schemathesis.wfc.loader import load_from_dict
from schemathesis.wfc.providers import LoginEndpointAuthProvider
from test.apps.catalog.openapi import wfc as wfc_apps
from test.apps.catalog.openapi.wfc import WFC_PASSWORD, WFC_SESSION, WFC_TOKEN, WFC_USERNAME
from test.apps.fragments.schemas import linked_users
from test.utils import allure_results, load_ndjson, refusing_url

CREDENTIALS = {
    "username": WFC_USERNAME,
    "password": WFC_PASSWORD,
    "usernameField": "username",
    "passwordField": "password",
}


def _write(tmp_path, doc, *, name="auth.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc) if name.endswith(".json") else doc)
    return str(path)


def _login_document(login):
    return {"auth": [{"name": "u", "loginEndpointAuth": login}]}


def _write_login(tmp_path, login):
    return _write(tmp_path, _login_document(login))


def _token(**overrides):
    return {
        "extractFrom": "body",
        "extractSelector": "/access_token",
        "sendIn": "header",
        "sendName": "Authorization",
        "sendTemplate": "Bearer {token}",
        **overrides,
    }


def _login(*, token=None, **overrides):
    block = {"verb": "POST", "endpoint": "/api/login", "contentType": "application/json", "payloadUserPwd": CREDENTIALS}
    if token is not None:
        block["token"] = token
    block.update(overrides)
    return block


def _header(call, name):
    return next((v for k, v in call.headers.items() if k.lower() == name.lower()), None)


def _protected_calls(api):
    calls = api.calls_to("/api/protected")
    assert calls, "engine never called the protected endpoint"
    return calls


def _run_wfc(cli, api, path, *args, max_examples=5, **wfc):
    return cli.run(
        api.schema_url,
        f"--max-examples={max_examples}",
        *args,
        config={"auth": {"wfc": {"path": path, **wfc}}},
    )


def test_wfc_user_requires_path(cli, tmp_path):
    schema = _write(
        tmp_path,
        {"openapi": "3.0.0", "info": {"title": "Test", "version": "1.0"}, "paths": {}},
        name="schema.json",
    )

    result = cli.run(schema, "--url=http://127.0.0.1", "--auth-wfc-user=bob")

    assert result.exit_code == 2
    assert result.stderr == (
        "Usage: schemathesis run [OPTIONS] LOCATION\n"
        "Try 'schemathesis run --help' for help.\n\n"
        "Error: --auth-wfc-user requires --auth-wfc or path under [auth.wfc]\n"
    )


def test_replay_wfc_user_requires_path(cli):
    result = cli.main("replay", "--auth-wfc-user=bob")

    assert result.exit_code == 2
    assert result.stderr == (
        "Usage: schemathesis replay [OPTIONS] [PATH]\n"
        "Try 'schemathesis replay --help' for help.\n\n"
        "Error: --auth-wfc-user requires --auth-wfc or path under [auth.wfc]\n"
    )


def test_wfc_fixed_headers_reach_requests(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    auth = _write(tmp_path, {"auth": [{"name": "u", "fixedHeaders": [{"name": "X-Api-Key", "value": "static"}]}]})

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "X-Api-Key") == "static" for c in _protected_calls(api))


def test_wfc_body_token_reaches_requests(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    auth = _write_login(tmp_path, _login(token=_token()))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_header_token_reaches_requests(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    token = _token(extractFrom="header", extractSelector="X-Auth-Token")
    auth = _write_login(tmp_path, _login(token=token))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_query_token_reaches_requests(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    token = _token(sendIn="query", sendName="token", sendTemplate="{token}")
    auth = _write_login(tmp_path, _login(token=token))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(c.query.get("token") == WFC_TOKEN for c in _protected_calls(api))


def test_wfc_number_token_coerced(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    token = _token(extractSelector="/number_token", sendName="X-Token", sendTemplate="{token}")
    auth = _write_login(tmp_path, _login(token=token))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "X-Token") == "42" for c in _protected_calls(api))


def test_wfc_login_without_token_falls_back_to_cookies(cli, ctx, tmp_path):
    # WFC requires neither `token` nor `expectCookies`; a header-based login returning a session is valid.
    api = ctx.openapi.apps.wfc_login()
    auth = _write_login(tmp_path, _login())

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(f"session={WFC_SESSION}" in (_header(c, "Cookie") or "") for c in _protected_calls(api))


def test_wfc_cookie_auth_reaches_requests(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    auth = _write_login(tmp_path, _login(expectCookies=True))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(f"session={WFC_SESSION}" in (_header(c, "Cookie") or "") for c in _protected_calls(api))


def test_wfc_form_encoded_login(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(), contentType="application/x-www-form-urlencoded")
    auth = _write_login(tmp_path, login)

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], "application/json"),
        (
            [{"name": "content-type", "value": "application/x-www-form-urlencoded"}],
            "application/x-www-form-urlencoded",
        ),
    ],
    ids=["undeclared", "form-in-headers"],
)
def test_wfc_login_without_content_type_field(cli, ctx, tmp_path, headers, expected):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(), headers=headers)
    del login["contentType"]
    auth = _write_login(tmp_path, login)

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert {_header(call, "Content-Type") for call in api.calls_to("/api/login")} == {expected}
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_payload_raw_login(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    raw = json.dumps({"username": WFC_USERNAME, "password": WFC_PASSWORD})
    login = {
        "verb": "POST",
        "endpoint": "/api/login",
        "contentType": "application/json",
        "payloadRaw": raw,
        "token": _token(),
    }
    auth = _write_login(tmp_path, login)

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_external_endpoint_url(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    login = {
        "verb": "POST",
        "externalEndpointURL": f"{api.base_url}/api/login",
        "contentType": "application/json",
        "payloadUserPwd": CREDENTIALS,
        "token": _token(),
    }
    auth = _write_login(tmp_path, login)

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


@pytest.mark.parametrize(
    ("cli_args", "wfc_config"),
    [
        (["--auth-wfc={path}", "--auth-wfc-user=bob"], None),
        (["--auth-wfc-user=bob"], {}),
        ([], {"user": "bob"}),
    ],
    ids=["cli-path-and-user", "config-path-cli-user", "config-path-and-user"],
)
def test_wfc_selects_named_user(cli, ctx, tmp_path, cli_args, wfc_config):
    api = ctx.openapi.apps.wfc_login()
    auth = _write(
        tmp_path,
        {
            "auth": [
                {"name": "alice", "fixedHeaders": [{"name": "X-Api-Key", "value": "alice-key"}]},
                {"name": "bob", "fixedHeaders": [{"name": "X-Api-Key", "value": "bob-key"}]},
            ]
        },
    )
    config = None if wfc_config is None else {"auth": {"wfc": {"path": auth, **wfc_config}}}

    result = cli.run(api.schema_url, "--max-examples=5", *(arg.format(path=auth) for arg in cli_args), config=config)
    assert result.exit_code == 0
    assert all(_header(c, "X-Api-Key") == "bob-key" for c in _protected_calls(api))


@pytest.mark.parametrize("value", ["static", "2024-01-15", "12:30", "yes"], ids=["text", "date", "time", "yes"])
def test_wfc_yaml_document(cli, ctx, tmp_path, value):
    api = ctx.openapi.apps.wfc_login()
    doc = f"auth:\n  - name: u\n    fixedHeaders:\n      - name: X-Api-Key\n        value: {value}\n"
    auth = _write(tmp_path, doc, name="auth.yaml")

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "X-Api-Key") == value for c in _protected_calls(api))


@pytest.mark.parametrize(
    ("selector", "match"),
    [
        ("/missing", "not found at json pointer"),
        ("/null_token", "is null"),
        ("/object_token", "not a string or primitive"),
    ],
    ids=["unresolvable", "null", "wrong-type"],
)
def test_wfc_body_token_extraction_errors(cli, ctx, tmp_path, selector, match):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(extractSelector=selector))
    auth = _write_login(tmp_path, login)

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert match in result.stdout.lower()


def test_wfc_header_token_missing(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(extractFrom="header", extractSelector="X-Absent"))
    auth = _write_login(tmp_path, login)

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "header 'x-absent' not found" in result.stdout.lower()


def test_wfc_login_custom_headers(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(), headers=[{"name": "X-Login", "value": "on"}])
    auth = _write_login(tmp_path, login)

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_login_non_2xx(cli, ctx, tmp_path):
    api = ctx.openapi.serve(wfc_apps.wfc_login_failing())
    auth = _write_login(tmp_path, _login(token=_token()))

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "500" in result.stdout


def test_wfc_login_waits_for_auth_server_to_start(cli, ctx, tmp_path):
    api = ctx.openapi.serve(wfc_apps.wfc_login_starting_up())
    auth = _write_login(tmp_path, _login(token=_token()))

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def test_wfc_login_body_not_json(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login_plain()
    auth = _write_login(tmp_path, _login(token=_token()))

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "not valid json" in result.stdout.lower()


def test_wfc_login_expects_cookies_but_none_returned(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login_plain()
    auth = _write_login(tmp_path, _login(expectCookies=True))

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "no cookies returned" in result.stdout.lower()


def test_wfc_unsupported_content_type(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    login = _login(token=_token(), contentType="application/xml")
    auth = _write_login(tmp_path, login)

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "unsupported content type" in result.stdout.lower()


def test_wfc_login_forwards_client_cert(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    cert = tmp_path / "client.pem"
    cert.write_text("dummy")
    auth = _write_login(tmp_path, _login(token=_token()))

    assert _run_wfc(cli, api, auth, f"--request-cert={cert}").exit_code == 0
    assert all(_header(c, "Authorization") == f"Bearer {WFC_TOKEN}" for c in _protected_calls(api))


def _provider_for(login):
    return wfc_to_auth_provider(load_from_dict(_login_document(login))[0])


def _logged_in_case(operation, login, *, app=None):
    provider = _provider_for(login)
    context = AuthContext(operation=operation, app=app)
    case = operation.Case()
    provider.set(case, provider.get(case, context), context)
    return case


def test_wfc_wsgi_login_applies_token():
    app = wfc_apps.wfc_login().server
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(token=_token()), app=app)
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


def test_wfc_wsgi_login_does_not_start_without_time_left(ctx):
    api = ctx.openapi.serve(wfc_apps.wfc_login())
    operation = schemathesis.openapi.from_wsgi("/openapi.json", api.wsgi_app)["/api/protected"]["GET"]
    operation.schema.time_budget = TimeBudget(limit=0)
    with pytest.raises(BudgetExpired):
        _logged_in_case(operation, _login(token=_token()), app=api.wsgi_app)
    assert api.calls_to("/api/login") == []


def test_wfc_wsgi_login_missing_header_lists_header_names():
    app = wfc_apps.wfc_login().server
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    provider = _provider_for(_login(token=_token(extractFrom="header", extractSelector="X-Absent")))
    context = AuthContext(operation=operation, app=app)
    with pytest.raises(WFCTokenExtractionError) as exc:
        provider.get(operation.Case(), context)
    assert str(exc.value) == (
        "Header 'X-Absent' not found in response. "
        "Available headers: 'Content-Type', 'Content-Length', 'X-Auth-Token', 'Set-Cookie'"
    )


def test_wfc_asgi_login_applies_token():
    app = FastAPI()

    @app.post("/api/login")
    def login(payload: dict) -> dict:
        return {"access_token": WFC_TOKEN}

    @app.get("/api/protected")
    def protected() -> dict:
        return {"ok": True}

    operation = schemathesis.openapi.from_asgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(token=_token()), app=app)
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


def test_wfc_http_login_goes_through_configured_proxy(ctx, app_runner):
    schema = ctx.openapi.load_schema({"/api/protected": {"get": {}}})
    schema.config.proxy = app_runner.openapi_url(wfc_apps.wfc_login().server, path="")
    operation = schema["/api/protected"]["GET"]
    with refusing_url() as url:
        schema.config.update(base_url=url)
        case = _logged_in_case(operation, _login(token=_token()))
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


def test_wfc_http_login_times_out_without_configured_timeout(ctx, silent_url):
    schema = ctx.openapi.load_schema({"/api/protected": {"get": {}}})
    operation = schema["/api/protected"]["GET"]
    provider = _provider_for(_login(token=_token()))
    schema.config.update(base_url=silent_url)
    with pytest.raises(WFCLoginError, match="Read timed out"):
        provider.get(operation.Case(), AuthContext(operation=operation, app=None))


def _redirect_login_app(ctx) -> Flask:
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        response = redirect("/api/protected", code=302)
        response.set_cookie("JSESSIONID", WFC_SESSION)
        return response

    @app.route("/api/protected", methods=["GET"])
    def protected() -> object:
        return jsonify({"ok": True})

    return app


def test_wfc_http_login_redirect_yields_cookies(ctx):
    # Form-login servers respond to a successful sign-in with a redirect that sets the session cookie.
    operation = ctx.openapi.load_app_schema(_redirect_login_app(ctx))["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(expectCookies=True))
    assert case.cookies == {"JSESSIONID": WFC_SESSION}


def test_wfc_wsgi_login_redirect_yields_cookies(ctx):
    app = _redirect_login_app(ctx)
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(expectCookies=True), app=app)
    assert case.cookies == {"JSESSIONID": WFC_SESSION}


def test_max_time_cuts_hanging_wfc_asgi_login(run_clock):
    app = FastAPI()

    @app.get("/api/protected")
    def protected() -> object:
        return {"ok": True}

    @app.post("/api/login")
    async def login() -> object:
        await asyncio.sleep(3)
        return {"access_token": WFC_TOKEN}

    operation = schemathesis.openapi.from_asgi("/openapi.json", app)["/api/protected"]["GET"]
    operation.schema.time_budget = TimeBudget(limit=0.5)
    with pytest.raises(BudgetExpired):
        _logged_in_case(operation, _login(token=_token()), app=app)


def test_wfc_asgi_login_redirect_yields_cookies():
    app = FastAPI()

    @app.post("/api/login")
    def login() -> RedirectResponse:
        response = RedirectResponse("/api/protected", status_code=302)
        response.set_cookie("JSESSIONID", WFC_SESSION)
        return response

    @app.get("/api/protected")
    def protected() -> dict:
        return {"ok": True}

    operation = schemathesis.openapi.from_asgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(expectCookies=True), app=app)
    assert case.cookies == {"JSESSIONID": WFC_SESSION}


@pytest.mark.parametrize(
    ("set_cookie", "expected"),
    [
        ("user[id]=1; Path=/", {"user[id]": "1"}),
        ("a@b=1; Path=/", {"a@b": "1"}),
        ("sid=1; Path=/; Priority=High", {"sid": "1"}),
    ],
    ids=["brackets-in-name", "at-sign-in-name", "unknown-attribute"],
)
def test_wfc_wsgi_cookie_login_reads_set_cookie_like_http(ctx, set_cookie, expected):
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        response = jsonify({})
        response.headers.add("Set-Cookie", set_cookie)
        return response

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(expectCookies=True), app=app)
    assert case.cookies == expected


def test_wfc_login_endpoint_is_resolved_against_the_server_root(ctx):
    app = ctx.openapi.make_flask_app(
        {"/protected": {"get": {}}},
        servers=[{"url": "/app"}],
    )

    @app.route("/app/login", methods=["POST"])
    def login() -> object:
        return jsonify({"access_token": WFC_TOKEN})

    @app.route("/app/protected", methods=["GET"])
    def protected() -> object:
        return jsonify({"ok": True})

    operation = ctx.openapi.load_app_schema(app)["/protected"]["GET"]
    case = _logged_in_case(operation, _login(token=_token(), endpoint="/app/login"))
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


def _bouncing_login_app(ctx) -> Flask:
    # Form-login servers hand out a session cookie on rejected credentials too, so only the target tells them apart.
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        response = redirect("/api/login?error", code=302)
        response.set_cookie("JSESSIONID", WFC_SESSION)
        return response

    return app


def test_wfc_http_login_redirect_back_to_login_is_rejected(ctx):
    operation = ctx.openapi.load_app_schema(_bouncing_login_app(ctx))["/api/protected"]["GET"]
    provider = _provider_for(_login(expectCookies=True))
    context = AuthContext(operation=operation, app=None)
    with pytest.raises(WFCLoginError, match="redirected back to the login endpoint"):
        provider.get(operation.Case(), context)


def test_wfc_wsgi_login_redirect_back_to_login_is_rejected(ctx):
    app = _bouncing_login_app(ctx)
    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    provider = _provider_for(_login(expectCookies=True))
    context = AuthContext(operation=operation, app=app)
    with pytest.raises(WFCLoginError, match="redirected back to the login endpoint"):
        provider.get(operation.Case(), context)


def test_wfc_external_login_redirect_back_to_login_is_rejected(ctx, app_runner):
    base_url = app_runner.openapi_url(_bouncing_login_app(ctx), path="")
    operation = schemathesis.openapi.from_url(f"{base_url}/openapi.json")["/api/protected"]["GET"]
    provider = _provider_for(
        {
            "verb": "POST",
            "externalEndpointURL": f"{base_url}/api/login",
            "contentType": "application/json",
            "payloadUserPwd": CREDENTIALS,
            "expectCookies": True,
        }
    )
    context = AuthContext(operation=operation, app=None)
    with pytest.raises(WFCLoginError, match="redirected back to the login endpoint"):
        provider.get(operation.Case(), context)


@pytest.mark.parametrize("location", [None, "http://a]b/x"], ids=["no-location", "malformed-location"])
def test_wfc_login_redirect_without_location_yields_cookies(ctx, location):
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})
    inner = app.wsgi_app

    # Werkzeug refuses to emit a Location that URL parsing rejects, so the login response is written raw.
    def wsgi_app(environ, start_response):
        if environ["PATH_INFO"] != "/api/login":
            return inner(environ, start_response)
        headers = [("Set-Cookie", f"JSESSIONID={WFC_SESSION}; Path=/")]
        if location is not None:
            headers.append(("Location", location))
        start_response("302 Found", headers)
        return [b""]

    app.wsgi_app = wsgi_app

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(expectCookies=True), app=app)
    assert case.cookies == {"JSESSIONID": WFC_SESSION}


@pytest.mark.parametrize("charset", ["bogus-xyz", "undefined"], ids=["unknown-charset", "undefined-codec"])
def test_wfc_http_login_bad_charset(ctx, charset):
    # A login endpoint declaring an unknown or broken charset must not crash the login request.
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login() -> tuple[str, int, dict]:
        return json.dumps({"access_token": WFC_TOKEN}), 200, {"Content-Type": f"application/json; charset={charset}"}

    operation = ctx.openapi.load_app_schema(app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(token=_token()))
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


def test_wfc_http_login_bom_json(ctx):
    # UTF-8-BOM JSON login responses (common for .NET services) must still yield the token.
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login() -> tuple[bytes, int, dict]:
        body = b"\xef\xbb\xbf" + json.dumps({"access_token": WFC_TOKEN}).encode("utf-8")
        return body, 200, {"Content-Type": "application/json"}

    operation = ctx.openapi.load_app_schema(app)["/api/protected"]["GET"]
    case = _logged_in_case(operation, _login(token=_token()))
    assert case.headers["Authorization"] == f"Bearer {WFC_TOKEN}"


_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {"/api/protected": {"get": {"responses": {"200": {"description": "OK"}}}}},
}


def test_wfc_wsgi_login_transport_error():
    app = Flask("crash")
    app.config["TESTING"] = True

    @app.route("/openapi.json")
    def spec() -> dict:
        return _SPEC

    @app.route("/api/login", methods=["POST"])
    def login() -> dict:
        raise RuntimeError("boom")

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/api/protected"]["GET"]
    provider = _provider_for(_login(token=_token()))
    context = AuthContext(operation=operation, app=app)
    with pytest.raises(WFCLoginError, match="WSGI login request failed"):
        provider.get(operation.Case(), context)


def test_wfc_asgi_login_transport_error():
    app = FastAPI()

    @app.post("/api/login")
    def login(payload: dict) -> dict:
        raise RuntimeError("boom")

    @app.get("/api/protected")
    def protected() -> dict:
        return {"ok": True}

    operation = schemathesis.openapi.from_asgi("/openapi.json", app)["/api/protected"]["GET"]
    provider = _provider_for(_login(token=_token()))
    context = AuthContext(operation=operation, app=app)
    with pytest.raises(WFCLoginError, match="ASGI login request failed"):
        provider.get(operation.Case(), context)


@pytest.mark.parametrize("locked", ["private/auth.json", "private"], ids=["unreadable", "inaccessible"])
def test_wfc_unreadable_file(cli, ctx, tmp_path, locked):
    api = ctx.openapi.apps.wfc_login()
    private = tmp_path / "private"
    private.mkdir()
    path = private / "auth.json"
    path.write_text("{}")
    (tmp_path / locked).chmod(0o000)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("filesystem ignored chmod 0 (likely running as root or Windows)")

        result = _run_wfc(cli, api, str(path), max_examples=1)
    finally:
        (tmp_path / locked).chmod(0o755)
    assert result.exit_code == 2, result.stdout
    assert "Failed to read WFC auth file: [Errno 13] Permission denied" in result.stdout


@pytest.mark.parametrize(
    "login",
    [
        {
            "verb": "POST",
            "externalEndpointURL": "http://[::1/api/login",
            "contentType": "application/json",
            "payloadUserPwd": CREDENTIALS,
            "token": _token(),
        },
        _login(token=_token(), headers=[{"name": "X-Tenant", "value": "Zürich€"}]),
    ],
    ids=["malformed-url", "non-latin1-header"],
)
def test_wfc_login_connection_error(cli, ctx, tmp_path, login):
    api = ctx.openapi.apps.wfc_login()
    auth = _write_login(tmp_path, login)

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert "login endpoint call failed" in result.stdout.lower()
    assert "Traceback" not in result.stdout


def test_wfc_login_endpoint_that_never_comes_up_fails_after_the_startup_wait(ctx):
    operation = ctx.openapi.load_operation("GET /api/protected")
    with refusing_url() as url:
        login = {
            "verb": "POST",
            "externalEndpointURL": f"{url}/api/login",
            "contentType": "application/json",
            "payloadUserPwd": CREDENTIALS,
            "token": _token(),
        }
        config = load_from_dict(_login_document(login))[0].login_endpoint_auth
        provider = LoginEndpointAuthProvider(config, startup_wait=0.2)
        started = time.monotonic()
        with pytest.raises(WFCLoginError, match="Login endpoint call failed"):
            provider.get(operation.Case(), AuthContext(operation=operation, app=None))
    assert time.monotonic() - started >= 0.2


def test_wfc_login_endpoint_outage_after_a_login_fails_at_once(ctx):
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})
    attempts = []

    @app.route("/api/login", methods=["POST"])
    def login() -> object:
        attempts.append(None)
        if len(attempts) == 1:
            return jsonify({"access_token": WFC_TOKEN})
        return jsonify({"error": "down"}), 503

    operation = ctx.openapi.load_app_schema(app)["/api/protected"]["GET"]
    provider = _provider_for(_login(token=_token()))
    context = AuthContext(operation=operation, app=None)
    assert provider.get(operation.Case(), context) == f"Bearer {WFC_TOKEN}"
    with pytest.raises(WFCLoginError, match="status 503"):
        provider.get(operation.Case(), context)
    assert len(attempts) == 2


def test_wfc_multiple_users_without_selection(cli, ctx, tmp_path):
    # Most Web Fuzzing Dataset files list several users without naming a default.
    api = ctx.openapi.apps.wfc_login()
    auth = _write(
        tmp_path,
        {
            "auth": [
                {"name": "a", "fixedHeaders": [{"name": "X", "value": "1"}]},
                {"name": "b", "fixedHeaders": [{"name": "X", "value": "2"}]},
            ]
        },
    )

    assert _run_wfc(cli, api, auth).exit_code == 0
    assert all(_header(c, "X") == "1" for c in _protected_calls(api))


def test_wfc_unknown_user(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    auth = _write(
        tmp_path,
        {
            "auth": [
                {"name": "a", "fixedHeaders": [{"name": "X", "value": "1"}]},
                {"name": "b", "fixedHeaders": [{"name": "X", "value": "2"}]},
            ]
        },
    )

    result = _run_wfc(cli, api, auth, max_examples=1, user="carol")
    assert result.exit_code != 0
    assert "carol" in result.stdout.lower() and "not found" in result.stdout.lower()


@pytest.mark.parametrize(
    ("filename", "content", "match"),
    [
        ("bad.json", "{not json", "invalid json"),
        ("bad.yaml", "key: [unclosed", "invalid yaml"),
        ("bad.txt", "{}", "unsupported file extension"),
        ("list.json", "[]", "must be an object"),
    ],
    ids=["invalid-json", "invalid-yaml", "bad-extension", "non-object"],
)
def test_wfc_file_errors(cli, ctx, tmp_path, filename, content, match):
    api = ctx.openapi.apps.wfc_login()
    path = tmp_path / filename
    path.write_text(content)

    result = _run_wfc(cli, api, str(path), max_examples=1)
    assert result.exit_code != 0
    assert match in result.stdout.lower()


def test_wfc_file_not_found(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    result = _run_wfc(cli, api, str(tmp_path / "nope.json"), max_examples=1)
    assert result.exit_code != 0
    assert "not found" in result.stdout.lower()


def test_wfc_path_is_directory(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    result = _run_wfc(cli, api, str(tmp_path), max_examples=1)
    assert result.exit_code != 0
    assert "not a file" in result.stdout.lower()


@pytest.mark.parametrize(
    ("entries", "match"),
    [
        ([{"name": "u"}], "either 'fixedheaders' or 'loginendpointauth'"),
        (
            [
                {
                    "name": "u",
                    "fixedHeaders": [{"name": "X", "value": "y"}],
                    "loginEndpointAuth": _login(expectCookies=True),
                }
            ],
            "both 'fixedheaders' and 'loginendpointauth'",
        ),
        (
            [
                {
                    "name": "u",
                    "loginEndpointAuth": {
                        "verb": "POST",
                        "endpoint": "/l",
                        "externalEndpointURL": "http://x/l",
                        "expectCookies": True,
                    },
                }
            ],
            "both 'endpoint' and 'externalendpointurl'",
        ),
        (
            [{"name": "u", "loginEndpointAuth": {"verb": "POST", "expectCookies": True}}],
            "either 'endpoint' or 'externalendpointurl'",
        ),
        (
            [{"name": "u", "loginEndpointAuth": _login(token=_token(), expectCookies=True)}],
            "both 'token' and 'expectcookies",
        ),
        (
            [{"name": "u", "loginEndpointAuth": _login(token=_token(extractSelector="no-slash"))}],
            "json pointer",
        ),
        (
            [{"name": "u", "loginEndpointAuth": _login(token=_token(sendTemplate="no-placeholder"))}],
            "must contain '{token}'",
        ),
        (
            [
                {
                    "name": "u",
                    "loginEndpointAuth": {
                        "verb": "POST",
                        "endpoint": "/l",
                        "payloadRaw": "x",
                        "payloadUserPwd": CREDENTIALS,
                        "expectCookies": True,
                    },
                }
            ],
            "both 'payloadraw' and 'payloaduserpwd'",
        ),
        (
            [
                {"name": "d", "fixedHeaders": [{"name": "X", "value": "1"}]},
                {"name": "d", "fixedHeaders": [{"name": "Y", "value": "2"}]},
            ],
            "duplicate auth names",
        ),
        ([{"name": "u", "loginEndpointAuth": {"endpoint": "/l", "expectCookies": True}}], "verb"),
        ([{"name": "u", "loginEndpointAuth": {"verb": "TRACE", "endpoint": "/l", "expectCookies": True}}], "trace"),
    ],
    ids=[
        "no-method",
        "both-methods",
        "endpoint-and-external",
        "neither-endpoint-external",
        "token-and-cookies",
        "selector-not-pointer",
        "template-no-placeholder",
        "raw-and-userpwd",
        "duplicate-names",
        "missing-verb",
        "bad-verb-enum",
    ],
)
def test_wfc_document_validation_errors(cli, ctx, tmp_path, entries, match):
    api = ctx.openapi.apps.wfc_login()
    auth = _write(tmp_path, {"auth": entries})

    result = _run_wfc(cli, api, auth, max_examples=1)
    assert result.exit_code != 0
    assert match in result.stdout.lower()


def test_wfc_conflicts_with_basic_auth(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_login()
    auth = _write(tmp_path, {"auth": [{"name": "u", "fixedHeaders": [{"name": "X", "value": "k"}]}]})

    result = cli.run(
        api.schema_url,
        "--max-examples=1",
        config={"auth": {"wfc": {"path": auth}, "basic": {"username": "u", "password": "p"}}},
    )
    assert result.exit_code != 0
    assert "multiple authentication methods" in result.stdout.lower()


def _run_with_login(testdir, login, app, loader):
    testdir.makefile(".json", auth=json.dumps(_login_document(login)))
    testdir.makefile(".toml", schemathesis='[auth.wfc]\npath = "auth.json"\n')
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import Phase, settings
{app}
schema = schemathesis.openapi.{loader}("/openapi.json", app)

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    assert case.call().status_code == 200
"""
    )
    testdir.runpytest("-s").assert_outcomes(passed=1)


FLASK_APP = """
from flask import Flask, jsonify, request

app = Flask("test")

@app.route("/openapi.json")
def spec():
    return {
        "openapi": "3.0.0",
        "info": {"title": "Test", "version": "1.0"},
        "paths": {"/protected": {"get": {"responses": {"200": {"description": "OK"}}}}},
    }
"""


def test_wfc_login_over_wsgi(testdir):
    app = f"""{FLASK_APP}
@app.route("/api/login", methods=["POST"])
def login():
    assert request.get_json(force=True) == {{"username": "{WFC_USERNAME}", "password": "{WFC_PASSWORD}"}}
    return jsonify({{"access_token": "secret-token"}})

@app.route("/protected")
def protected():
    if request.headers.get("Authorization") == "Bearer secret-token":
        return jsonify({{"result": "ok"}})
    return jsonify({{"error": "unauthorized"}}), 401
"""
    _run_with_login(testdir, _login(token=_token()), app, "from_wsgi")


def test_wfc_cookie_over_wsgi(testdir):
    app = f"""{FLASK_APP}
@app.route("/api/login", methods=["POST"])
def login():
    response = jsonify({{"ok": True}})
    response.set_cookie("session", "sess-abc")
    return response

@app.route("/protected")
def protected():
    if request.cookies.get("session") == "sess-abc":
        return jsonify({{"result": "ok"}})
    return jsonify({{"error": "unauthorized"}}), 401
"""
    _run_with_login(testdir, {"verb": "POST", "endpoint": "/api/login", "expectCookies": True}, app, "from_wsgi")


def test_wfc_login_over_asgi(testdir):
    app = f"""
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

app = FastAPI()
security = HTTPBearer(auto_error=False)

@app.post("/api/login", include_in_schema=False)
async def login(payload: dict):
    assert payload == {{"username": "{WFC_USERNAME}", "password": "{WFC_PASSWORD}"}}
    return {{"access_token": "secret-token"}}

@app.get("/protected")
async def protected(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if credentials is None or credentials.credentials != "secret-token":
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {{"result": "ok"}}
"""
    _run_with_login(testdir, _login(token=_token()), app, "from_asgi")


# Shape used by most authenticated APIs in the Web Fuzzing Dataset.
WFD_TEMPLATE_DOC = {
    "auth": [
        {"name": "admin", "loginEndpointAuth": {"payloadRaw": '{"user": "admin", "password": "bar"}'}},
        {"name": "user", "loginEndpointAuth": {"payloadRaw": '{"user": "user", "password": "bar"}'}},
    ],
    "authTemplate": {
        "loginEndpointAuth": {
            "endpoint": "/api/auth/signin",
            "verb": "POST",
            "contentType": "application/json",
            "token": {
                "extractFrom": "body",
                "extractSelector": "/accessToken",
                "sendName": "Authorization",
                "sendIn": "header",
                "sendTemplate": "Bearer {token}",
            },
        }
    },
}


def test_auth_template_fills_fields_entries_omit():
    entries = load_from_dict(WFD_TEMPLATE_DOC)

    assert [entry.name for entry in entries] == ["admin", "user"]
    for entry in entries:
        login = entry.login_endpoint_auth
        assert login is not None
        assert login.endpoint == "/api/auth/signin"
        assert login.verb == "POST"
        assert login.content_type == "application/json"
        assert login.token is not None
        assert login.token.send_template == "Bearer {token}"
    assert entries[0].login_endpoint_auth.payload_raw == '{"user": "admin", "password": "bar"}'


def test_auth_entry_wins_over_the_template():
    doc = {
        "auth": [{"name": "admin", "loginEndpointAuth": {"endpoint": "/own", "payloadRaw": "{}"}}],
        "authTemplate": {"loginEndpointAuth": {"endpoint": "/shared", "verb": "POST", "expectCookies": True}},
    }

    [entry] = load_from_dict(doc)

    assert entry.login_endpoint_auth.endpoint == "/own"
    assert entry.login_endpoint_auth.verb == "POST"


def test_auth_template_rejects_non_object_entry():
    doc = {
        "auth": ["admin"],
        "authTemplate": {"loginEndpointAuth": {"endpoint": "/shared", "verb": "POST", "expectCookies": True}},
    }

    with pytest.raises(WFCValidationError, match='"admin" is not of type "object"'):
        load_from_dict(doc)


ROLE_AUTH = {
    "auth": [
        {"name": "viewer", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey viewer"}]},
        {"name": "editor", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey editor"}]},
        {"name": "admin", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey admin"}]},
    ]
}


CREDENTIAL_SCHEMES = {"key": {"type": "apiKey", "in": "header", "name": "Authorization"}}


def _identities(api, method, prefix):
    return {
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ")
        for r in api.requests
        if r.method == method and r.path.startswith(prefix)
    }


def test_escalation_finds_the_identity_for_each_operation(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(api.schema_url, "--max-examples=20", f"--auth-wfc={auth}", "--phases=fuzzing")

    assert _identities(api, "GET", "/api/open") == {"viewer"}
    assert "admin" not in _identities(api, "DELETE", "/api/editor-only")
    assert _identities(api, "DELETE", "/api/admin-only") == {"viewer", "", "editor", "admin"}
    # A 404 says the id was wrong, not that the identity was accepted.
    assert "admin" in _identities(api, "DELETE", "/api/missing-first")
    # Payload rejections arrive interleaved with role denials and must not block escalation.
    assert _identities(api, "POST", "/api/validated") == {"viewer", "", "editor", "admin"}
    seen = [
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ")
        for r in api.requests
        if r.method == "DELETE" and r.path.startswith("/api/nobody")
    ]
    # Every identity is refused, so none of them is kept and each gets another chance with later requests.
    assert seen[:8] == ["viewer", "", "editor", "admin"] * 2


EXPIRING_AUTH = {
    "auth": [
        {"name": "one", "loginEndpointAuth": {"payloadRaw": '{"user": "one"}'}},
        {"name": "two", "loginEndpointAuth": {"payloadRaw": '{"user": "two"}'}},
    ],
    "authTemplate": {
        "loginEndpointAuth": {
            "verb": "POST",
            "endpoint": "/api/login",
            "contentType": "application/json",
            "token": _token(),
        }
    },
}


def test_escalating_provider_exposes_its_caching_providers(ctx, tmp_path):
    # Reactive reauth finds caching providers through the schema; an escalating provider must not hide them.
    auth = _write(tmp_path, EXPIRING_AUTH)
    schema = ctx.openapi.load_schema(
        {"/api/protected": {"get": {}}},
        config=schemathesis.Config.from_dict({"auth": {"wfc": {"path": auth}}}),
    )

    assert 401 in schema.reauth_retry_statuses


def test_expired_token_is_refreshed_for_a_multi_user_document(cli, ctx, tmp_path):
    # Only the token dies; without reactive reauth the run replays it for the rest of the budget instead of logging in.
    api = ctx.openapi.serve(wfc_apps.wfc_expiring_token())
    auth = _write(tmp_path, EXPIRING_AUTH)

    cli.run(api.schema_url, f"--auth-wfc={auth}", "--phases=examples")

    protected = [r for r in api.requests if r.path == "/api/protected"]
    logins = [r.json().get("user") for r in api.requests if r.path == "/api/login"]
    assert len(protected) > 1, f"need repeat requests to outlive the token, got {len(protected)}"
    assert len(logins) > 1, f"token never refreshed: {logins}"
    assert set(logins) == {"one"}, f"escalated away from a refreshable identity: {logins}"


def test_expired_token_is_refreshed_after_another_user_was_refused(cli, ctx, tmp_path):
    responses = {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}
    app = ctx.openapi.make_flask_app(
        {
            # Its 403 shows that the accounts exist, so later refusals are final.
            "/first": {"get": {"responses": {**responses, "403": {"description": "Forbidden"}}}},
            "/second/{id}": {
                "get": {
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": responses,
                }
            },
        }
    )
    issued = itertools.count(1)
    uses = Counter()
    second = []

    @app.route("/api/login", methods=["POST"])
    def login():
        return jsonify({"access_token": f"{request.json['user']}-{next(issued)}"})

    def accepts(token):
        uses[token] += 1
        return token.startswith("two") and uses[token] <= 3

    @app.route("/first")
    def first():
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token.startswith("one"):
            return jsonify({}), 403
        return jsonify({}), 200 if accepts(token) else 401

    @app.route("/second/<value>")
    def get_second(value):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        status = 200 if accepts(token) else 401
        second.append((token.partition("-")[0], status))
        return jsonify({}), status

    auth = _write(tmp_path, EXPIRING_AUTH)
    cli.run_openapi_app(app, "--max-examples=10", f"--auth-wfc={auth}", "--phases=fuzzing", "--mode=positive")

    assert ("one", 401) in second
    accepted = [status for user, status in second if user == "two"]
    # Three requests per token, then one refusal and a login.
    assert accepted.count(200) > 3, f"token never refreshed: {second}"
    assert (401, 401) not in itertools.pairwise(accepted)


def test_escalation_walks_the_chain_on_401(cli, ctx, tmp_path):
    # A 401 that survives the reauth replay means the identity is wrong, not that its token expired.
    api = ctx.openapi.apps.wfc_role_gated(deny_status=401)
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(api.schema_url, "--max-examples=8", f"--auth-wfc={auth}", "--phases=fuzzing")

    assert _identities(api, "DELETE", "/api/admin-only") == {"viewer", "", "editor", "admin"}


def test_denials_count_against_the_identity_that_was_sent(cli, ctx, tmp_path):
    # Coverage cases get their identity at generation, so many refusals of one user arrive at once.
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(
        tmp_path,
        {"auth": [ROLE_AUTH["auth"][0], ROLE_AUTH["auth"][2], ROLE_AUTH["auth"][1]]},
    )

    cli.run(api.schema_url, "--max-examples=8", f"--auth-wfc={auth}", "--phases=coverage,fuzzing")

    assert "admin" in _identities(api, "DELETE", "/api/admin-only")


def test_content_type_probe_refusal_does_not_move_the_identity(cli, ctx, tmp_path):
    # A server may refuse a malformed request before authorizing it; that says nothing about the identity.
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"responses": {"200": {"description": "OK"}, "403": {"description": "Forbidden"}}}}}
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization", ""))
        content_type = request.headers.get("Content-Type", "")
        if content_type.startswith("multipart/form-data") and "boundary=" not in content_type:
            return jsonify({}), 403
        return jsonify({}), 200

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, "--max-examples=5", f"--auth-wfc={auth}", "--phases=coverage,fuzzing")

    assert set(sent) == {"ApiKey viewer"}


def test_denial_caused_by_request_data_does_not_cost_an_operation_its_identity(cli, ctx, tmp_path):
    # A server may return 403 for what a request contains, whoever sends it.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "page", {"type": "integer"}, required=None)],
                    "responses": {"200": {"description": "OK"}, "403": {"description": "Forbidden"}},
                }
            }
        }
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization", ""))
        # One refusal for each identity in the document and one for the request without credentials.
        if len(sent) <= len(ROLE_AUTH["auth"]) + 1 or sent[-1] != "ApiKey admin":
            return jsonify({}), 403
        return jsonify({}), 200

    auth = _write(tmp_path, {"auth": ROLE_AUTH["auth"][::-1]})
    cli.run_openapi_app(app, "--max-examples=20", f"--auth-wfc={auth}", "--phases=fuzzing")

    assert sent[-1] == "ApiKey admin", f"settled on an identity the operation refuses: {sent}"


BASIC_AUTH = {
    "auth": [
        {"name": "alice", "fixedHeaders": [{"name": "Authorization", "value": "Basic YWxpY2U6c2VjcmV0"}]},
        {"name": "bob", "fixedHeaders": [{"name": "Authorization", "value": "Basic Ym9iOnNlY3JldA=="}]},
    ]
}


@pytest.mark.parametrize(
    ("version", "scheme"),
    [
        ("2.0", {"type": "basic"}),
        ("3.0.2", {"type": "http", "scheme": "basic"}),
        ("3.0.2", {"type": "http", "scheme": "bearer"}),
    ],
    ids=["swagger-basic", "openapi-basic", "openapi-bearer"],
)
def test_case_without_credentials_does_not_move_the_identity(ctx, tmp_path, version, scheme):
    # The coverage phase drops the credentials on purpose, so its 401 says nothing about the identity.
    responses = {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}
    security = (
        {"securityDefinitions": {"auth": scheme}, "basePath": "/"}
        if version == "2.0"
        else {"components": {"securitySchemes": {"auth": scheme}}}
    )
    app = ctx.openapi.make_flask_app(
        {"/api/first": {"get": {"responses": responses}}, "/api/orders": {"get": {"responses": responses}}},
        version=version,
        security=[{"auth": []}],
        **security,
    )

    @app.route("/api/first", endpoint="first")
    @app.route("/api/orders", endpoint="orders")
    def protected():
        return jsonify({}), 200 if request.headers.get("Authorization") else 401

    config = schemathesis.Config.from_dict({"auth": {"wfc": {"path": _write(tmp_path, BASIC_AUTH)}}})
    schema = ctx.openapi.load_app_schema(app, config=config)
    schema.config.phases.fuzzing.enabled = False
    schema.config.phases.stateful.enabled = False
    list(schemathesis.engine.from_schema(schema).execute())

    provider = escalating_provider(schema)
    assert [provider.names[provider.index_for(label)] for label in ("GET /api/first", "GET /api/orders")] == [
        "alice",
        "alice",
    ]


def test_identity_refused_before_accounts_exist_is_retried(cli, ctx, tmp_path):
    # An API may create its accounts mid-run, so a 401 from before then says nothing about the identity.
    api = ctx.openapi.serve(wfc_apps.wfc_accounts_seeded_later())
    auth = _write(tmp_path, {"auth": [ROLE_AUTH["auth"][2], ROLE_AUTH["auth"][0], ROLE_AUTH["auth"][1]]})

    cli.run(
        api.schema_url, "--max-examples=8", f"--auth-wfc={auth}", "--phases=coverage,fuzzing", "--continue-on-failure"
    )

    seen = [
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ")
        for r in api.requests
        if r.method == "DELETE" and r.path.startswith("/api/admin-only")
    ]
    assert seen, "operation was never dispatched"
    assert seen[-1] == "admin", f"never retried the identity refused before seeding: {seen}"


def test_operation_stays_with_the_user_it_accepted(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_role_gated(deny_status=401)
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(
        api.schema_url,
        "--max-examples=8",
        f"--auth-wfc={auth}",
        "--phases=fuzzing",
        "--include-path=/api/editor-only/{itemId}",
    )

    sent = [
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ") for r in api.requests if r.method == "DELETE"
    ]
    assert (sent[:3], set(sent[3:])) == (["viewer", "", "editor"], {"editor"})


def test_fuzz_moves_on_from_refused_users(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_role_gated(deny_status=401)
    auth = _write(tmp_path, ROLE_AUTH)

    # Only the last user reaches the server error, which ends the run.
    result = cli.main(
        "fuzz",
        api.schema_url,
        f"--auth-wfc={auth}",
        "--include-path=/api/admin-boom/{itemId}",
        "--checks=not_a_server_error",
        "--workers=1",
        "--max-time=20",
    )

    sent = [
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ") for r in api.requests if r.method == "DELETE"
    ]
    assert list(dict.fromkeys(sent)) == ["viewer", "", "editor", "admin"]
    assert result.exit_code == 1, result.stdout


def test_accepted_user_is_found_again_after_denial_caused_by_request_data(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "page", {"type": "integer"}, required=None)],
                    "responses": {"200": {"description": "OK"}, "403": {"description": "Forbidden"}},
                }
            }
        }
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization", "").removeprefix("ApiKey "))
        if len(sent) == 1 or sent[-1] != "viewer":
            return jsonify({}), 403
        return jsonify({}), 200

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, "--max-examples=5", f"--auth-wfc={auth}", "--phases=coverage,fuzzing", "--mode=positive")

    assert (sent[:4], set(sent[4:])) == (["viewer", "", "editor", "admin"], {"viewer"})


@pytest.mark.parametrize("phases", ["coverage", "examples,coverage"])
def test_coverage_moves_on_from_refused_users(cli, ctx, tmp_path, phases):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {"name": "page", "in": "query", "schema": {"type": "integer", "minimum": 1}, "example": 1}
                    ],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        }
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization", "").removeprefix("ApiKey "))
        return jsonify({}), 200 if sent[-1] == "editor" else 401

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, f"--auth-wfc={auth}", f"--phases={phases}", "--checks=not_a_server_error")

    assert (sent[:3], set(sent[3:])) == (["viewer", "", "editor"], {"editor"})


def test_coverage_cases_sent_without_credentials_stay_valid(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"key": []}],
                    "parameters": [ctx.openapi.parameter("query", "page", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "Authorization"}}},
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization"))
        return jsonify({}), 200 if sent[-1] is None else 401

    auth = _write(tmp_path, ROLE_AUTH)
    result = cli.run_openapi_app(
        app, f"--auth-wfc={auth}", "--phases=coverage", "--mode=positive", "--checks=negative_data_rejection"
    )

    assert (sent[0], set(sent[1:])) == ("ApiKey viewer", {None})
    assert result.exit_code == 0, result.stdout


def test_coverage_never_mixes_credentials_of_several_users(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [{"name": "page", "in": "query", "schema": {"type": "integer", "minimum": 1}}],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        }
    )
    sent = []

    @app.route("/login/<user>", methods=["POST"])
    def login(user):
        response = jsonify({"access_token": user})
        if user == "cookie":
            response.set_cookie("session", user)
        return response

    @app.route("/items")
    def items():
        credentials = {
            "header": request.headers.get("X-Token"),
            "cookie": request.cookies.get("session"),
            "fixed": request.headers.get("X-Fixed"),
            "query": request.args.get("token"),
        }
        sent.append([user for user, value in credentials.items() if value is not None])
        return jsonify({}), 200 if sent[-1] == ["query"] else 401

    auth = _write(
        tmp_path,
        {
            "auth": [
                {
                    "name": "header",
                    "loginEndpointAuth": _login(endpoint="/login/header", token=_token(sendName="X-Token")),
                },
                {"name": "cookie", "loginEndpointAuth": _login(endpoint="/login/cookie", expectCookies=True)},
                {"name": "fixed", "fixedHeaders": [{"name": "X-Fixed", "value": "fixed"}]},
                {
                    "name": "query",
                    "loginEndpointAuth": _login(
                        endpoint="/login/query",
                        token=_token(sendIn="query", sendName="token", sendTemplate="{token}"),
                    ),
                },
            ]
        },
    )
    module = ctx.write_pymodule(
        """
        @schemathesis.hook
        def map_case(context, case):
            if case.query.get("page") == "0":
                case.query = "page=0"
            return case
        """
    )
    result = cli.run_openapi_app(
        app, f"--auth-wfc={auth}", "--phases=coverage", "--checks=not_a_server_error", hooks=module
    )

    # A request refused with credentials is repeated once after another login; one without credentials is not.
    assert sent[:8] == [["header"], ["header"], [], ["cookie"], ["cookie"], ["fixed"], ["fixed"], ["query"]]
    assert max(len(users) for users in sent) == 1
    assert result.exit_code == 0, result.stdout


@pytest.mark.parametrize("phases", ["coverage", "examples,coverage"])
def test_coverage_keeps_credentials_changed_by_hooks(cli, ctx, tmp_path, phases):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "page",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 1, "maximum": 10},
                            "required": True,
                            "example": 1,
                        }
                    ],
                    "responses": {
                        "200": {"description": "OK"},
                        "400": {"description": "Bad request"},
                        "401": {"description": "Unauthorized"},
                    },
                }
            }
        },
        components={
            "securitySchemes": {
                "viewer": {"type": "apiKey", "in": "header", "name": "Authorization"},
                "editor": {"type": "apiKey", "in": "header", "name": "X-Key"},
            }
        },
        security=[{"viewer": []}, {"editor": []}],
    )
    sent = {}

    @app.route("/items")
    def items():
        page = request.args.get("page")
        credentials = (request.headers.get("Authorization"), request.headers.get("X-Key"))
        sent.setdefault(page, []).append(credentials)
        if credentials[1] != "editor":
            return jsonify({}), 401
        return jsonify({}), 200 if page in {str(number) for number in range(1, 11)} else 400

    auth = _write(
        tmp_path,
        {
            "auth": [
                {"name": "viewer", "fixedHeaders": [{"name": "Authorization", "value": "viewer"}]},
                {"name": "editor", "fixedHeaders": [{"name": "X-Key", "value": "editor"}]},
            ]
        },
    )
    module = ctx.write_pymodule(
        """
        @schemathesis.hook
        def map_case(context, case):
            page = case.query.get("page")
            if page == "0":
                case.headers["Authorization"] = "custom"
            elif page == "0.5":
                case.headers["X-Key"] = "custom"
            elif page == "true":
                case.reapply_auth()
            return case

        @schemathesis.hook
        def after_call(context, case, response):
            if case.headers.get("Authorization") == "viewer":
                assert case.auth_identity == "viewer"
        """
    )
    result = cli.run_openapi_app(app, f"--auth-wfc={auth}", f"--phases={phases}", hooks=module)

    # The hook changes a case that already carries the credentials of the user the operation moved to.
    assert sent["0"] == [("custom", "editor")]
    assert [key for _, key in sent["0.5"]] == ["custom"]
    assert sent["true"] == [(None, "editor")]
    assert result.exit_code == 0, result.stdout


def test_coverage_keeps_the_other_credentials_when_one_is_left_out(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}}}},
        components={
            "securitySchemes": {
                "user": {"type": "apiKey", "in": "header", "name": "Authorization"},
                "application": {"type": "apiKey", "in": "header", "name": "X-Application"},
            }
        },
        security=[{"user": [], "application": []}],
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append((request.headers.get("Authorization"), request.headers.get("X-Application")))
        return jsonify({}), 401

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, f"--auth-wfc={auth}", "--phases=coverage", "--checks=not_a_server_error")

    # Cases without one of the two credentials keep the generated value of the other.
    incomplete = [credentials for credentials in sent if None in credentials]
    assert len(incomplete) > 1
    assert (None, None) not in incomplete


def test_coverage_keeps_basic_auth_removed_by_a_hook(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}}}}}
    )
    sent = []

    @app.route("/items")
    def items():
        sent.append(request.headers.get("Authorization"))
        return jsonify({}), 401

    module = ctx.write_pymodule(
        """
        @schemathesis.hook
        def map_case(context, case):
            del case.headers["Authorization"]
            return case
        """
    )
    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, f"--auth-wfc={auth}", "--auth=user:password", "--phases=coverage", hooks=module)

    assert set(sent) == {None}


def test_pinned_user_never_escalates(cli, ctx, tmp_path):
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(api.schema_url, "--max-examples=8", f"--auth-wfc={auth}", "--phases=fuzzing", "--auth-wfc-user=viewer")
    assert _identities(api, "DELETE", "/api/admin-only") == {"viewer"}


def test_assignment_is_restored_from_cache(cli, ctx, tmp_path):
    # A second run starts where the first settled instead of walking the chain again.
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)
    cache_dir = tmp_path / "cache"
    config = {"cache": {"directory": str(cache_dir)}, "auth": {"wfc": {"path": auth}}}

    cli.run(api.schema_url, "--max-examples=8", "--phases=fuzzing", config=config)
    first = len(api.requests)
    cli.run(api.schema_url, "--max-examples=8", "--phases=fuzzing", config=config)

    second = [r for r in api.requests[first:] if r.method == "DELETE" and "admin-only" in r.path]
    assert second, "second run never reached the gated operation"
    assert {(r.headers.get("Authorization") or "").removeprefix("ApiKey ") for r in second} == {"admin"}


def test_stateful_moves_on_from_refused_users(cli, ctx, tmp_path):
    app = ctx.openapi.make_flask_app(linked_users())
    sent = []

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=None):
        user = request.headers.get("Authorization", "").removeprefix("ApiKey ")
        sent.append((request.method, user))
        if user != "editor":
            return jsonify({}), 401
        return jsonify({"id": 1}), 201 if request.method == "POST" else 200

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run_openapi_app(app, "--max-examples=20", f"--auth-wfc={auth}", "--phases=stateful")

    created_by = [user for method, user in sent if method == "POST"]
    assert list(dict.fromkeys(created_by)) == ["viewer", "", "editor"]
    assert ("GET", "editor") in sent


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("run", ["--phases=fuzzing", "--max-examples=5"]),
        ("run", ["--phases=stateful", "--max-examples=5"]),
        ("fuzz", ["--max-time=60", "--workers=1"]),
    ],
    ids=["fuzzing", "stateful", "fuzz-command"],
)
def test_no_generated_credentials_after_refused_user(cli, ctx, tmp_path, app_runner, run_clock, command, args):
    run_clock.advance_on_responses(seconds=1)
    app = ctx.openapi.make_flask_app(
        linked_users(), components={"securitySchemes": CREDENTIAL_SCHEMES}, security=[{"key": []}]
    )
    sent = {"POST": [], "GET": []}

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=None):
        credentials = request.headers.get("Authorization")
        sent[request.method].append(credentials)
        if credentials is not None:
            return jsonify({}), 401
        return jsonify({"id": 1}), 201 if request.method == "POST" else 200

    module = ctx.write_pymodule(
        """
        @schemathesis.hook
        def map_case(context, case):
            case.headers["X-Trace"] = "1"
            return case
        """
    )
    auth = _write(tmp_path, ROLE_AUTH)
    result = cli.main(
        command,
        app_runner.openapi_url(app),
        f"--auth-wfc={auth}",
        "--mode=positive",
        "--checks=negative_data_rejection",
        *args,
        hooks=module,
    )

    for credentials in sent.values():
        assert (credentials[0], set(credentials[1:])) == ("ApiKey viewer", {None})
    assert result.exit_code == 0, result.stdout


@pytest.mark.parametrize(
    ("config", "hook"),
    [
        ({"parameters": {"header.X-Application": "app"}}, None),
        (
            None,
            """
            @schemathesis.hook
            def map_headers(context, headers):
                headers["X-Application"] = "app"
                return headers
            """,
        ),
    ],
    ids=["config", "hook"],
)
@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
def test_provided_credentials_stay_after_refused_user(cli, ctx, tmp_path, app_runner, config, hook, phase):
    schemes = {**CREDENTIAL_SCHEMES, "application": {"type": "apiKey", "in": "header", "name": "X-Application"}}
    app = ctx.openapi.make_flask_app(
        linked_users(), components={"securitySchemes": schemes}, security=[{"key": [], "application": []}]
    )
    sent = []

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=None):
        sent.append((request.headers.get("Authorization"), request.headers.get("X-Application")))
        return jsonify({}), 401

    auth = _write(tmp_path, ROLE_AUTH)
    cli.run(
        app_runner.openapi_url(app),
        f"--auth-wfc={auth}",
        f"--phases={phase}",
        "--mode=positive",
        "--checks=not_a_server_error",
        "--max-examples=5",
        config=config,
        hooks=ctx.write_pymodule(hook) if hook is not None else None,
    )

    users_sent, applications = zip(*sent, strict=True)
    assert set(users_sent) > {"ApiKey viewer", "ApiKey editor", "ApiKey admin"}
    assert set(applications) == {"app"}


def test_failure_names_the_identity(cli, ctx, tmp_path, snapshot_cli):
    # With several identities, the report needs the flag reproducing the one that ran; its name alone is not actionable.
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)
    junit = tmp_path / "junit.xml"
    allure = tmp_path / "allure-results"

    assert (
        cli.run(
            api.schema_url,
            "--max-examples=8",
            "--phases=fuzzing",
            f"--auth-wfc={auth}",
            "-c",
            "not_a_server_error",
            "--include-path=/api/admin-boom/{itemId}",
            f"--report-junit-path={junit}",
            f"--report-allure-path={allure}",
        )
        == snapshot_cli
    )
    line = "Identity: admin (reproduce with --auth-wfc-user admin)"
    assert [failure.text for failure in ElementTree.parse(junit).iter("failure") if line in failure.text] != []
    messages = [
        step["statusDetails"]["message"] for result in allure_results(allure) for step in result.get("steps", [])
    ]
    assert [message for message in messages if line in message] != []


def test_ndjson_records_the_identity(cli, ctx, tmp_path):
    # Sanitization filters the header, so without the name the report cannot tell identities apart.
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)
    report = tmp_path / "events.ndjson"

    cli.run(
        api.schema_url,
        "--max-examples=8",
        "--phases=fuzzing",
        f"--auth-wfc={auth}",
        "-c",
        "not_a_server_error",
        "--report",
        "ndjson",
        "--report-ndjson-path",
        str(report),
    )

    identities = {
        node.get("value", {}).get("auth_identity")
        for event in load_ndjson(report)
        for node in event.get("ScenarioFinished", {}).get("recorder", {}).get("cases", {}).values()
    }
    assert "admin" in identities


def test_unknown_cached_identity_is_ignored(cli, ctx, tmp_path):
    # The auth file may have been edited since the cache was written.
    api = ctx.openapi.apps.wfc_role_gated()
    auth = _write(tmp_path, ROLE_AUTH)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    manifest = Manifest(
        format_version=FORMAT_VERSION,
        schemathesis_version="0.0.0",
        schema_location=api.schema_url,
        base_url=api.base_url,
        created_at="2026-01-01T00:00:00Z",
        auth_identities={"GET /api/open": "ghost"},
    )
    write(cache_dir, manifest, [])

    cli.run(
        api.schema_url,
        "--max-examples=8",
        "--phases=fuzzing",
        "-c",
        "not_a_server_error",
        config={"cache": {"directory": str(cache_dir)}, "auth": {"wfc": {"path": auth}}},
    )

    assert _identities(api, "GET", "/api/open") == {"viewer"}


def test_exhausted_chain_keeps_the_identity_that_got_furthest(cli, ctx, tmp_path):
    # A 403 reached authorization; dropping credentials only earns a 401, so it is not an improvement.
    api = ctx.openapi.serve(wfc_apps.wfc_role_gated_401_when_anonymous())
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(api.schema_url, "--max-examples=12", "--phases=fuzzing", f"--auth-wfc={auth}", "-c", "not_a_server_error")

    seen = [
        (r.headers.get("Authorization") or "").removeprefix("ApiKey ")
        for r in api.requests
        if r.method == "DELETE" and r.path.startswith("/api/nobody")
    ]
    assert seen, "operation was never dispatched"
    assert seen[-1] != ""


def test_credentials_that_never_work_reach_anonymous_early(cli, ctx, tmp_path):
    # Walking every identity first spends a short run discovering what the second request could show.
    api = ctx.openapi.serve(wfc_apps.wfc_credentials_rejected())
    auth = _write(tmp_path, ROLE_AUTH)

    cli.run(api.schema_url, "--max-examples=2", f"--auth-wfc={auth}", "--phases=fuzzing")

    public = [r for r in api.requests if r.path.startswith("/api/public")]
    assert public, "operation was never called"
    assert any(r.headers.get("Authorization") is None for r in public)


PEER_AUTH = {
    "auth": [
        {
            "name": "alice",
            "fixedHeaders": [
                {"name": "Authorization", "value": "ApiKey alice"},
                {"name": "X-Tenant", "value": "alice"},
            ],
        },
        {"name": "bob", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey bob"}]},
        {"name": "admin", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey admin"}]},
    ]
}


def _peer_schema(ctx, tmp_path, *, peers=("alice", "bob"), **wfc):
    config = {"path": _write(tmp_path, PEER_AUTH), "peers": list(peers), **wfc}
    return ctx.openapi.load_schema(
        {"/api/protected": {"get": {}}},
        config=schemathesis.Config.from_dict({"auth": {"wfc": config}}),
    )


def _authenticated_case(schema):
    operation = schema["/api/protected"]["GET"]
    case = operation.Case()
    schema.auth.set(case, AuthContext(operation=operation, app=None))
    return case


def test_apply_as_sends_only_the_peer_credentials(ctx, tmp_path):
    schema = _peer_schema(ctx, tmp_path)
    case = _authenticated_case(schema)

    probe = apply_as(case, escalating_provider(schema).provider_for("bob"), "bob")

    assert (dict(probe.headers), probe._auth_identity) == ({"Authorization": "ApiKey bob"}, "bob")
    assert dict(case.headers) == {"Authorization": "ApiKey alice", "X-Tenant": "alice"}


def test_pinned_user_with_peers_tags_cases(ctx, tmp_path):
    schema = _peer_schema(ctx, tmp_path, user="bob")
    escalating_provider(schema).record("GET /api/protected", "bob", 403)

    assert _authenticated_case(schema)._auth_identity == "bob"


def test_pinned_user_ignores_persisted_assignments(ctx, tmp_path):
    schema = _peer_schema(ctx, tmp_path, user="bob")
    restore_identity_assignments(schema, {"GET /api/protected": "alice"})

    assert (identity_assignments(schema), _authenticated_case(schema)._auth_identity) == ({}, "bob")


# Once any operation shows that the accounts exist, users refused earlier get another chance.
def test_login_during_user_change_applies_one_user(ctx, tmp_path):
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}, "/api/other": {"get": {}}})

    @app.route("/api/login", methods=["POST"])
    def login():
        escalating_provider(schema).record("GET /api/other", "alice", 403)
        return jsonify({"access_token": "bob"})

    doc = {
        "auth": [
            {"name": "alice", "fixedHeaders": [{"name": "Authorization", "value": "Bearer alice"}]},
            {"name": "bob", "loginEndpointAuth": _login(token=_token())},
        ]
    }
    config = schemathesis.Config.from_dict({"auth": {"wfc": {"path": _write(tmp_path, doc)}}})
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app, config=config)
    operation = schema["/api/protected"]["GET"]
    escalating_provider(schema).record(operation.label, "alice", 401)
    escalating_provider(schema).record(operation.label, None, 401)

    case = operation.Case()
    schema.auth.set(case, AuthContext(operation=operation, app=app))

    assert (dict(case.headers), case.auth_identity) == ({"Authorization": "Bearer bob"}, "bob")


@pytest.mark.parametrize(
    "refusals",
    [[("one", 403)], [("one", 403), (None, 401)]],
    ids=["operation-moved-to-no-credentials", "operation-moved-to-next-user"],
)
def test_request_repeated_after_login_keeps_its_user(ctx, tmp_path, refusals):
    app = ctx.openapi.make_flask_app({"/api/protected": {"get": {}}})
    issued = itertools.count(1)
    sent = []

    @app.route("/api/login/<user>", methods=["POST"])
    def login(user):
        return jsonify({"access_token": f"{user}-{next(issued)}"})

    @app.route("/api/protected")
    def protected():
        sent.append({name: request.headers[name] for name in ("X-One", "X-Two") if name in request.headers})
        if len(sent) > 1:
            return jsonify({}), 200
        # Other requests to the operation are refused while this one is in progress.
        for user, status in refusals:
            escalating_provider(schema).record("GET /api/protected", user, status)
        return jsonify({}), 401

    doc = {
        "auth": [
            {
                "name": user,
                "loginEndpointAuth": _login(
                    endpoint=f"/api/login/{user}", token=_token(sendName=header, sendTemplate="{token}")
                ),
            }
            for user, header in (("one", "X-One"), ("two", "X-Two"))
        ]
    }
    config = schemathesis.Config.from_dict({"auth": {"wfc": {"path": _write(tmp_path, doc)}}})
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app, config=config)
    operation = schema["/api/protected"]["GET"]
    case = operation.Case()
    schema.auth.set(case, AuthContext(operation=operation, app=app))

    case.call_and_validate()

    assert (sent, case.auth_identity) == ([{"X-One": "one-1"}, {"X-One": "one-2"}], "one")


def test_reapplied_credentials_keep_their_user(ctx, tmp_path):
    schema = _peer_schema(ctx, tmp_path)
    case = _authenticated_case(schema)
    escalating_provider(schema).record("GET /api/protected", "alice", 403)
    escalating_provider(schema).record("GET /api/protected", None, 401)

    case.reapply_auth()

    assert (dict(case.headers), case.auth_identity) == ({"Authorization": "ApiKey alice", "X-Tenant": "alice"}, "alice")


def test_success_without_credentials_does_not_decide_the_identity(ctx, tmp_path):
    schema = _peer_schema(ctx, tmp_path)
    provider = escalating_provider(schema)

    provider.record("GET /api/protected", None, 200)
    assert _authenticated_case(schema).auth_identity == "alice"

    provider.record("GET /api/protected", "alice", 403)
    provider.record("GET /api/protected", None, 403)
    assert _authenticated_case(schema).auth_identity == "bob"


@pytest.mark.parametrize(
    "login",
    [_login(token=_token(sendIn="query", sendName="token", sendTemplate="{token}")), _login(expectCookies=True)],
    ids=["query-token", "cookie"],
)
def test_apply_as_strips_login_credentials(ctx, tmp_path, login):
    api = ctx.openapi.apps.wfc_login()
    doc = {
        "auth": [
            {"name": "alice", "loginEndpointAuth": login},
            {"name": "bob", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey bob"}]},
        ]
    }
    config = {"path": _write(tmp_path, doc), "peers": ["alice", "bob"]}
    schema = schemathesis.openapi.from_url(
        api.schema_url, config=schemathesis.Config.from_dict({"auth": {"wfc": config}})
    )
    case = _authenticated_case(schema)

    probe = apply_as(case, escalating_provider(schema).provider_for("bob"), "bob")

    assert (dict(probe.headers), probe.query, probe.cookies) == ({"Authorization": "ApiKey bob"}, {}, {})


def test_each_probe_runs_once(ctx, tmp_path):
    provider = escalating_provider(_peer_schema(ctx, tmp_path))
    key = ("GET /api/orders/{id}", "Order", "bob")

    assert [provider.mark_probed(key), provider.mark_probed(key)] == [True, False]


def test_unknown_peer_is_rejected(ctx, tmp_path):
    with pytest.raises(LoaderError, match="Peer 'carol' not found in WFC auth document"):
        _peer_schema(ctx, tmp_path, peers=("alice", "carol"))


@pytest.mark.parametrize("peers", [["alice"], ["alice", "alice"]], ids=["single", "duplicate"])
def test_peers_need_two_distinct_users(cli, ctx, tmp_path, snapshot_cli, peers):
    api = ctx.openapi.apps.wfc_login()
    assert _run_wfc(cli, api, _write(tmp_path, PEER_AUTH), peers=peers) == snapshot_cli


def test_max_time_cuts_hanging_wfc_login(cli, ctx, tmp_path, snapshot_cli, run_clock):
    app = wfc_apps.wfc_login()
    release = threading.Event()

    @app.server.before_request
    def hang():
        if request.path == "/api/login":
            release.wait(timeout=5)
            run_clock.advance_to(2)

    api = ctx.openapi.serve(app)
    auth = _write_login(tmp_path, _login(token=_token()))
    try:
        result = _run_wfc(
            cli,
            api,
            auth,
            "--include-path=/api/protected",
            "--phases=fuzzing",
            "--max-time=2",
            "--request-timeout=30",
            "--checks=not_a_server_error",
        )
    finally:
        release.set()
    assert [call.path for call in api.requests if call.path != "/"] == ["/api/login"]
    assert result == snapshot_cli


# The token expires at once, so the next case logs in again while the first one already has its response.
@pytest.mark.parametrize("command", [("run", "--phases=fuzzing"), ("fuzz", "--workers=1")], ids=["run", "fuzz"])
def test_max_time_cuts_hanging_wfc_login_during_testing(cli, ctx, tmp_path, snapshot_cli, command, run_clock):
    app = wfc_apps.wfc_login()
    release = threading.Event()
    hanging = []

    @app.server.before_request
    def hang():
        if request.path == "/api/login" and api.calls_to("/api/protected"):
            hanging.append(request.path)
            release.wait(timeout=5)
            run_clock.advance_to(2)

    api = ctx.openapi.serve(app)
    subcommand, *args = command
    try:
        result = cli.main(
            subcommand,
            api.schema_url,
            *args,
            "--include-path=/api/protected",
            "--max-time=2",
            "--request-timeout=30",
            "--checks=not_a_server_error",
            config={"auth": {"wfc": {"path": _write_login(tmp_path, _login(token=_token())), "refresh_interval": 0}}},
        )
    finally:
        release.set()
    assert (hanging, len(api.calls_to("/api/protected"))) == (["/api/login"], 1)
    assert result == snapshot_cli
