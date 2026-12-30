from __future__ import annotations

import itertools
import re
import sys
import threading

import pytest
import requests
from flask import Flask, jsonify, request

import schemathesis.openapi
from schemathesis.auths import (
    REAUTH_BREAKER_THRESHOLD,
    TOKEN_FETCH_BREAKER_THRESHOLD,
    AuthContext,
    CachingAuthProvider,
    ReauthState,
    reauth_and_replay,
    refresh_auth,
    set_on_case,
)
from schemathesis.checks import not_a_server_error
from schemathesis.config import ApiKeyAuthConfig, ConfigError, DynamicTokenAuthConfig, SchemathesisConfig
from schemathesis.core.errors import AuthenticationError
from schemathesis.generation import GenerationMode
from schemathesis.specs.openapi.adapter.security import build_auth_provider
from schemathesis.specs.openapi.auths import (
    ApiKeyAuthProvider,
    DynamicTokenAuthProvider,
    HttpBearerAuthProvider,
)
from test.apps.fragments.schemas import linked_users
from test.apps.runtime import GraphQLApp
from test.utils import refusing_url

OAUTH2_SCHEME = {"type": "oauth2", "flows": {"password": {"tokenUrl": "/api/auth", "scopes": {}}}}


def _dynamic_auth(scheme, **overrides):
    return {"dynamic": {"openapi": {scheme: {"path": "/api/auth", "extract_selector": "/access_token", **overrides}}}}


def _run_cli(cli, app_runner, app, *flags, config, **kwargs):
    base_url = app_runner.openapi_url(app, path="")
    return cli.run(f"{base_url}/openapi.json", *flags, config={"base-url": base_url, **config}, **kwargs)


def _protected_app(ctx, scheme_name, scheme, **definition):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "operationId": "getProtected",
                    "security": [{scheme_name: []}],
                    **definition,
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={"securitySchemes": {scheme_name: scheme}},
    )
    return app


def _register_single_use_token(app):
    # Token is valid for exactly one request, so every later call must re-authenticate.
    state = {"issued": 0, "valid": None}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        state["issued"] += 1
        state["valid"] = f"tok{state['issued']}"
        return jsonify({"access_token": state["valid"]})

    @app.route("/protected")
    def protected():
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token != state["valid"]:
            return jsonify({"error": "unauthorized"}), 401
        state["valid"] = None
        return jsonify({"result": "ok"})

    return state


