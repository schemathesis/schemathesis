import json

import pytest
import requests
from flask import jsonify, request

import schemathesis
from schemathesis.config._auth import AuthConfig
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.jsonschema.resolver import make_root_resolver
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import negated_parameters
from schemathesis.specs.openapi.adapter.security import extract_security_definitions_v3
from test.specs.openapi.coverage.helpers import collect_cases
from test.utils import run_given


def test_ref_resolving():
    http_schema = {"basic_auth": {"type": "http", "scheme": "basic"}}
    schema = {
        "openapi": "3.0.0",
        "info": {"title": "Blank API", "version": "1.0"},
        "servers": [{"url": "http://localhost/api"}],
        "paths": {"foo": {"get": {"responses": {"200": {"description": "OK"}}}}},
        "components": {"securitySchemes": {"$ref": "#/components/HTTPSchema"}, "HTTPSchema": http_schema},
    }
    resolver = make_root_resolver(schema)
    assert extract_security_definitions_v3(schema, resolver) == http_schema


def test_ref_resolving_nested():
    http_schema = {"type": "http", "scheme": "basic"}
    schema = {
        "openapi": "3.0.0",
        "info": {"title": "Blank API", "version": "1.0"},
        "servers": [{"url": "http://localhost/api"}],
        "paths": {"foo": {"get": {"responses": {"200": {"description": "OK"}}}}},
        "components": {
            "securitySchemes": {"basic_auth": {"$ref": "#/components/HTTPSchema"}},
            "HTTPSchema": http_schema,
        },
    }
    resolver = make_root_resolver(schema)
    assert extract_security_definitions_v3(schema, resolver) == {"basic_auth": http_schema}


@pytest.mark.parametrize(
    ("components", "files"),
    [
        (
            {
                "x-alias": {"A": {"$ref": "schemes/apikey.json"}},
                "securitySchemes": {"ApiKey": {"$ref": "#/components/x-alias/A"}},
            },
            {},
        ),
        (
            {"securitySchemes": {"$ref": "security.json"}},
            {"security.json": {"ApiKey": {"$ref": "schemes/apikey.json"}}},
        ),
    ],
    ids=["aliased-scheme", "external-map"],
)
def test_security_scheme_ref_chain(ctx, tmp_path, components, files):
    raw_schema = ctx.openapi.build_schema(
        {"/items": {"get": {}}},
        components=components,
        security=[{"ApiKey": []}],
    )
    (tmp_path / "schemes").mkdir()
    (tmp_path / "schemes" / "apikey.json").write_text(json.dumps({"type": "apiKey", "in": "header", "name": "X-Key"}))
    for name, content in files.items():
        (tmp_path / name).write_text(json.dumps(content))
    (tmp_path / "openapi.json").write_text(json.dumps(raw_schema))
    schema = schemathesis.openapi.from_path(str(tmp_path / "openapi.json"))

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=5)
    def test(case):
        assert "X-Key" in case.headers


@pytest.mark.parametrize(
    ("key", "security_schemes", "expected"),
    [
        (
            "#/components/securitySchemes/ApiKey",
            {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-Key"}},
            {"X-Key"},
        ),
        ("scheme.json", {}, {"X-File"}),
        ("scheme.json", {"scheme.json": {"type": "apiKey", "in": "header", "name": "X-Component"}}, {"X-Component"}),
        ("#/components/securitySchemes/Missing", {}, set()),
        ("#/info", {}, set()),
        ("http://[invalid", {}, set()),
    ],
    ids=["same-document", "other-document", "component-name-first", "missing", "not-a-scheme", "invalid-uri"],
)
def test_security_requirement_names_scheme_by_uri(ctx, tmp_path, key, security_schemes, expected):
    raw_schema = ctx.openapi.build_schema(
        {"/items": {"get": {}}},
        version="3.2.0",
        components={"securitySchemes": security_schemes},
        security=[{key: []}],
    )
    (tmp_path / "scheme.json").write_text(json.dumps({"type": "apiKey", "in": "header", "name": "X-File"}))
    (tmp_path / "openapi.json").write_text(json.dumps(raw_schema))
    schema = schemathesis.openapi.from_path(str(tmp_path / "openapi.json"))

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=5)
    def test(case):
        assert set(case.headers) == expected


@pytest.mark.parametrize(
    ("security_schemes", "auth", "preceding", "expected"),
    [
        (
            {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-Key"}},
            {"ApiKey": {"api_key": "secret"}},
            [],
            {"X-Key": "secret"},
        ),
        (
            {"OAuth": {"type": "oauth2", "flows": {}}},
            {"OAuth": {"bearer": "token"}},
            [],
            {"Authorization": "Bearer token"},
        ),
        (
            {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-Key"}},
            {"ApiKey": {"api_key": "secret"}},
            [{"#/components/securitySchemes/Undefined": []}],
            {"X-Key": "secret"},
        ),
    ],
    ids=["api-key", "oauth2", "after-undefined-scheme"],
)
def test_configured_credentials_apply_to_scheme_named_by_uri(ctx, security_schemes, auth, preceding, expected):
    [name] = security_schemes
    schema = ctx.openapi.load_schema(
        {"/items": {"get": {}}},
        version="3.2.0",
        components={"securitySchemes": security_schemes},
        security=[*preceding, {f"#/components/securitySchemes/{name}": []}],
    )
    schema.config.auth = AuthConfig.from_dict({"openapi": auth})

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=5)
    def test(case):
        assert case.headers == expected


PARAMETER_NAME = "TestApiKey"
SCHEMA_WITH_PARAMETER_AND_SECURITY_SCHEME = {
    "openapi": "3.0.2",
    "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
    "paths": {
        "/test": {
            "parameters": [
                {
                    "name": PARAMETER_NAME,
                    "in": "header",
                    "required": True,
                    "schema": {"enum": ["EXPECTED"]},
                }
            ],
            "get": {"responses": {"200": {"description": "OK"}}},
        }
    },
    "components": {
        "securitySchemes": {
            "ApiKeyAuth": {"type": "apiKey", "name": PARAMETER_NAME, "in": "header"},
            "BasicAuth": {"type": "http", "scheme": "basic"},
        }
    },
    "security": [{"ApiKeyAuth": []}, {"BasicAuth": []}],
}


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "EXPECTED"),
        ({"headers": {"TestApiKey": "EXPLICIT"}}, "EXPLICIT"),
    ],
)
def test_name_clash(ctx, kwargs, expected):
    # The operation's parameter beats the security scheme; explicit headers beat both.
    schema = ctx.openapi.load_schema(
        SCHEMA_WITH_PARAMETER_AND_SECURITY_SCHEME["paths"],
        components=SCHEMA_WITH_PARAMETER_AND_SECURITY_SCHEME["components"],
        security=SCHEMA_WITH_PARAMETER_AND_SECURITY_SCHEME["security"],
    )

    @run_given(case=schema["/test"]["GET"].as_strategy(**kwargs), max_examples=100)
    def test(case):
        assert case.headers[PARAMETER_NAME] == expected


@pytest.mark.parametrize("with_security_parameters", [True, False])
def test_without_security_parameters(ctx, with_security_parameters):
    schema = ctx.openapi.load_schema(
        {"/test": {"get": {}}},
        version="3.0.0",
        servers=[{"url": "http://localhost/api"}],
        components={
            "securitySchemes": {"basic_auth": {"type": "http", "scheme": "basic"}},
        },
        security=[{"basic_auth": []}],
    )
    schema.config.generation.update(with_security_parameters=with_security_parameters)

    @run_given(case=schema["/test"]["GET"].as_strategy(), max_examples=20)
    def test(case):
        if with_security_parameters:
            assert "Authorization" in case.headers
        else:
            assert case.headers == {}


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
def test_undefined_security_scheme_is_ignored(ctx, version):
    operation = ctx.openapi.load_operation("GET /users", {"security": [{"undefined_scheme": []}]}, version=version)
    assert not list(operation.security.iter_parameters())


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize("location", ["operation", "top-level"])
@pytest.mark.parametrize("security", [True, None], ids=["boolean", "null"])
def test_non_list_security_requirements(ctx, version, location, security):
    operation = {"responses": {"200": {"description": "OK"}}}
    kwargs = {}
    if location == "operation":
        operation["security"] = security
    else:
        kwargs["security"] = security
    schema = ctx.openapi.load_schema({"/users": {"get": operation}}, version=version, **kwargs)
    with pytest.raises(InvalidSchema, match="Invalid `security` definition"):
        schema["/users"]["GET"]


def test_invalid_security_requirement_types_are_ignored(ctx):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "security": [
                "invalid_string",
                123,
                ["invalid", "list"],
                None,
                {"ApiKeyAuth": []},
            ],
        },
        components={
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
            }
        },
    )

    params = list(operation.security.iter_parameters())
    assert len(params) == 1
    assert params[0].name == "X-API-Key"
    assert params[0].location == "header"


@pytest.mark.parametrize("definition", [None, 1, []], ids=["null", "integer", "list"])
def test_non_object_security_scheme(ctx, definition):
    schema = ctx.openapi.load_schema(
        {"/users": {"get": {"security": [{"ApiKey": []}]}}},
        components={"securitySchemes": {"ApiKey": definition}},
    )
    with pytest.raises(InvalidSchema, match="Invalid Security Scheme Object definition for `ApiKey`"):
        schema["/users"]["GET"]


@pytest.mark.parametrize("definition", [None, 1, []], ids=["null", "integer", "list"])
def test_non_object_security_definition_is_ignored(ctx, definition):
    operation = ctx.openapi.load_operation(
        "GET /users", {"security": [{"ApiKey": []}]}, version="2.0", securityDefinitions={"ApiKey": definition}
    )
    assert list(operation.security.iter_parameters()) == []


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
def test_non_string_api_key_location_is_unknown(ctx, version):
    definitions = {"ApiKey": {"type": "apiKey", "name": "X-Key", "in": []}}
    kwargs = (
        {"securityDefinitions": definitions} if version == "2.0" else {"components": {"securitySchemes": definitions}}
    )
    operation = ctx.openapi.load_operation("GET /users", {"security": [{"ApiKey": []}]}, version=version, **kwargs)
    assert [(parameter.name, parameter.location) for parameter in operation.security.iter_parameters()] == [
        ("X-Key", ParameterLocation.UNKNOWN)
    ]


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize(
    ("name", "written"), [(["X-Key"], '["X-Key"]'), (5, "5"), (None, "null")], ids=["list", "number", "null"]
)
def test_non_string_api_key_name(ctx, version, name, written):
    definitions = {"ApiKey": {"type": "apiKey", "name": name, "in": "header"}}
    kwargs = (
        {"basePath": "/", "securityDefinitions": definitions}
        if version == "2.0"
        else {"components": {"securitySchemes": definitions}}
    )
    operation = ctx.openapi.load_operation("GET /users", {"security": [{"ApiKey": []}]}, version=version, **kwargs)
    operation.schema.config.auth = AuthConfig.from_dict({"openapi": {"ApiKey": {"api_key": "secret"}}})

    @run_given(case=operation.as_strategy(), max_examples=1)
    def test(case):
        assert case.headers == {written: "secret"}
        assert case.as_curl_command() == f"curl -X GET -H '{written}: [Filtered]' http://localhost/users"