@pytest.mark.parametrize(
    "path,extract_from,extract_selector,expected",
    [
        ("/api/body-auth", "body", "/access_token", "test-token"),
        ("/api/nested-auth", "body", "/data/token", "test-token"),
        ("/api/header-auth", "header", "X-Auth-Token", "test-token"),
        ("/api/cookie-auth", "cookie", "SESSION", "s3ss10nt0k3n"),
        ("/api/bad-charset-auth/bogus-xyz", "body", "/access_token", "test-token"),
        ("/api/bad-charset-auth/undefined", "body", "/access_token", "test-token"),
        ("/api/bom-auth", "body", "/access_token", "test-token"),
        # Non-UTF-8 body with a truthfully declared legacy charset: `é` must survive, not become U+FFFD.
        ("/api/latin1-auth", "body", "/access_token", "café-token"),
    ],
)
def test_get_extracts_token(auth_operation, path, extract_from, extract_selector, expected):
    ctx = AuthContext(operation=auth_operation, app=None)
    provider = DynamicTokenAuthProvider(
        path=path,
        method="post",
        payload=None,
        extract_from=extract_from,
        extract_selector=extract_selector,
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(auth_operation.Case(), ctx) == expected


@pytest.mark.parametrize(
    "path,extract_from,extract_selector,match",
    [
        ("/api/fail", "body", "/access_token", "401"),
        ("/api/missing-key", "body", "/missing", "/missing"),
        ("/api/body-auth", "header", "X-Missing", "X-Missing"),
        ("/api/cookie-auth", "cookie", "MISSING", "MISSING"),
        ("/api/non-json", "body", "/token", "non-JSON"),
        ("/api/wrong-type", "body", "/token", "Expected a string"),
    ],
)
def test_get_raises_on_error(auth_operation, path, extract_from, extract_selector, match):
    ctx = AuthContext(operation=auth_operation, app=None)
    provider = DynamicTokenAuthProvider(
        path=path,
        method="post",
        payload=None,
        extract_from=extract_from,
        extract_selector=extract_selector,
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    with pytest.raises(AuthenticationError, match=match):
        provider.get(auth_operation.Case(), ctx)


@pytest.mark.parametrize("name", ["user[id]", "a@b"], ids=["brackets-in-name", "at-sign-in-name"])
def test_get_extracts_cookie_over_wsgi(ctx, name):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})

    @app.route("/api/auth", methods=["POST"])
    def auth():
        response = jsonify({})
        response.headers.add("Set-Cookie", "valueless; Path=/")
        response.headers.add("Set-Cookie", f"{name}=s3ss10nt0k3n; Path=/; Priority=High")
        return response

    operation = schemathesis.openapi.from_wsgi("/openapi.json", app)["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/auth",
        method="post",
        payload=None,
        extract_from="cookie",
        extract_selector=name,
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(operation.Case(), AuthContext(operation=operation, app=app)) == "s3ss10nt0k3n"


def test_authentication_error_provider_context():
    assert str(AuthenticationError("DynamicTokenAuthProvider", "get", "boom", include_common_causes=False)) == "boom"
    assert (
        str(AuthenticationError("MyAuth", "get", "boom", include_common_causes=False, include_provider_context=True))
        == "Error in 'MyAuth.get()': boom"
    )


def test_caching_provider_does_not_double_wrap_auth_error(auth_operation):
    inner = DynamicTokenAuthProvider(
        path="/api/fail",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    ctx = AuthContext(operation=auth_operation, app=None)
    with pytest.raises(AuthenticationError) as direct:
        inner.get(auth_operation.Case(), ctx)
    with pytest.raises(AuthenticationError) as cached:
        CachingAuthProvider(inner).get(auth_operation.Case(), ctx)
    assert str(cached.value) == str(direct.value)


def test_get_401_message_is_actionable_without_common_causes(auth_operation):
    provider = DynamicTokenAuthProvider(
        path="/api/fail",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    with pytest.raises(AuthenticationError) as exc:
        provider.get(auth_operation.Case(), AuthContext(operation=auth_operation, app=None))
    assert str(exc.value) == (
        "Auth endpoint rejected the credentials. Check the configured auth credentials.\n"
        "\n[401] Unauthorized:\n"
        '\n    `{"error":"unauthorized"}`'
    )


def test_fetch_http_forwards_tls_config(ctx, app_runner):
    app = Flask(__name__)

    @app.route("/api/auth", methods=["POST"])
    def auth():
        return jsonify({"access_token": "test-token"})

    schema = ctx.openapi.load_schema({"/data": {"get": {}}})
    schema.config.update(base_url=f"https://127.0.0.1:{app_runner.run_https_flask_app(app)}")
    schema.config.tls_verify = False
    operation = schema["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/auth",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(operation.Case(), AuthContext(operation=operation, app=None)) == "test-token"


def test_get_raises_on_connection_error(ctx, cli):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})
    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]

    auth_ctx = AuthContext(operation=operation, app=None)
    provider = DynamicTokenAuthProvider(
        path="/api/auth",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    with refusing_url() as url:
        schema.config.base_url = url
        with pytest.raises(AuthenticationError, match="Connection to auth endpoint failed"):
            provider.get(operation.Case(), auth_ctx)


def test_get_raises_on_missing_request_cert_file(ctx):
    app = ctx.openapi.make_flask_app({"/data": {"get": {}}})
    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]
    schema.config.request_cert = "/nonexistent/cert.pem"

    provider = DynamicTokenAuthProvider(
        path="/api/auth",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    with pytest.raises(AuthenticationError, match="Connection to auth endpoint failed"):
        provider.get(operation.Case(), AuthContext(operation=operation, app=None))


def _token_provider():
    return DynamicTokenAuthProvider(
        path="/api/auth",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )


def test_fetch_http_goes_through_configured_proxy(ctx, app_runner):
    proxy = Flask(__name__)

    @proxy.route("/api/auth", methods=["POST"])
    def auth():
        return jsonify({"access_token": "test-token"})

    schema = ctx.openapi.load_schema({"/data": {"get": {}}})
    schema.config.proxy = app_runner.openapi_url(proxy, path="")
    operation = schema["/data"]["GET"]
    with refusing_url() as url:
        schema.config.update(base_url=url)
        assert _token_provider().get(operation.Case(), AuthContext(operation=operation, app=None)) == "test-token"


def test_fetch_http_times_out_without_configured_timeout(ctx, silent_url):
    schema = ctx.openapi.load_schema({"/data": {"get": {}}})
    operation = schema["/data"]["GET"]
    schema.config.update(base_url=silent_url)
    with pytest.raises(AuthenticationError, match="Read timed out"):
        _token_provider().get(operation.Case(), AuthContext(operation=operation, app=None))


@pytest.mark.parametrize(
    "applier,token,expected_header,expected_value",
    [
        (HttpBearerAuthProvider(bearer=""), "my-token", "Authorization", "Bearer my-token"),
        (ApiKeyAuthProvider(value="", name="X-API-Key", location="header"), "my-key", "X-API-Key", "my-key"),
    ],
)
def test_set_applies_token(auth_operation, applier, token, expected_header, expected_value):
    case = auth_operation.Case()
    provider = DynamicTokenAuthProvider(
        path="/api/body-auth",
        method="post",
        payload=None,
        extract_from="body",
        extract_selector="/access_token",
        _applier=applier,
    )
    provider.set(case, token, None)
    assert case.headers[expected_header] == expected_value


def test_api_key_auth_unknown_location_is_noop(auth_operation):
    case = auth_operation.Case()
    provider = ApiKeyAuthProvider(value="", name="X-API-Key", location="unknown")

    provider.set(case, "secret", None)

    assert "X-API-Key" not in case.headers
    assert "X-API-Key" not in case.query
    assert "X-API-Key" not in case.cookies


@pytest.mark.parametrize(
    "scheme,message",
    [
        ({"path": "api/auth", "extract_selector": "/token"}, "Dynamic auth `path` must start with '/': 'api/auth'"),
        (
            {"path": "/api/auth", "extract_from": "body", "extract_selector": "access_token"},
            "Dynamic auth `extract_selector` must start with '/' when extract_from='body': 'access_token'",
        ),
        (
            {"path": "/api/auth", "extract_selector": "/token", "payload_content_type": ""},
            "Dynamic auth `payload_content_type` must be a non-empty media type string.",
        ),
    ],
)
def test_config_rejects_invalid_fields(scheme, message):
    with pytest.raises(ConfigError) as exc:
        SchemathesisConfig.from_dict({"auth": {"dynamic": {"openapi": {"BearerAuth": scheme}}}})
    assert str(exc.value) == message


@pytest.fixture
def form_auth_app(ctx):
    app = ctx.openapi.make_flask_app({"/data": {"get": {"operationId": "getData"}}})
    received: dict = {}

    @app.route("/api/form-auth", methods=["POST"])
    def form_auth():
        received["content_type"] = request.content_type
        received["form"] = dict(request.form)
        received["raw"] = request.get_data(as_text=True)
        return jsonify({"access_token": "form-token"})

    return app, received


def test_form_payload_sent_as_urlencoded(ctx, form_auth_app):
    app, received = form_auth_app
    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/form-auth",
        method="post",
        payload={"grant_type": "password", "username": "alice", "password": "s3cret"},
        payload_content_type="application/x-www-form-urlencoded",
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(operation.Case(), AuthContext(operation=operation, app=None)) == "form-token"
    assert received == {
        "content_type": "application/x-www-form-urlencoded",
        "form": {"grant_type": "password", "username": "alice", "password": "s3cret"},
        "raw": "grant_type=password&username=alice&password=s3cret",
    }


def test_json_payload_default_unchanged(ctx, form_auth_app):
    app, received = form_auth_app

    @app.route("/api/json-auth", methods=["POST"])
    def json_auth():
        received["content_type"] = request.content_type
        received["json"] = request.get_json(silent=True)
        return jsonify({"access_token": "json-token"})

    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/json-auth",
        method="post",
        payload={"username": "alice", "password": "s3cret"},
        payload_content_type="application/json",
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(operation.Case(), AuthContext(operation=operation, app=None)) == "json-token"
    assert received == {
        "content_type": "application/json",
        "json": {"username": "alice", "password": "s3cret"},
    }


def test_custom_json_variant_content_type(ctx, form_auth_app):
    app, received = form_auth_app

    @app.route("/api/vnd-auth", methods=["POST"])
    def vnd_auth():
        received["content_type"] = request.content_type
        received["json"] = request.get_json(silent=True, force=True)
        return jsonify({"access_token": "vnd-token"})

    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/vnd-auth",
        method="post",
        payload={"key": "value"},
        payload_content_type="application/vnd.api+json; charset=utf-8",
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    assert provider.get(operation.Case(), AuthContext(operation=operation, app=None)) == "vnd-token"
    assert received == {
        "content_type": "application/vnd.api+json; charset=utf-8",
        "json": {"key": "value"},
    }


def test_unsupported_content_type_raises_at_runtime(ctx, form_auth_app):
    app, _ = form_auth_app
    schema = ctx.openapi.load_app_schema(app)
    operation = schema["/data"]["GET"]
    provider = DynamicTokenAuthProvider(
        path="/api/form-auth",
        method="post",
        payload={"key": "value"},
        payload_content_type="application/xml",
        extract_from="body",
        extract_selector="/access_token",
        _applier=HttpBearerAuthProvider(bearer=""),
    )
    with pytest.raises(AuthenticationError, match="Unsupported payload_content_type 'application/xml'"):
        provider.get(operation.Case(), AuthContext(operation=operation, app=None))


@pytest.mark.parametrize(
    "openapi_schemes,dynamic_schemes,message",
    [
        (
            {"BearerAuth": {"bearer": "token"}},
            {"BearerAuth": {"path": "/api/auth", "extract_selector": "/token"}},
            "Scheme 'BearerAuth' appears in both auth.openapi and auth.dynamic.openapi. Use one or the other.",
        ),
        (
            {"BearerAuth": {"bearer": "token"}, "ApiKeyAuth": {"api_key": "key"}},
            {
                "BearerAuth": {"path": "/api/auth", "extract_selector": "/token"},
                "ApiKeyAuth": {"path": "/api/auth", "extract_selector": "/token"},
            },
            "Schemes 'ApiKeyAuth', 'BearerAuth' appear in both auth.openapi and auth.dynamic.openapi. "
            "Use one or the other.",
        ),
    ],
)
def test_config_rejects_overlapping_schemes(openapi_schemes, dynamic_schemes, message):
    with pytest.raises(ConfigError) as exc:
        SchemathesisConfig.from_dict({"auth": {"openapi": openapi_schemes, "dynamic": {"openapi": dynamic_schemes}}})
    assert str(exc.value) == message


@pytest.mark.parametrize(
    "scheme,match",
    [
        ({"type": "http", "scheme": "basic"}, "http/basic"),
    ],
)
def test_build_auth_provider_rejects_unsupported_scheme(scheme, match):
    config = DynamicTokenAuthConfig(path="/api/auth", extract_selector="/token")
    with pytest.raises(ConfigError, match=match):
        build_auth_provider(config, scheme)


@pytest.mark.parametrize(
    "scheme",
    [
        OAUTH2_SCHEME,
        {"type": "openIdConnect", "openIdConnectUrl": "https://example.com/.well-known/openid-configuration"},
    ],
    ids=["oauth2", "openIdConnect"],
)
def test_build_auth_provider_applies_bearer_token_schemes(auth_operation, scheme):
    config = DynamicTokenAuthConfig(path="/api/auth", extract_selector="/access_token")
    provider = build_auth_provider(config, scheme)
    case = auth_operation.Case()
    provider.set(case, "my-token", None)
    assert case.headers["Authorization"] == "Bearer my-token"


def test_build_auth_provider_keeps_configured_retry_on():
    config = DynamicTokenAuthConfig(path="/api/auth", extract_selector="/access_token", retry_on=[401, 419])
    provider = build_auth_provider(config, {"type": "http", "scheme": "bearer"})
    assert provider.retry_on == [401, 419]


def test_reauth_state_not_shared_across_calls(ctx):
    # Each `call_and_validate` gets a fresh breaker, so one tripped call leaves reactive refresh on for later calls.
    schema = ctx.openapi.load_schema({"/a": {"get": {}}})
    tripped = schema.reauth_state
    for _ in range(REAUTH_BREAKER_THRESHOLD):
        tripped.note_refresh_failure()
    assert tripped.disabled is True
    assert schema.reauth_state.disabled is False


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_unused_dynamic_auth_warning(ctx, cli, app_runner, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/data": {
                "get": {
                    "operationId": "getData",
                    "security": [{"BearerAuth": []}],
                }
            }
        },
        components={
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
    )
    assert (
        _run_cli(
            cli,
            app_runner,
            app,
            "--phases=fuzzing",
            "--mode=positive",
            "-n 1",
            config={"auth": _dynamic_auth("NonExistentAuth")},
        )
        == snapshot_cli
    )


def test_dynamic_auth_unsupported_scheme_type_reported(ctx, cli, app_runner, snapshot_cli):
    app = _protected_app(ctx, "MutualTLS", {"type": "mutualTLS"})
    assert (
        _run_cli(
            cli,
            app_runner,
            app,
            "--phases=fuzzing",
            "--mode=positive",
            "-n 1",
            config={"auth": _dynamic_auth("MutualTLS")},
        )
        == snapshot_cli
    )


def _token_body(token):
    return jsonify({"access_token": token})


def _session_cookie(token):
    response = jsonify({})
    response.set_cookie("SESSION", token, path="/")
    return response


@pytest.mark.parametrize(
    ("scheme_name", "scheme", "overrides", "issue", "read_credential", "token", "expected"),
    [
        (
            "BearerAuth",
            {"type": "http", "scheme": "bearer"},
            {},
            _token_body,
            lambda: request.headers.get("Authorization", ""),
            "dynamic-token",
            "Bearer dynamic-token",
        ),
        (
            "SessionCookie",
            {"type": "apiKey", "in": "cookie", "name": "SESSION"},
            {"extract_from": "cookie", "extract_selector": "SESSION"},
            _session_cookie,
            lambda: request.cookies.get("SESSION"),
            "s3ss10nt0k3n",
            "s3ss10nt0k3n",
        ),
        (
            "OAuth2",
            OAUTH2_SCHEME,
            {},
            _token_body,
            lambda: request.headers.get("Authorization", ""),
            "dynamic-token",
            "Bearer dynamic-token",
        ),
        (
            "ApiKeyAuth",
            {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            {},
            _token_body,
            lambda: request.headers.get("X-API-Key", ""),
            "dynamic-key",
            "dynamic-key",
        ),
    ],
    ids=["bearer", "cookie", "oauth2", "api-key"],
)
def test_dynamic_auth_integration(
    ctx, cli, app_runner, snapshot_cli, scheme_name, scheme, overrides, issue, read_credential, token, expected
):
    app = _protected_app(ctx, scheme_name, scheme)

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        return issue(token)

    @app.route("/protected")
    def protected():
        if read_credential() != expected:
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"result": "ok"})

    assert (
        _run_cli(
            cli,
            app_runner,
            app,
            "--include-path=/protected",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 3",
            config={"auth": _dynamic_auth(scheme_name, **overrides)},
        )
        == snapshot_cli
    )


def _run_dynamic_auth_test(testdir, toml, app_source, test_body):
    testdir.makefile(".toml", schemathesis=toml)
    testdir.makepyfile(
        f"""{app_source}@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    {test_body}
"""
    )
    return testdir.runpytest("-s")


@pytest.mark.parametrize(
    ("toml", "app_source"),
    [
        pytest.param(
            """
[auth.dynamic.openapi.BearerAuth]
path = "/api/auth"
extract_selector = "/access_token"
""",
            """
import schemathesis
from flask import Flask, jsonify, request
from hypothesis import Phase, settings

app = Flask("test")

@app.route("/openapi.json")
def spec():
    return {
        "openapi": "3.0.0",
        "info": {"title": "Test", "version": "1.0"},
        "paths": {
            "/protected": {
                "get": {
                    "security": [{"BearerAuth": []}],
                    "responses": {"200": {"description": "OK"}}
                }
            }
        },
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"}
            }
        },
    }

@app.route("/api/auth", methods=["POST"])
def auth():
    return jsonify({"access_token": "secret-token"})

@app.route("/protected")
def protected():
    auth_header = request.headers.get("Authorization", "")
    if auth_header == "Bearer secret-token":
        return jsonify({"result": "ok"})
    return jsonify({"error": "unauthorized"}), 401

schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

""",
            id="wsgi-bearer",
        ),
        pytest.param(
            """
[auth.dynamic.openapi.SessionCookie]
path = "/api/auth"
extract_from = "cookie"
extract_selector = "SESSION"
""",
            """
import schemathesis
from flask import Flask, jsonify, request
from hypothesis import Phase, settings

app = Flask("test")

@app.route("/openapi.json")
def spec():
    return {
        "openapi": "3.0.0",
        "info": {"title": "Test", "version": "1.0"},
        "paths": {
            "/protected": {
                "get": {
                    "security": [{"SessionCookie": []}],
                    "responses": {"200": {"description": "OK"}}
                }
            }
        },
        "components": {
            "securitySchemes": {
                "SessionCookie": {"type": "apiKey", "in": "cookie", "name": "SESSION"}
            }
        },
    }

@app.route("/api/auth", methods=["POST"])
def auth():
    response = jsonify({})
    response.set_cookie("OTHER", "junk")
    response.set_cookie("SESSION", "s3ss10nt0k3n", path="/")
    return response

@app.route("/protected")
def protected():
    if request.cookies.get("SESSION") == "s3ss10nt0k3n":
        return jsonify({"result": "ok"})
    return jsonify({"error": "unauthorized"}), 401

schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

""",
            id="wsgi-cookie",
        ),
        pytest.param(
            """
[auth.dynamic.openapi.HTTPBearer]
path = "/api/auth"
extract_selector = "/access_token"
""",
            """
import schemathesis
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from hypothesis import Phase, settings

app = FastAPI()
security = HTTPBearer(auto_error=False)

@app.post("/api/auth", include_in_schema=False)
async def auth():
    return {"access_token": "secret-token"}

@app.get("/protected")
async def protected(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if credentials is None or credentials.credentials != "secret-token":
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"result": "ok"}

schema = schemathesis.openapi.from_asgi("/openapi.json", app)

""",
            id="asgi-bearer",
        ),
        pytest.param(
            """
[auth.dynamic.openapi.SessionCookie]
path = "/api/auth"
extract_from = "cookie"
extract_selector = "SESSION"
""",
            """
import schemathesis
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import APIKeyCookie
from hypothesis import Phase, settings

app = FastAPI()
session_cookie = APIKeyCookie(name="SESSION", scheme_name="SessionCookie", auto_error=False)

@app.post("/api/auth", include_in_schema=False)
async def auth(response: Response):
    response.set_cookie("OTHER", "junk")
    response.set_cookie("SESSION", "s3ss10nt0k3n", path="/")
    return {}

@app.get("/protected")
async def protected(session: str = Depends(session_cookie)):
    if session != "s3ss10nt0k3n":
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"result": "ok"}

schema = schemathesis.openapi.from_asgi("/openapi.json", app)

""",
            id="asgi-cookie",
        ),
    ],
)
def test_dynamic_auth_e2e(testdir, toml, app_source):
    result = _run_dynamic_auth_test(
        testdir, toml, app_source, "response = case.call()\n    assert response.status_code == 200"
    )
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("toml", "app_source", "message"),
    [
        pytest.param(
            """
[auth.dynamic.openapi.BearerAuth]
path = "/api/auth"
extract_selector = "/access_token"
""",
            """
import schemathesis
from flask import Flask, jsonify
from hypothesis import Phase, settings

app = Flask("test")
app.config["TESTING"] = True

@app.route("/openapi.json")
def spec():
    return {
        "openapi": "3.0.0",
        "info": {"title": "Test", "version": "1.0"},
        "paths": {
            "/data": {
                "get": {
                    "security": [{"BearerAuth": []}],
                    "responses": {"200": {"description": "OK"}}
                }
            }
        },
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"}
            }
        },
    }

@app.route("/api/auth", methods=["POST"])
def auth():
    raise RuntimeError("auth endpoint crashed")

@app.route("/data")
def data():
    return jsonify({"result": "ok"})

schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

""",
            "*WSGI auth request failed*",
            id="wsgi",
        ),
        pytest.param(
            """
[auth.dynamic.openapi.HTTPBearer]
path = "/api/auth"
extract_selector = "/access_token"
""",
            """
import schemathesis
from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from hypothesis import Phase, settings

app = FastAPI()
security = HTTPBearer(auto_error=False)

@app.post("/api/auth", include_in_schema=False)
async def auth():
    raise RuntimeError("auth endpoint crashed")

@app.get("/protected")
async def protected(credentials: HTTPAuthorizationCredentials = Depends(security)):
    return {"result": "ok"}

schema = schemathesis.openapi.from_asgi("/openapi.json", app)

""",
            "*ASGI auth request failed*",
            id="asgi",
        ),
    ],
)
def test_dynamic_auth_transport_error(testdir, toml, app_source, message):
    result = _run_dynamic_auth_test(testdir, toml, app_source, "case.call()")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([message])