@pytest.mark.parametrize("scheme", [1, None], ids=["integer", "null"])
def test_non_string_http_scheme_reads_as_basic(ctx, scheme):
    def load(definition):
        return ctx.openapi.load_operation(
            "GET /users",
            {"security": [{"Http": []}]},
            components={"securitySchemes": {"Http": definition}},
        )

    assert list(load({"type": "http", "scheme": scheme}).security.iter_parameters()) == list(
        load({"type": "http", "scheme": "basic"}).security.iter_parameters()
    )


SECURITY_DEFINITIONS = {
    "2.0": {
        "securityDefinitions": {
            "basicAuth": {"type": "basic"},
            "apiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
        }
    },
    "3.0.2": {
        "components": {
            "securitySchemes": {
                "basicAuth": {"type": "http", "scheme": "basic"},
                "apiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
            }
        }
    },
}


SECURITY_CREDENTIAL_CASES = [
    ([{"basicAuth": []}, {"apiKeyAuth": []}], {"Authorization", "X-API-Key"}),
    ([{"basicAuth": []}, {"apiKeyAuth": []}, {}], set()),
]
CREDENTIAL_HEADERS = {"Authorization", "X-API-Key"}


def _schema_with_security(ctx, version, security):
    return ctx.openapi.load_schema(
        {"/test": {"get": {}}},
        version=version,
        security=security,
        **SECURITY_DEFINITIONS[version],
    )


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize(("security", "expected"), SECURITY_CREDENTIAL_CASES, ids=["required", "optional"])
def test_generated_credentials_in_coverage(ctx, version, security, expected):
    schema = _schema_with_security(ctx, version, security)
    operation = schema["/test"]["GET"]
    cases = schema.iter_coverage_cases(
        operation,
        generation_modes=[GenerationMode.POSITIVE, GenerationMode.NEGATIVE],
        generation_config=schema.config.generation_for(operation=operation),
    )
    assert {name for case in cases for name in case.headers} & CREDENTIAL_HEADERS == expected


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize(("security", "expected"), SECURITY_CREDENTIAL_CASES, ids=["required", "optional"])
def test_generated_credentials_in_fuzzing(ctx, version, security, expected):
    schema = _schema_with_security(ctx, version, security)
    seen = set()

    @run_given(case=schema["/test"]["GET"].as_strategy(), max_examples=10)
    def test(case):
        seen.update(case.headers)

    assert seen == expected


def test_optional_auth_keeps_configured_credentials(ctx):
    schema = _schema_with_security(ctx, "3.0.2", [{"basicAuth": []}, {"apiKeyAuth": []}, {}])
    schema.config.auth = AuthConfig.from_dict({"openapi": {"basicAuth": {"username": "user", "password": "secret"}}})

    @run_given(case=schema["/test"]["GET"].as_strategy(), max_examples=5)
    def test(case):
        assert case.headers == {"Authorization": "Basic dXNlcjpzZWNyZXQ="}


@pytest.mark.parametrize(
    "auth",
    [
        {"openapi": {"basicAuth": {"username": "user", "password": "secret"}}},
        {"basic": {"username": "user", "password": "secret"}},
    ],
    ids=["openapi", "basic"],
)
def test_configured_auth_skipped_when_negated_alongside_body(ctx, auth):
    operation = ctx.openapi.load_operation(
        "POST /test",
        {
            "security": [{"basicAuth": []}],
            "requestBody": ctx.openapi.request_body({"type": "object", "required": ["name"]}),
        },
        components={"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
    )
    operation.schema.config.auth = AuthConfig.from_dict(auth)
    negated_with_body = [
        case
        for case in generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 50)
        if {mutation.parameter for mutation in case.meta.phase.data.mutations} == {"Authorization", None}
    ]
    assert negated_with_body
    assert "Basic dXNlcjpzZWNyZXQ=" not in [case.headers.get("Authorization") for case in negated_with_body]


API_KEY_SCHEME = {"type": "apiKey", "in": "header", "name": "X-API-Key"}
BASIC_SCHEME = {"type": "http", "scheme": "basic"}


@pytest.mark.parametrize(
    ("parameter", "scheme", "auth", "configured"),
    [
        ("x-api-key", API_KEY_SCHEME, {"openapi": {"login": {"api_key": "configured"}}}, "configured"),
        ("5", {**API_KEY_SCHEME, "name": 5}, {"openapi": {"login": {"api_key": "configured"}}}, "configured"),
        (
            "authorization",
            BASIC_SCHEME,
            {"openapi": {"login": {"username": "user", "password": "secret"}}},
            "Basic dXNlcjpzZWNyZXQ=",
        ),
        (
            "authorization",
            BASIC_SCHEME,
            {"basic": {"username": "user", "password": "secret"}},
            "Basic dXNlcjpzZWNyZXQ=",
        ),
    ],
    ids=["api-key", "api-key-with-number-name", "http-basic", "generic-basic"],
)
def test_configured_auth_skipped_when_negated_header_is_declared_in_another_case(
    ctx, parameter, scheme, auth, configured
):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "security": [{"login": []}],
            "parameters": [ctx.openapi.parameter("header", parameter, {"type": "string", "minLength": 5})],
        },
        components={"securitySchemes": {"login": scheme}},
    )
    operation.schema.config.auth = AuthConfig.from_dict(auth)
    fuzzing = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 10)
    coverage = [
        case
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if (parameter, ParameterLocation.HEADER) in negated_parameters(case.meta)
    ]
    assert fuzzing
    assert coverage
    assert configured not in [case.headers.get(parameter) for case in [*fuzzing, *coverage]]


@pytest.mark.parametrize(
    "scheme",
    [
        {"type": "oauth2", "flows": {"clientCredentials": {"tokenUrl": "https://example.com/token", "scopes": {}}}},
        {"type": "openIdConnect", "openIdConnectUrl": "https://example.com/.well-known/openid-configuration"},
    ],
    ids=["oauth2", "openid-connect"],
)
def test_configured_token_skipped_when_declared_authorization_header_is_negated(ctx, scheme):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "security": [{"login": []}],
            "parameters": [ctx.openapi.parameter("header", "Authorization", {"type": "string", "minLength": 5})],
        },
        components={"securitySchemes": {"login": scheme}},
    )
    operation.schema.config.auth = AuthConfig.from_dict({"openapi": {"login": {"bearer": "configured"}}})
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 10)
    assert cases
    assert "Bearer configured" not in [case.headers.get("Authorization") for case in cases]


def test_configured_auth_sent_beside_negated_query_parameter_named_in_another_case(ctx):
    operation = ctx.openapi.load_operation(
        "GET /test",
        {
            "security": [{"login": []}],
            "parameters": [ctx.openapi.parameter("query", "api_key", {"type": "integer"})],
        },
        components={"securitySchemes": {"login": {"type": "apiKey", "in": "query", "name": "API_KEY"}}},
    )
    operation.schema.config.auth = AuthConfig.from_dict({"openapi": {"login": {"api_key": "configured"}}})
    negated = [
        case
        for case in collect_cases(operation, GenerationMode.NEGATIVE)
        if ("api_key", ParameterLocation.QUERY) in negated_parameters(case.meta)
    ]
    assert negated
    assert {case.query["API_KEY"] for case in negated} == {"configured"}


SECURITY_REQUIRED_CASES = [
    ([{"basicAuth": []}], {"Authorization": True}),
    ([{"basicAuth": [], "apiKeyAuth": []}], {"Authorization": True, "X-API-Key": True}),
    ([{"basicAuth": []}, {"apiKeyAuth": []}], {"Authorization": False, "X-API-Key": False}),
    ([{"basicAuth": []}, {"basicAuth": [], "apiKeyAuth": []}], {"Authorization": True, "X-API-Key": False}),
]


@pytest.mark.parametrize("version", ["2.0", "3.0.2"])
@pytest.mark.parametrize(
    ("security", "expected"),
    SECURITY_REQUIRED_CASES,
    ids=["single", "combined", "alternatives", "shared-and-alternative"],
)
def test_only_schemes_in_every_alternative_are_required(ctx, version, security, expected):
    operation = _schema_with_security(ctx, version, security)["/test"]["GET"]
    assert {
        parameter.name: parameter.definition["required"] for parameter in operation.security.iter_parameters()
    } == expected


API_KEY_SCHEMES = {
    "AccessHeader": {"type": "apiKey", "name": "X-Access", "in": "header"},
    "QueryKey": {"type": "apiKey", "name": "k", "in": "query"},
}


@pytest.mark.parametrize(
    ("version", "definitions", "sanitization"),
    [
        ("2.0", {"basePath": "/", "securityDefinitions": API_KEY_SCHEMES}, {}),
        ("3.0.2", {"components": {"securitySchemes": API_KEY_SCHEMES}}, {}),
        (
            "3.0.2",
            {
                "components": {
                    "securitySchemes": {name: {"$ref": f"#/components/x-schemes/{name}"} for name in API_KEY_SCHEMES},
                    "x-schemes": API_KEY_SCHEMES,
                }
            },
            {},
        ),
        ("3.0.2", {"components": {"securitySchemes": API_KEY_SCHEMES}}, {"keys-to-sanitize": ["lang"]}),
    ],
    ids=["swagger-2.0", "openapi-3.0", "referenced-schemes", "custom-keys"],
)
def test_api_key_credentials_are_sanitized(ctx, version, definitions, sanitization):
    operation = ctx.openapi.load_operation(
        "GET /items",
        version=version,
        config=schemathesis.Config.from_dict({"output": {"sanitization": sanitization}}),
        **definitions,
    )
    case = operation.Case(headers={"X-Access": "secret"}, query={"k": "secret"})
    assert case.as_curl_command() == "curl -X GET -H 'X-Access: [Filtered]' 'http://localhost/items?k=%5BFiltered%5D'"


AUTH_CONFIGS = {
    "ApiKeyHeader": {"api_key": "valid-key"},
    "ApiKeyQuery": {"api_key": "valid-key"},
    "ApiKeyCookie": {"api_key": "valid-session"},
    "BasicAuth": {"username": "testuser", "password": "testpass"},
    "BearerAuth": {"bearer": "valid-token"},
}