def test_per_test_auth_skipped_for_negated_security_header(ctx, testdir):
    raw_schema = ctx.openapi.build_schema(
        {"/protected": {"get": {"security": [{"ApiKeyAuth": []}]}}},
        components={"securitySchemes": {"ApiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"}}},
    )
    testdir.make_test(
        """
class Static:
    def get(self, case, context):
        return "secret"

    def set(self, case, data, context):
        case.headers["X-API-Key"] = data

@schema.auth(Static)
@schema.parametrize()
@settings(max_examples=5, phases=[Phase.generate])
def test_api(case):
    assert case.headers.get("X-API-Key") != "secret"
""",
        schema=raw_schema,
        generation_modes=[GenerationMode.NEGATIVE],
    )
    result = testdir.runpytest()
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("cache_by_key", [None, lambda case, ctx: "k"], ids=["unkeyed", "keyed"])
def test_refresh_auth_refetches(auth_operation, cache_by_key):
    tokens = iter(["old", "new"])

    @schemathesis.auth(retry_on=[401], cache_by_key=cache_by_key)
    class Rotating:
        def get(self, case, ctx):
            return next(tokens)

        def set(self, case, data, ctx):
            case.headers = case.headers or {}
            case.headers["Authorization"] = f"Bearer {data}"

    case = auth_operation.Case()
    set_on_case(case, AuthContext(operation=auth_operation, app=None), None)
    assert case.headers["Authorization"] == "Bearer old"
    refresh_auth(case)
    assert case.headers["Authorization"] == "Bearer new"