def create_auth_test_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/api-key-header": {
                "get": {
                    "operationId": "api_key_header",
                    "security": [{"ApiKeyHeader": []}],
                }
            },
            "/api-key-query": {
                "get": {
                    "operationId": "api_key_query",
                    "security": [{"ApiKeyQuery": []}],
                }
            },
            "/api-key-cookie": {
                "get": {
                    "operationId": "api_key_cookie",
                    "security": [{"ApiKeyCookie": []}],
                }
            },
            "/basic-auth": {
                "get": {
                    "operationId": "basic_auth",
                    "security": [{"BasicAuth": []}],
                }
            },
            "/bearer-auth": {
                "get": {
                    "operationId": "bearer_auth",
                    "security": [{"BearerAuth": []}],
                }
            },
            "/multiple-auth-and": {
                "get": {
                    "operationId": "multiple_auth_and",
                    "security": [{"ApiKeyHeader": [], "BearerAuth": []}],
                }
            },
            "/multiple-auth-or": {
                "get": {
                    "operationId": "multiple_auth_or",
                    "security": [{"ApiKeyHeader": []}, {"BearerAuth": []}],
                }
            },
            "/optional-auth": {
                "get": {
                    "operationId": "optional_auth",
                    "security": [{"ApiKeyHeader": []}, {}],
                }
            },
        },
        version="3.0.0",
        components={
            "securitySchemes": {
                "ApiKeyHeader": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
                "ApiKeyQuery": {"type": "apiKey", "name": "api_key", "in": "query"},
                "ApiKeyCookie": {"type": "apiKey", "name": "session", "in": "cookie"},
                "BasicAuth": {"type": "http", "scheme": "basic"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
    )

    @app.route("/api-key-header")
    def api_key_header():
        api_key = request.headers.get("X-API-Key")
        if api_key == "valid-key":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/api-key-query")
    def api_key_query():
        api_key = request.args.get("api_key")
        if api_key == "valid-key":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/api-key-cookie")
    def api_key_cookie():
        session = request.cookies.get("session")
        if session == "valid-session":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/basic-auth")
    def basic_auth():
        auth = request.authorization
        if auth and auth.username == "testuser" and auth.password == "testpass":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/bearer-auth")
    def bearer_auth():
        auth = request.headers.get("Authorization")
        if auth == "Bearer valid-token":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/multiple-auth-and")
    def multiple_auth_and():
        api_key = request.headers.get("X-API-Key")
        bearer = request.headers.get("Authorization")
        if api_key == "valid-key" and bearer == "Bearer valid-token":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/multiple-auth-or")
    def multiple_auth_or():
        api_key = request.headers.get("X-API-Key")
        bearer = request.headers.get("Authorization")
        if api_key == "valid-key" or bearer == "Bearer valid-token":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/optional-auth")
    def optional_auth():
        return jsonify({"status": "ok"})

    return app


@pytest.fixture
def auth_schema_url(ctx, cli, app_runner):
    app = create_auth_test_app(ctx)
    return app_runner.openapi_url(app)


def test_openapi_auth_schemes(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--include-path-regex=^/(api-key-|basic-auth|bearer-auth|multiple-auth-and)",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={"auth": {"openapi": AUTH_CONFIGS}},
        )
        == snapshot_cli
    )


def test_multiple_auth_or_semantics(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--include-path=/multiple-auth-or",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={
                "auth": {
                    "openapi": {
                        "ApiKeyHeader": {"api_key": "valid-key"},
                    }
                }
            },
        )
        == snapshot_cli
    )


def test_optional_auth(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--include-path=/optional-auth",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("deprecated", "expected"),
    [
        ("ApiKey", {(None, "Bearer valid-token")}),
        ("Bearer", {("valid-key", None)}),
    ],
    ids=["deprecated-api-key", "deprecated-bearer"],
)
def test_configured_auth_prefers_non_deprecated_scheme(ctx, cli, deprecated, expected):
    schemes = {
        "ApiKey": {"type": "apiKey", "name": "X-Api-Key", "in": "header"},
        "Bearer": {"type": "http", "scheme": "bearer"},
    }
    schemes[deprecated]["deprecated"] = True
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": [{"ApiKey": []}, {"Bearer": []}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        components={"securitySchemes": schemes},
        version="3.2.0",
    )
    credentials = []

    @app.route("/items")
    def items():
        credentials.append((request.headers.get("X-Api-Key"), request.headers.get("Authorization")))
        return jsonify([])

    cli.run_openapi_app(
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "--max-examples=5",
        "--exclude-checks=ignored_auth",
        config={"auth": {"openapi": {"ApiKey": {"api_key": "valid-key"}, "Bearer": {"bearer": "valid-token"}}}},
    )
    assert set(credentials) == expected