def test_refresh_failure_keeps_original_response(auth_operation, response_factory):

    @schemathesis.auth(retry_on=[401])
    class Dead:
        def get(self, case, ctx):
            raise AuthenticationError("Dead", "get", "credentials revoked")

        def set(self, case, data, ctx):
            case.headers["Authorization"] = f"Bearer {data}"

    case = auth_operation.Case()
    case._has_explicit_auth = True
    initial = response_factory.requests(status_code=401)
    state = ReauthState(retry_on_statuses=frozenset({401}))

    def recall():
        raise AssertionError("must not replay when the refresh itself failed")

    assert reauth_and_replay(case, initial, state, recall) is initial
    assert state.reauth_count == 0
    assert state._consecutive_failures == 1


def test_replay_transport_error_keeps_initial_response(auth_operation, response_factory):
    case = auth_operation.Case()
    case._has_explicit_auth = True
    initial = response_factory.requests(status_code=401)
    state = ReauthState(retry_on_statuses=frozenset({401}))

    def recall():
        raise requests.ConnectionError("connection dropped on replay")

    assert reauth_and_replay(case, initial, state, recall) is initial
    assert state.reauth_count == 0


def _load_with_counted_tokens(app):
    # Every login returns the next token.
    tokens = itertools.count(1)

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        return jsonify({"access_token": f"token-{next(tokens)}"})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    schema.config.auth.dynamic.schemes["BearerAuth"] = DynamicTokenAuthConfig(
        path="/api/auth", extract_selector="/access_token"
    )
    return schema


# A WSGI-loaded schema must refetch its token through the in-process app, not real outbound HTTP.
def test_refresh_auth_wsgi_propagates_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "operationId": "getProtected",
                    "security": [{"BearerAuth": []}],
                }
            }
        },
        components={
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
    )
    schema = _load_with_counted_tokens(app)
    operation = schema["/protected"]["GET"]
    case = operation.Case()
    set_on_case(case, AuthContext(operation=operation, app=operation.app), None)
    assert case.headers["Authorization"] == "Bearer token-1"

    refresh_auth(case)

    assert case.headers["Authorization"] == "Bearer token-2"


def test_refresh_auth_keeps_static_scheme(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "security": [{"ApiKeyAuth": [], "BearerAuth": []}],
                }
            }
        },
        components={
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
    )
    schema = _load_with_counted_tokens(app)
    schema.config.auth.openapi.schemes["ApiKeyAuth"] = ApiKeyAuthConfig(api_key="static-key")
    operation = schema["/protected"]["GET"]
    case = operation.Case()
    set_on_case(case, AuthContext(operation=operation, app=operation.app), None)
    assert dict(case.headers) == {"X-API-Key": "static-key", "Authorization": "Bearer token-1"}

    refresh_auth(case)

    assert dict(case.headers) == {"X-API-Key": "static-key", "Authorization": "Bearer token-2"}


BEARER_SCHEME = {"type": "http", "scheme": "bearer"}


def _record_tokens(app, *, accepts):
    sent = []

    @app.route("/protected")
    def protected():
        value = request.headers.get("Authorization") or request.args.get("token") or request.cookies.get("token")
        sent.append(int(value.removeprefix("Bearer ").removeprefix("token-")))
        if accepts(sent):
            return jsonify({"result": "ok"})
        return jsonify({"error": "unauthorized"}), 401

    return sent


def _authenticated_cases(operation, count):
    cases = [operation.Case() for _ in range(count)]
    for case in cases:
        set_on_case(case, AuthContext(operation=operation, app=operation.app), None)
    return cases


@pytest.mark.parametrize(
    "scheme",
    [
        BEARER_SCHEME,
        {"type": "apiKey", "in": "query", "name": "token"},
        {"type": "apiKey", "in": "cookie", "name": "token"},
    ],
    ids=["header", "query", "cookie"],
)
def test_rejected_cases_share_one_relogin(ctx, scheme):
    app = _protected_app(ctx, "BearerAuth", scheme)
    sent = _record_tokens(app, accepts=lambda sent: sent[-1] != 1)
    operation = _load_with_counted_tokens(app)["/protected"]["GET"]

    for case in _authenticated_cases(operation, 3):
        assert case.call_and_validate(checks=[not_a_server_error]).status_code == 200

    assert sent == [1, 2, 1, 2, 1, 2]


def test_workers_starting_together_share_one_login(ctx):
    schemes = [f"Scheme{index}" for index in range(30)]
    app = ctx.openapi.make_flask_app(
        {f"/{scheme}": {"get": {"security": [{scheme: []}]}} for scheme in schemes},
        components={"securitySchemes": {scheme: dict(BEARER_SCHEME) for scheme in schemes}},
    )
    logins = []

    @app.route("/api/auth/<scheme>", methods=["POST"])
    def login(scheme):
        logins.append(scheme)
        return jsonify({"access_token": scheme})

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    for scheme in schemes:
        schema.config.auth.dynamic.schemes[scheme] = DynamicTokenAuthConfig(
            path=f"/api/auth/{scheme}", extract_selector="/access_token"
        )
    operations = [schema[f"/{scheme}"]["GET"] for scheme in schemes]
    barrier = threading.Barrier(8)

    def authenticate():
        for operation in operations:
            barrier.wait()
            _authenticated_cases(operation, 1)

    # Switching threads often makes the race between first users likely.
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    threads = [threading.Thread(target=authenticate) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sys.setswitchinterval(previous)

    assert logins == schemes


def test_rejected_case_sent_without_auth_does_not_relogin(ctx):
    app = _protected_app(ctx, "BearerAuth", BEARER_SCHEME)
    sent = []

    @app.route("/protected")
    def protected():
        sent.append(request.headers.get("Authorization"))
        return jsonify({"error": "unauthorized"}), 401

    (case,) = _authenticated_cases(_load_with_counted_tokens(app)["/protected"]["GET"], 1)

    assert case.call_and_validate(auth=None, checks=[not_a_server_error]).status_code == 401
    assert sent == [None]


@pytest.mark.parametrize("cache_by_key", [None, lambda case, ctx: ctx.operation.label], ids=["unkeyed", "keyed"])
def test_rejected_cases_share_one_relogin_of_custom_provider(ctx, cache_by_key):
    app = _protected_app(ctx, "BearerAuth", BEARER_SCHEME)
    sent = _record_tokens(app, accepts=lambda sent: sent[-1] != 1)
    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    tokens = itertools.count(1)

    @schema.auth(cache_by_key=cache_by_key).apply_to(path="/protected")
    class TokenAuth:
        def get(self, case, context):
            return {"token": next(tokens)}

        def set(self, case, data, context):
            case.headers["Authorization"] = f"Bearer {data['token']}"

    for case in _authenticated_cases(schema["/protected"]["GET"], 3):
        assert case.call_and_validate(checks=[not_a_server_error]).status_code == 200

    assert sent == [1, 2, 1, 2, 1, 2]


# With single-use tokens the newer cached one is already spent, so only another login can recover the request.
def test_relogin_after_newer_cached_token_is_rejected(ctx):
    app = _protected_app(ctx, "BearerAuth", BEARER_SCHEME)
    sent = _record_tokens(app, accepts=lambda sent: sent.count(sent[-1]) == 1)
    operation = _load_with_counted_tokens(app)["/protected"]["GET"]
    state = ReauthState(retry_on_statuses=frozenset({401}))

    for case in _authenticated_cases(operation, 4):
        assert reauth_and_replay(case, case.call(), state, case.call).status_code == 200

    assert sent == [1, 1, 2, 1, 2, 3, 1, 3, 4]


# A login revokes earlier tokens, so a needless one makes the other worker's replay fail.
def test_relogin_keeps_token_another_worker_is_replaying_with(ctx):
    app = _protected_app(ctx, "BearerAuth", BEARER_SCHEME)
    sent = _record_tokens(app, accepts=lambda sent: sent[-1] == max(2, *sent))
    operation = _load_with_counted_tokens(app)["/protected"]["GET"]
    state = ReauthState(retry_on_statuses=frozenset({401}))
    first, second = _authenticated_cases(operation, 2)

    def replay_after_the_other_worker():
        assert reauth_and_replay(second, second.call(), state, second.call).status_code == 200
        return first.call()

    assert reauth_and_replay(first, first.call(), state, replay_after_the_other_worker).status_code == 200
    assert sent == [1, 1, 2, 2]


def test_rejected_case_logs_in_once_per_scheme(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/bearer": {"get": {"security": [{"Bearer": []}]}},
            "/both": {"get": {"security": [{"Bearer": [], "ApiKey": []}]}},
        },
        components={
            "securitySchemes": {"Bearer": BEARER_SCHEME, "ApiKey": {"type": "apiKey", "in": "header", "name": "X-Key"}}
        },
    )
    logins = {"Bearer": itertools.count(1), "ApiKey": itertools.count(1)}
    sent = []

    @app.route("/login/<scheme>", methods=["POST"])
    def login(scheme):
        return jsonify({"access_token": str(next(logins[scheme]))})

    @app.route("/bearer")
    def bearer():
        return jsonify({}), 401 if request.headers["Authorization"] == "Bearer 1" else 200

    @app.route("/both")
    def both():
        sent.append((request.headers["Authorization"], request.headers["X-Key"]))
        return jsonify({}), 200 if sent[-1] == ("Bearer 3", "2") else 401

    schema = schemathesis.openapi.from_wsgi("/openapi.json", app)
    for scheme in logins:
        schema.config.auth.dynamic.schemes[scheme] = DynamicTokenAuthConfig(
            path=f"/login/{scheme}", extract_selector="/access_token"
        )
    cases = [case for path in ("/bearer", "/both") for case in _authenticated_cases(schema[path]["GET"], 1)]

    for case in cases:
        assert case.call_and_validate(checks=[not_a_server_error]).status_code == 200

    assert sent == [("Bearer 1", "1"), ("Bearer 2", "2"), ("Bearer 3", "2")]


# A single-use token 401s after first use; the hook re-authenticates and replays, recording the recovered 2xx.
def test_reauth_recovers_expired_token(ctx, cli, app_runner, tmp_path, snapshot_cli, snapshot_html):
    app = _protected_app(
        ctx, "OAuth2", OAUTH2_SCHEME, parameters=[ctx.openapi.parameter("query", "key", {"type": "string"})]
    )
    state = _register_single_use_token(app)
    report_dir = tmp_path / "report"

    result = _run_cli(
        cli,
        app_runner,
        app,
        "--include-path=/protected",
        "--phases=fuzzing",
        "--mode=positive",
        "-n 4",
        "--seed=42",
        f"--report-html-path={report_dir}",
        config={
            "checks": {"positive_data_acceptance": {"expected-statuses": ["2xx"]}},
            "auth": _dynamic_auth("OAuth2", retry_on=[401]),
        },
    )
    assert result == snapshot_cli
    assert state["issued"] >= 2
    assert (report_dir / "index.html").read_text(encoding="utf-8") == snapshot_html


# Single-use tokens: every token fetched after the first recovers one request.
@pytest.mark.parametrize(
    "args",
    [("run", "--phases=stateful", "--max-examples=10"), ("fuzz", "--max-time=30")],
    ids=["stateful", "fuzz"],
)
def test_reauth_recovers_expired_token_in_multi_step_runs(ctx, cli, app_runner, args):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "operationId": "getProtected",
                    "security": [{"OAuth2": []}],
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "string"})],
                    "responses": {
                        "200": {
                            "description": "OK",
                            "links": {
                                "Again": {
                                    "operationId": "getProtected",
                                    "parameters": {"key": "$response.body#/result"},
                                }
                            },
                        },
                        "401": {"description": "Unauthorized"},
                    },
                }
            }
        },
        components={"securitySchemes": {"OAuth2": OAUTH2_SCHEME}},
    )
    state = _register_single_use_token(app)
    # Fuzzing ends once the hook stops accepting cases, so the request count does not depend on machine speed.
    module = ctx.write_pymodule(
        """
CALLS = []

@schemathesis.hook
def filter_case(context, case):
    CALLS.append(1)
    return len(CALLS) <= 10
"""
    )
    command, *flags = args
    base_url = app_runner.openapi_url(app, path="")

    result = cli.main(
        command,
        f"{base_url}/openapi.json",
        *flags,
        "--mode=positive",
        "--seed=42",
        config={"base-url": base_url, "auth": _dynamic_auth("OAuth2", retry_on=[401])},
        hooks=module,
    )
    reported = re.search(r"Re-authenticated (\d+) time", result.stdout)
    assert reported is not None, result.stdout
    assert int(reported.group(1)) == state["issued"] - 1