def test_fallback_to_cli_auth(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--auth=testuser:testpass",
            "--include-path=/basic-auth",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("invalid_scheme", ["NonExistentAuth", "ApiKeyHeadr"])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_unused_openapi_auth_warnings(cli, auth_schema_url, snapshot_cli, invalid_scheme):
    assert (
        cli.run(
            auth_schema_url,
            "--include-path=/api-key-header",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={"auth": {"openapi": {invalid_scheme: {"api_key": "test"}}}},
        )
        == snapshot_cli
    )


def test_openapi_v2_swagger(ctx, cli, app_runner, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/api-key": {
                "get": {
                    "operationId": "api_key",
                    "security": [{"ApiKeyAuth": []}],
                }
            },
            "/basic": {
                "get": {
                    "operationId": "basic",
                    "security": [{"BasicAuth": []}],
                }
            },
        },
        version="2.0",
        basePath="/",
        securityDefinitions={
            "ApiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
            "BasicAuth": {"type": "basic"},
        },
    )

    @app.route("/swagger.json")
    def swagger_spec():
        return jsonify(app.config["spec"])

    @app.route("/api-key")
    def api_key():
        api_key = request.headers.get("X-API-Key")
        if api_key == "valid-key":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    @app.route("/basic")
    def basic():
        auth = request.authorization
        if auth and auth.username == "user" and auth.password == "pass":
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    schema_url = app_runner.openapi_url(app, path="/swagger.json")

    assert (
        cli.run(
            schema_url,
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={
                "auth": {
                    "openapi": {
                        "ApiKeyAuth": {"api_key": "valid-key"},
                        "BasicAuth": {"username": "user", "password": "pass"},
                    }
                }
            },
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_cli_auth_precedence_over_openapi(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--auth=wrong:credentials",
            "--include-path=/basic-auth",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={
                "auth": {
                    "openapi": {
                        "BasicAuth": {"username": "testuser", "password": "testpass"},
                    }
                }
            },
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("operation_security", "schemes", "extra", "accepted", "auth"),
    [
        pytest.param(
            [{"OperationAuth": []}],
            {
                "GlobalAuth": {"type": "apiKey", "name": "X-Global", "in": "header"},
                "OperationAuth": {"type": "apiKey", "name": "X-Operation", "in": "header"},
            },
            {"security": [{"GlobalAuth": []}]},
            {"X-Operation": "operation-key"},
            {"GlobalAuth": {"api_key": "global-key"}, "OperationAuth": {"api_key": "operation-key"}},
            id="global-overridden-by-operation",
        ),
        pytest.param(
            [{"FirstAuth": []}, {"SecondAuth": []}, {"ThirdAuth": []}],
            {
                "FirstAuth": {"type": "apiKey", "name": "X-First", "in": "header"},
                "SecondAuth": {"type": "apiKey", "name": "X-Second", "in": "header"},
                "ThirdAuth": {"type": "apiKey", "name": "X-Third", "in": "header"},
            },
            {},
            {"X-First": "first-key", "X-Second": "second-key", "X-Third": "third-key"},
            # Only the second alternative is configured, so it is used although the first one comes first.
            {"SecondAuth": {"api_key": "second-key"}},
            id="multiple-or-requirements",
        ),
        pytest.param(
            [{"ApiKeyAlias": []}],
            {
                "ActualApiKey": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
                "ApiKeyAlias": {"$ref": "#/components/securitySchemes/ActualApiKey"},
            },
            {},
            {"X-API-Key": "valid-key"},
            {"ApiKeyAlias": {"api_key": "valid-key"}},
            id="referenced-scheme",
        ),
    ],
)
def test_operation_security_uses_configured_scheme(
    ctx, cli, snapshot_cli, operation_security, schemes, extra, accepted, auth
):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"security": operation_security}}},
        components={"securitySchemes": schemes},
        **extra,
    )

    @app.route("/items")
    def items():
        if any(request.headers.get(name) == value for name, value in accepted.items()):
            return jsonify({"status": "authenticated"})
        return jsonify({"error": "unauthorized"}), 401

    assert (
        cli.run_openapi_app(app, "--phases=fuzzing", "--mode=positive", "-n 5", config={"auth": {"openapi": auth}})
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_partial_scheme_configuration(cli, auth_schema_url, snapshot_cli):
    assert (
        cli.run(
            auth_schema_url,
            "--include-path=/multiple-auth-and",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={
                "auth": {
                    "openapi": {
                        "ApiKeyHeader": {"api_key": "valid-key"},
                        # Missing BearerAuth
                    }
                }
            },
        )
        == snapshot_cli
    )


def test_no_security_requirements(ctx, cli, snapshot_cli):
    raw_schema = {
        "openapi": "3.0.0",
        "info": {"title": "No Security API", "version": "1.0.0"},
        "servers": [{"url": "/"}],
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "name": "X-API-Key", "in": "header"},
            }
        },
        # No global security
        "paths": {
            "/public": {
                "get": {
                    "operationId": "public_endpoint",
                    # No security requirement
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }

    app = ctx.openapi.make_flask_app_from_schema(raw_schema)

    @app.route("/public")
    def public_endpoint():
        return jsonify({"status": "ok"})

    # Configured auth stays unused without security requirements.
    assert (
        cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
            config={
                "auth": {
                    "openapi": {
                        "ApiKeyAuth": {"api_key": "unused-key"},
                    }
                }
            },
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_auth_with_invalid_scheme_in_schema(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/protected": {
                "get": {
                    "operationId": "protected",
                }
            },
        },
        components={
            "securitySchemes": {
                # Schemathesis does not support OAuth2
                "OAuth2": {
                    "type": "oauth2",
                    "flows": {
                        "authorizationCode": {
                            "authorizationUrl": "https://example.com/oauth/authorize",
                            "tokenUrl": "https://example.com/oauth/token",
                            "scopes": {"read": "Read access"},
                        }
                    },
                },
            }
        },
        security=[{"OAuth2": ["read"]}],
    )

    @app.route("/protected")
    def protected():
        return jsonify({"error": "unauthorized"}), 401

    # Unsupported OAuth2 falls back to CLI auth when provided.
    assert (
        cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--mode=positive",
            "-n 5",
        )
        == snapshot_cli
    )


def test_auth_hook_header_keeps_positive_cases_positive(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("header", "authorization", {"type": "string"}, required=None)],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({"error": "rejected"}), 400

    module = ctx.write_pymodule(
        """
@schemathesis.auth()
class TokenAuth:
    def get(self, case, context):
        return "valid-token"

    def set(self, case, data, context):
        case.headers = case.headers or {}
        case.headers["Authorization"] = f"Bearer {data}"
"""
    )
    assert (
        cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--mode=positive",
            "--max-examples=5",
            "--checks=positive_data_acceptance",
            hooks=module,
        )
        == snapshot_cli
    )