def test_reauth_failure_in_html_report(ctx, cli, app_runner, tmp_path, snapshot_html):
    app = _protected_app(ctx, "OAuth2", OAUTH2_SCHEME)
    auth_calls = itertools.count()

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        if next(auth_calls) == 0:
            return jsonify({"access_token": "expired"})
        return jsonify({"error": "invalid credentials"}), 401

    @app.route("/protected")
    def protected():
        return jsonify({"error": "unauthorized"}), 401

    report_dir = tmp_path / "report"
    _run_cli(
        cli,
        app_runner,
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "-n 1",
        "--seed=42",
        f"--report-html-path={report_dir}",
        config={"auth": _dynamic_auth("OAuth2", retry_on=[401])},
    )
    assert (report_dir / "index.html").read_text(encoding="utf-8") == snapshot_html


# A negated-security case expects its 401, so the hook must not re-authenticate for it.
def test_negative_auth_case_does_not_reauth(ctx, cli, app_runner):
    app = _protected_app(ctx, "ApiKeyAuth", {"type": "apiKey", "in": "header", "name": "X-API-Key"})
    token_requests = []

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        token_requests.append(request.path)
        return jsonify({"access_token": "valid-token"})

    @app.route("/protected")
    def protected():
        if request.headers.get("X-API-Key", "") != "valid-token":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"result": "ok"})

    _run_cli(
        cli,
        app_runner,
        app,
        "--include-path=/protected",
        "--phases=coverage",
        "--mode=all",
        "-n 15",
        config={"auth": _dynamic_auth("ApiKeyAuth", retry_on=[401])},
    )
    assert token_requests == ["/api/auth"]


# A no-auth operation's incidental 401 must not trigger a re-authentication that invalidates the shared token cache.
def test_oauth2_case_without_explicit_auth_does_not_reauth(ctx, cli, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/public": {
                "get": {
                    "operationId": "getPublic",
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            },
            "/protected": {
                "get": {
                    "operationId": "getProtected",
                    "security": [{"OAuth2": []}],
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            },
        },
        components={
            "securitySchemes": {
                "OAuth2": OAUTH2_SCHEME,
            }
        },
    )
    hits = {"auth": 0}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        hits["auth"] += 1
        return jsonify({"access_token": "t"})

    @app.route("/public")
    def public():
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/protected")
    def protected():
        if request.headers.get("Authorization") == "Bearer t":
            return jsonify({"result": "ok"})
        return jsonify({"error": "unauthorized"}), 401

    _run_cli(
        cli,
        app_runner,
        app,
        "--phases=coverage",
        "--mode=all",
        "-n 15",
        config={
            "checks": {
                "negative_data_rejection": {"enabled": False},
                "positive_data_acceptance": {"enabled": False},
            },
            "auth": _dynamic_auth("OAuth2", retry_on=[401]),
        },
    )
    assert hits["auth"] <= 2


# Login works until it starts rejecting the credentials: the run warns and stops hitting the login endpoint.
def test_breaker_bounds_login_attempts(ctx, cli, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            f"/r{i}": {
                "get": {
                    "operationId": f"g{i}",
                    "security": [{"OAuth2": []}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
            for i in range(6)
        },
        components={
            "securitySchemes": {
                "OAuth2": OAUTH2_SCHEME,
            }
        },
    )
    hits = {"auth": 0, "api": 0}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        hits["auth"] += 1
        if hits["auth"] == 1:
            return jsonify({"access_token": "t"})
        return jsonify({"error": "invalid credentials"}), 401

    def _expires_after_first_call():
        hits["api"] += 1
        if hits["api"] == 1 and request.headers.get("Authorization") == "Bearer t":
            return jsonify({"result": "ok"})
        return jsonify({"error": "unauthorized"}), 401

    for i in range(6):
        app.add_url_rule(f"/r{i}", f"r{i}", _expires_after_first_call)

    result = _run_cli(
        cli,
        app_runner,
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "-n 1",
        config={"auth": _dynamic_auth("OAuth2", retry_on=[401])},
    )
    assert hits["auth"] <= 4
    assert result.stdout.count("⚠️ Authentication stopped working mid-run - credentials likely invalidated") == 1


# A test changed the login password: re-login after an unrelated 401 fails, while the issued token still works.
def test_failed_reactive_refresh_keeps_last_token(ctx, cli, app_runner):
    app = _protected_app(
        ctx, "OAuth2", OAUTH2_SCHEME, parameters=[ctx.openapi.parameter("query", "key", {"type": "string"})]
    )
    logins = itertools.count()
    sent = []

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        if next(logins) == 0:
            return jsonify({"access_token": "t"})
        return jsonify({"error": "invalid credentials"}), 401

    @app.route("/protected")
    def protected():
        authorization = request.headers.get("Authorization")
        sent.append(authorization)
        if len(sent) == 1 or authorization != "Bearer t":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"result": "ok"})

    _run_cli(
        cli,
        app_runner,
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "-n 1",
        "--max-examples=10",
        "--seed=42",
        config={"checks": {"ignored_auth": {"enabled": False}}, "auth": _dynamic_auth("OAuth2", retry_on=[401])},
    )
    assert sent == ["Bearer t"] * 10