def _api_key_or_bearer_app(ctx, security=({"ApiKey": []}, {"Bearer": []})):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": list(security),
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={
            "securitySchemes": {
                "ApiKey": {"type": "apiKey", "name": "X-Api-Key", "in": "header"},
                "Bearer": {"type": "http", "scheme": "bearer"},
                "MutualTls": {"type": "mutualTLS"},
            }
        },
        version="3.1.0",
    )
    api_keys = []

    @app.route("/items")
    def items():
        api_keys.append(request.headers.get("X-Api-Key"))
        if "X-Api-Key" in request.headers or request.headers.get("Authorization") != "Bearer valid-token":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify([])

    return app, api_keys


def _cookie_or_bearer_app(ctx, security=({"Bearer": []}, {"Session": []})):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "security": list(security),
                    "responses": {"200": {"description": "OK"}, "401": {"description": "Unauthorized"}},
                }
            }
        },
        components={
            "securitySchemes": {
                "Bearer": {"type": "http", "scheme": "bearer"},
                "Session": {"type": "apiKey", "name": "session", "in": "cookie"},
                "CsrfToken": {"type": "apiKey", "name": "X-CSRF-Token", "in": "header"},
            }
        },
    )
    authorization_headers = []

    @app.route("/items")
    def items():
        authorization_headers.append(request.headers.get("Authorization"))
        if "Authorization" in request.headers or request.cookies.get("session") != "valid":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify([])

    return app, authorization_headers


def test_no_alternative_credentials_with_auth_hook(ctx, cli):
    app, api_keys = _api_key_or_bearer_app(ctx)
    module = ctx.write_pymodule(
        """
@schemathesis.auth()
class TokenAuth:
    def get(self, case, context):
        return "valid-token"

    def set(self, case, data, context):
        case.headers = case.headers or {}
        case.headers["Authorization"] = f"Bearer {data}"
"""
    )
    cli.run_openapi_app(
        app,
        "--phases=coverage,fuzzing",
        "--mode=positive",
        "--max-examples=10",
        "--exclude-checks=ignored_auth",
        hooks=module,
    )
    assert api_keys
    assert set(api_keys) == {None}


def test_no_alternative_credentials_with_openapi_auth_config(ctx, cli):
    app, api_keys = _api_key_or_bearer_app(ctx)
    cli.run_openapi_app(
        app,
        "--phases=coverage,fuzzing",
        "--mode=positive",
        "--max-examples=10",
        "--exclude-checks=ignored_auth",
        config={"auth": {"openapi": {"Bearer": {"bearer": "valid-token"}}}},
    )
    assert api_keys
    assert set(api_keys) == {None}


@pytest.mark.parametrize(
    ("make_app", "args", "config"),
    [
        (_api_key_or_bearer_app, ["-H", "Authorization: Bearer valid-token"], None),
        (_api_key_or_bearer_app, [], {"headers": {"Authorization": "Bearer valid-token"}}),
        (_cookie_or_bearer_app, ["-H", "Cookie: session=valid"], None),
        (_cookie_or_bearer_app, [], {"headers": {"Cookie": "session=valid"}}),
    ],
    ids=["cli-header", "config-headers", "cli-cookie-header", "config-cookie-header"],
)
def test_no_alternative_credentials_with_configured_headers(ctx, cli, make_app, args, config):
    app, alternative_credentials = make_app(ctx)
    cli.run_openapi_app(
        app,
        "--phases=coverage,fuzzing",
        "--mode=positive",
        "--max-examples=10",
        "--exclude-checks=ignored_auth",
        *args,
        config=config,
    )
    assert alternative_credentials
    assert set(alternative_credentials) == {None}


@pytest.mark.parametrize("source", ["call", "session", "config"])
def test_no_alternative_credentials_with_call_headers(ctx, source):
    app, api_keys = _api_key_or_bearer_app(ctx)
    schema = ctx.openapi.load_app_schema(app)
    headers = {"Authorization": "Bearer valid-token"}
    session = requests.Session()
    session.headers.update(headers)
    if source == "config":
        schema.config.update(headers=headers)

    @run_given(case=schema["/items"]["GET"].as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=10)
    def test(case):
        if source == "call":
            case.call(headers=headers)
        elif source == "session":
            case.call(session=session)
        else:
            case.call()

    assert api_keys
    assert set(api_keys) == {None}


@pytest.mark.parametrize(
    ("security", "headers", "expected"),
    [
        ([{"ApiKey": []}, {"Bearer": []}], {"X-Request-Id": "1"}, True),
        ([1, {"ApiKey": []}, {"Bearer": []}], {"Authorization": "Bearer valid-token"}, False),
        ([{"MutualTls": []}, {"ApiKey": []}, {"Bearer": []}], {"Authorization": "Bearer valid-token"}, False),
    ],
    ids=["unrelated-header", "malformed-requirement", "mutual-tls-alternative"],
)
def test_alternative_credentials_kept_unless_call_headers_satisfy_a_requirement(ctx, security, headers, expected):
    app, api_keys = _api_key_or_bearer_app(ctx, security)
    schema = ctx.openapi.load_app_schema(app)

    @run_given(
        case=schema["/items"]["GET"].as_strategy(generation_mode=GenerationMode.POSITIVE),
        max_examples=10,
        derandomize=True,
    )
    def test(case):
        case.call(headers=headers)

    assert api_keys
    assert (set(api_keys) != {None}) is expected