# An API that returns 401 for unknown ids keeps returning 401 after a successful re-login: credentials are fine.
def test_401_after_successful_relogin_is_not_invalidated_credentials(ctx, cli, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/tools/{id}": {
                "get": {
                    "operationId": "getTool",
                    "security": [{"OAuth2": []}],
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={
            "securitySchemes": {
                "OAuth2": OAUTH2_SCHEME,
            }
        },
    )
    hits = {"auth": 0}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        hits["auth"] += 1
        return jsonify({"access_token": "t"})

    @app.route("/tools/<id>")
    def get_tool(id):
        return jsonify({"detail": "We could not find what you're looking for :/"}), 401

    result = _run_cli(
        cli,
        app_runner,
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "-n 10",
        config={"auth": _dynamic_auth("OAuth2", retry_on=[401])},
    )
    assert "credentials likely invalidated" not in result.stdout
    assert hits["auth"] == 2


# A dead login endpoint is hit a bounded number of times across the whole run, not once per generated case.
def test_dead_login_endpoint_does_not_storm(ctx, cli, app_runner):
    app = _protected_app(
        ctx, "OAuth2", OAUTH2_SCHEME, parameters=[ctx.openapi.parameter("query", "key", {"type": "string"})]
    )
    hits = {"auth": 0}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        hits["auth"] += 1
        return jsonify({"error": "locked"}), 401

    @app.route("/protected")
    def protected():
        return jsonify({"result": "ok"})

    _run_cli(
        cli,
        app_runner,
        app,
        "--include-path=/protected",
        "--phases=fuzzing",
        "--mode=positive",
        "-n 20",
        config={"auth": _dynamic_auth("OAuth2", retry_on=[401])},
    )
    assert hits["auth"] <= TOKEN_FETCH_BREAKER_THRESHOLD


# A programmatic @schemathesis.auth provider with retry_on re-authenticates like a config-dynamic scheme in a full run.
# The server checks the API key first, so a generated one would fail every replay after re-login.
def test_custom_provider_reauth_recovers_with_alternative_security_scheme(ctx, cli, app_runner):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "security": [{"ApiKey": []}, {"Bearer": []}],
                    "parameters": [ctx.openapi.parameter("query", "key", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={
            "securitySchemes": {
                "ApiKey": {"type": "apiKey", "name": "X-Api-Key", "in": "header"},
                "Bearer": {"type": "http", "scheme": "bearer"},
            }
        },
    )
    state = {"issued": 0, "valid": None}

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        state["issued"] += 1
        state["valid"] = f"tok{state['issued']}"
        return jsonify({"access_token": state["valid"]})

    @app.route("/protected")
    def protected():
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if "X-Api-Key" in request.headers or token != state["valid"]:
            return jsonify({"error": "unauthorized"}), 401
        state["valid"] = None
        return jsonify({"result": "ok"})

    base_url = app_runner.openapi_url(app, path="")
    module = ctx.write_pymodule(
        f"""
import requests

@schemathesis.auth(retry_on=[401])
class TokenAuth:
    def get(self, case, context):
        response = requests.post("{base_url}/api/auth")
        return response.json()["access_token"]

    def set(self, case, data, context):
        case.headers = case.headers or {{}}
        case.headers["Authorization"] = f"Bearer {{data}}"
"""
    )
    result = cli.run(
        f"{base_url}/openapi.json",
        "--include-path=/protected",
        "--phases=fuzzing",
        "--mode=positive",
        "--max-examples=10",
        config={
            "base-url": base_url,
            "checks": {"positive_data_acceptance": {"expected-statuses": ["2xx"]}},
        },
        hooks=module,
    )
    assert result.exit_code == 0, result.stdout
    assert state["issued"] >= 2


def test_grpc_reauth_on_unauthenticated_by_default(ctx):
    server = ctx.grpc.apps.users()
    schema = schemathesis.grpc.from_url(server.target)
    tokens = iter(["old", "new"])

    @schema.auth()
    class TokenAuth:
        def get(self, case, context):
            return next(tokens)

        def set(self, case, data, context):
            case.headers = {**(case.headers or {}), "authorization": f"Bearer {data}"}

    operation = schema["pkg.Users"]["GetUser"]
    case = operation.Case(body={"userId": 401})
    set_on_case(case, AuthContext(operation=operation, app=None), schema.auth)
    case.call_and_validate(checks=[not_a_server_error])
    assert [dict(call.metadata).get("authorization") for call in server.calls] == ["Bearer old", "Bearer new"]


# GraphQL servers report an expired token in `errors` of a 200 response.
def _serve_graphql(ctx, *, accepts):
    app = Flask(__name__)
    sent = []

    @app.post("/graphql")
    def graphql():
        token = request.headers.get("Authorization")
        if token is not None:
            sent.append(token)
        if accepts(token):
            return jsonify({"data": {"value": 1}})
        error = {"message": "Expired", "path": ["value"], "extensions": {"code": "UNAUTHENTICATED"}}
        return jsonify({"data": None, "errors": [error]})

    return ctx.graphql.serve(GraphQLApp(server=app, kind="flask", endpoint="/graphql")), sent


@pytest.mark.parametrize("retry_on", [None, [200]], ids=["default", "http-status"])
def test_graphql_reauth_on_unauthenticated_error(ctx, retry_on):
    api, sent = _serve_graphql(ctx, accepts=lambda token: token == "Bearer new")
    schema = ctx.graphql.load_sdl("type Query { value: Int }")
    tokens = iter(["old", "new"])

    @schema.auth(retry_on=retry_on)
    class TokenAuth:
        def get(self, case, context):
            return next(tokens)

        def set(self, case, data, context):
            case.headers["Authorization"] = f"Bearer {data}"

    operation = schema["Query"]["value"]
    case = operation.Case(body="{ value }")
    set_on_case(case, AuthContext(operation=operation, app=None), schema.auth)

    response = case.call_and_validate(base_url=api.schema_url, checks=[not_a_server_error])

    assert response.json() == {"data": {"value": 1}}
    assert sent == ["Bearer old", "Bearer new"]


def test_graphql_unauthenticated_after_successful_relogin_stops_refreshing(ctx, cli):
    api, sent = _serve_graphql(ctx, accepts=lambda token: False)
    sdl = ctx.graphql.write_sdl("type Query { value(id: Int!): Int }")
    module = ctx.write_pymodule(
        """
import itertools

TOKENS = itertools.count(1)

@schemathesis.auth()
class TokenAuth:
    def get(self, case, context):
        return next(TOKENS)

    def set(self, case, data, context):
        case.headers["Authorization"] = f"Bearer {data}"
"""
    )

    cli.run(str(sdl), f"--url={api.schema_url}", "--phases=fuzzing", "--max-examples=5", hooks=module)

    # The first request, its replay, and later requests that reuse the replay's token.
    assert len(sent) > 2
    assert sent == ["Bearer 1"] + ["Bearer 2"] * (len(sent) - 1)


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=fuzzing", "--workers=2"),
        ("run", "--phases=coverage", "--workers=2"),
        ("run", "--phases=stateful"),
        ("fuzz", "--workers=2"),
    ],
    ids=["fuzzing", "coverage", "stateful", "fuzz"],
)
def test_max_time_cuts_hanging_token_request(ctx, cli, snapshot_cli, command, run_clock):
    paths = linked_users()
    for path_item in paths.values():
        for definition in path_item.values():
            definition["security"] = [{"OAuth2": []}]
    app = ctx.openapi.make_flask_app(paths, components={"securitySchemes": {"OAuth2": OAUTH2_SCHEME}})
    release = threading.Event()
    received = []

    @app.route("/api/auth", methods=["POST"])
    def auth_endpoint():
        received.append(request.path)
        release.wait(timeout=5)
        run_clock.advance_to(2)
        return "", 500

    @app.route("/users", methods=["POST"], defaults={"user_id": 1})
    @app.route("/users/<user_id>")
    def users(user_id):
        received.append(request.path)
        return jsonify({"id": 1})

    subcommand, *args = command
    url = ctx.openapi.serve(app).schema_url
    try:
        result = cli.main(
            subcommand,
            url,
            *args,
            "--max-time=2",
            "--request-timeout=30",
            "--checks=not_a_server_error",
            config={"auth": _dynamic_auth("OAuth2")},
        )
    finally:
        release.set()
    assert received == ["/api/auth"]
    assert result == snapshot_cli