def test_no_alternative_credentials_with_call_cookies(ctx):
    app, authorization_headers = _cookie_or_bearer_app(ctx)
    schema = ctx.openapi.load_app_schema(app)

    @run_given(case=schema["/items"]["GET"].as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=10)
    def test(case):
        case.call(cookies={"session": "valid"})

    assert authorization_headers
    assert set(authorization_headers) == {None}


def _logged_in_session(ctx, app):
    session = requests.Session()
    session.cookies.set("session", "valid")
    return ctx.openapi.load_app_schema(app), session


def _logged_in_flask_client(ctx, app):
    client = app.test_client()
    client.set_cookie("session", "valid")
    return schemathesis.openapi.from_wsgi("/openapi.json", app), client


LOGGED_IN_CLIENTS = pytest.mark.parametrize(
    "connect", [_logged_in_session, _logged_in_flask_client], ids=["network-session", "flask-client"]
)


@LOGGED_IN_CLIENTS
def test_no_alternative_credentials_with_login_cookie_in_client(ctx, connect):
    app, authorization_headers = _cookie_or_bearer_app(ctx)
    schema, client = connect(ctx, app)

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=10, derandomize=True)
    def test(case):
        assert case.call_and_validate(session=client).status_code == 200

    # The `ignored_auth` check repeats a request with invalid credentials.
    assert set(authorization_headers) == {None, "Bearer SCHEMATHESIS-INVALID-VALUE"}


def _session_with_auth():
    session = requests.Session()
    session.auth = ("user", "password")
    return session


@pytest.mark.parametrize("transport", ["network", "wsgi"])
@pytest.mark.parametrize(
    "arguments",
    [lambda: {"session": _session_with_auth()}, lambda: {"auth": ("user", "password")}],
    ids=["session", "call-argument"],
)
def test_no_alternative_credentials_with_requests_auth(ctx, transport, arguments):
    app, api_keys = _api_key_or_bearer_app(ctx)
    if transport == "network":
        schema = ctx.openapi.load_app_schema(app)
    else:
        schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=10, derandomize=True)
    def test(case):
        case.call(**arguments())

    assert api_keys
    assert set(api_keys) == {None}


@pytest.mark.parametrize(
    ("headers", "expected"),
    [({}, True), ({"X-CSRF-Token": "valid"}, False)],
    ids=["one-credential", "both-credentials"],
)
def test_alternative_credentials_kept_unless_session_has_whole_requirement(ctx, headers, expected):
    app, authorization_headers = _cookie_or_bearer_app(ctx, security=({"Bearer": []}, {"Session": [], "CsrfToken": []}))
    schema, session = _logged_in_session(ctx, app)
    session.headers.update(headers)

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=10, derandomize=True)
    def test(case):
        case.call(session=session)

    assert authorization_headers
    assert (set(authorization_headers) != {None}) is expected


@LOGGED_IN_CLIENTS
@pytest.mark.parametrize(
    ("generation", "edit", "arguments"),
    [
        ({}, {}, {"headers": {"Authorization": "Bearer chosen"}}),
        ({}, {"Authorization": "Bearer chosen"}, {}),
        ({"headers": {"Authorization": "Bearer chosen"}}, {}, {}),
    ],
    ids=["call-argument", "set-on-case", "strategy-argument"],
)
def test_chosen_credentials_sent_next_to_login_cookie(ctx, connect, generation, edit, arguments):
    app, authorization_headers = _cookie_or_bearer_app(ctx)
    schema, client = connect(ctx, app)

    @run_given(case=schema["/items"]["GET"].as_strategy(**generation), max_examples=3)
    def test(case):
        case.headers.update(edit)
        case.call(session=client, **arguments)

    assert set(authorization_headers) == {"Bearer chosen"}


def _choose_in_strategy(context, strategy):
    return strategy.map(lambda headers: {**headers, "Authorization": "Bearer chosen"})


def _choose_in_headers(context, headers):
    return {**headers, "Authorization": "Bearer chosen"}


def _choose_before_call(context, case, kwargs):
    case.headers["Authorization"] = "Bearer chosen"


@LOGGED_IN_CLIENTS
@pytest.mark.parametrize(
    ("name", "hook"),
    [
        ("before_generate_headers", _choose_in_strategy),
        ("map_headers", _choose_in_headers),
        ("before_call", _choose_before_call),
    ],
    ids=["before-generate-headers", "map-headers", "before-call"],
)
def test_credentials_set_by_hook_sent_next_to_login_cookie(ctx, connect, name, hook):
    app, authorization_headers = _cookie_or_bearer_app(ctx)
    schema, client = connect(ctx, app)
    schemathesis.hook(name)(hook)

    @run_given(case=schema["/items"]["GET"].as_strategy(), max_examples=3)
    def test(case):
        case.call(session=client)

    assert set(authorization_headers) == {"Bearer chosen"}


@LOGGED_IN_CLIENTS
def test_invalid_credentials_sent_next_to_login_cookie(ctx, connect):
    app, authorization_headers = _cookie_or_bearer_app(ctx)
    schema, client = connect(ctx, app)

    @run_given(
        case=schema["/items"]["GET"].as_strategy(generation_mode=GenerationMode.NEGATIVE),
        max_examples=10,
        derandomize=True,
    )
    def test(case):
        if case.meta.is_negative_at(ParameterLocation.HEADER):
            case.call(session=client)

    assert authorization_headers
    assert None not in authorization_headers


def test_alternative_credentials_generated_without_auth(ctx, cli):
    app, api_keys = _api_key_or_bearer_app(ctx)
    cli.run_openapi_app(app, "--phases=coverage,fuzzing", "--mode=positive", "--max-examples=10")
    assert set(api_keys) - {None}
