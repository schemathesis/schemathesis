from __future__ import annotations

import json

import pytest
import requests
from flask import jsonify

import schemathesis
from schemathesis.auths import AuthStorage
from schemathesis.config import SchemathesisConfig
from schemathesis.core.errors import InvalidSchema
from schemathesis.core.result import Ok
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.specs.openapi.stateful import collect_transitions
from test.apps.catalog.openapi import basic


@pytest.mark.parametrize(
    ("path_item", "expected"),
    [
        (
            {
                "servers": [{"url": "https://path.example.com/p"}],
                "get": {
                    "servers": [{"url": "https://op.example.com/o"}],
                    "responses": {"200": {"description": "OK"}},
                },
            },
            "https://op.example.com/o",
        ),
        (
            {
                "servers": [{"url": "https://path.example.com/p"}],
                "get": {"responses": {"200": {"description": "OK"}}},
            },
            "https://path.example.com/p",
        ),
        (
            {
                "servers": [{"url": "https://path.example.com/p"}],
                "get": {"servers": [], "responses": {"200": {"description": "OK"}}},
            },
            "https://path.example.com/p",
        ),
    ],
    ids=["operation-wins", "path-when-no-operation", "empty-operation-falls-through"],
)
def test_precedence(ctx, path_item, expected):
    schema = ctx.openapi.load_schema({"/admin": path_item})
    assert schema["/admin"]["GET"].base_url == expected


def test_empty_path_servers_falls_through_to_global(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/admin": {
                "servers": [],
                "get": {},
            }
        },
        servers=[{"url": "https://global.example.com/g"}],
    )
    assert schema["/admin"]["GET"].base_url == schema.get_base_url()


def test_no_per_scope_servers_uses_global(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/admin": {"get": {}},
            "/public": {"get": {}},
        },
        servers=[{"url": "https://api.example.com/v1"}],
    )
    fallback = schema.get_base_url()
    assert schema["/admin"]["GET"].base_url == fallback
    assert schema["/public"]["GET"].base_url == fallback


def test_variable_substitution_from_defaults(ctx):
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "servers": [
                {
                    "url": "https://{host}.example.com/{version}",
                    "variables": {
                        "host": {"default": "api"},
                        "version": {"default": "v3"},
                    },
                }
            ],
        },
    )
    assert operation.base_url == "https://api.example.com/v3"


@pytest.mark.parametrize(
    ("url", "variables", "expected"),
    [
        ("http://h/{v}/{v.x}", {"v": {"default": "a"}, "v.x": {"default": "b"}}, "/a/b/"),
        ("http://h/{api.version}", {"api.version": {"default": "v2"}}, "/v2/"),
        ("http://h/{v[0]}", {"v[0]": {"default": "first"}}, "/first/"),
    ],
    ids=["dotted-and-plain", "dotted", "brackets"],
)
def test_variable_names_with_format_syntax(ctx, url, variables, expected):
    schema = ctx.openapi.load_schema(
        {"/items": {"get": {}}},
        servers=[{"url": url, "variables": variables}],
    )
    assert schema.base_path == expected


def test_absolute_url_passes_through(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/admin": {
                "servers": [{"url": "https://other.example.com:8443/admin/v1"}],
                "get": {},
            }
        }
    )
    assert schema["/admin"]["GET"].base_url == "https://other.example.com:8443/admin/v1"


def test_relative_url_combines_with_location(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/admin": {
                "servers": [{"url": "/admin/v1"}],
                "get": {},
            }
        }
    )
    schema = ctx.openapi.load_app_schema(app)
    base_url = schema["/admin"]["GET"].base_url
    assert base_url.startswith("http://127.0.0.1:")
    assert base_url.endswith("/admin/v1")


@pytest.mark.parametrize(
    ("operation_definition", "match"),
    [
        (
            {
                "servers": [{"url": "https://{host}.example.com"}],
                "responses": {"200": {"description": "OK"}},
            },
            "references undefined variable",
        ),
        (
            {
                "servers": [{"url": "http://[::1/"}],
                "responses": {"200": {"description": "OK"}},
            },
            r"'operation.servers\[0\].url' is not a valid URL: Invalid IPv6 URL",
        ),
        (
            {
                "servers": [{"not_url": "bogus"}],
                "responses": {"200": {"description": "OK"}},
            },
            "url",
        ),
        (
            {
                "servers": "https://api.example.com",
                "responses": {"200": {"description": "OK"}},
            },
            "servers",
        ),
    ],
    ids=["missing-variable", "invalid-url", "missing-url", "servers-not-list"],
)
def test_invalid_servers_raises(ctx, operation_definition, match):
    schema = ctx.openapi.load_schema({"/items": {"get": operation_definition}})
    with pytest.raises(InvalidSchema, match=match):
        schema["/items"]["GET"]


def test_config_base_url_short_circuits(ctx):
    config = SchemathesisConfig.from_dict({"base-url": "https://override.example.com/api"})
    schema = ctx.openapi.load_schema(
        {
            "/admin": {
                "servers": [{"url": "https://path.example.com/p"}],
                "get": {
                    "servers": [{"url": "https://op.example.com/o"}],
                },
            }
        },
        servers=[{"url": "https://global.example.com/g"}],
        config=config,
    )
    assert schema["/admin"]["GET"].base_url == "https://override.example.com/api"


def _schema_with_operation_server(ctx):
    return ctx.openapi.build_schema(
        {
            "/admin": {
                "get": {
                    "operationId": "adminGet",
                    "servers": [{"url": "https://op.example.com/o"}],
                }
            }
        }
    )


def test_get_all_operations_returns_operation_base_url(ctx):
    schema = ctx.openapi.from_full_schema(_schema_with_operation_server(ctx))
    operations = [result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)]
    assert [operation.base_url for operation in operations] == ["https://op.example.com/o"]


def test_find_operation_by_id_returns_operation_base_url(ctx):
    schema = ctx.openapi.from_full_schema(_schema_with_operation_server(ctx))
    assert schema.find_operation_by_id("adminGet").base_url == "https://op.example.com/o"


def test_find_operation_by_reference_returns_operation_base_url(ctx):
    # No prior iteration, so the lookup tables are still empty.
    schema = ctx.openapi.from_full_schema(_schema_with_operation_server(ctx))
    operation = schema.find_operation_by_reference("#/paths/~1admin/get")
    assert operation.base_url == "https://op.example.com/o"


def test_engine_routes_per_path(ctx, cli, snapshot_cli):
    api = ctx.openapi.serve(basic.per_path_servers())
    assert cli.run(api.schema_url, "--max-examples=2") == snapshot_cli
    assert api.calls_under("/zone-a/api/admin"), "Engine did not route /api/admin to its per-path server"
    assert api.calls_under("/zone-b/api/public"), "Engine did not route /api/public to its per-path server"
    assert not api.calls_to("/api/admin") and not api.calls_to("/api/public"), "Engine misrouted to schema paths"


def _templated_schema(ctx):
    return ctx.openapi.build_schema(
        {
            "/items": {
                "get": {
                    "servers": [
                        {
                            "url": "https://{host}.example.com/{version}",
                            "variables": {
                                "host": {"default": "api"},
                                "version": {"default": "v1"},
                            },
                        }
                    ],
                }
            }
        }
    )


def test_project_scope_variables_override_defaults(ctx):
    config = SchemathesisConfig.from_dict({"servers": {"variables": {"host": "staging", "version": "v2"}}})
    schema = schemathesis.openapi.from_dict(_templated_schema(ctx), config=config)
    assert schema["/items"]["GET"].base_url == "https://staging.example.com/v2"


def test_unknown_variable_name_silently_ignored(ctx):
    config = SchemathesisConfig.from_dict({"servers": {"variables": {"host": "staging", "nonexistent": "whatever"}}})
    schema = schemathesis.openapi.from_dict(_templated_schema(ctx), config=config)
    assert schema["/items"]["GET"].base_url == "https://staging.example.com/v1"


def test_config_variable_fills_missing_default(ctx):
    config = SchemathesisConfig.from_dict({"servers": {"variables": {"host": "provided"}}})
    operation = ctx.openapi.load_operation(
        "GET /items",
        {
            "servers": [
                {
                    "url": "https://{host}.example.com",
                    "variables": {"host": {}},
                }
            ],
        },
        config=config,
    )
    assert operation.base_url == "https://provided.example.com"


def test_base_url_override_ignores_variables(ctx):
    config = SchemathesisConfig.from_dict(
        {
            "base-url": "https://override.example.com",
            "servers": {"variables": {"host": "staging"}},
        }
    )
    schema = schemathesis.openapi.from_dict(_templated_schema(ctx), config=config)
    assert schema["/items"]["GET"].base_url == "https://override.example.com"


def test_project_scope_variables_override_global_server_defaults(ctx, app_runner):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {}}},
        servers=[
            {
                "url": "https://{host}.example.com/{version}",
                "variables": {"host": {"default": "api"}, "version": {"default": "v1"}},
            }
        ],
    )
    schema_url = app_runner.openapi_url(app)
    config = SchemathesisConfig.from_dict({"servers": {"variables": {"host": "staging", "version": "v2"}}})
    schema = schemathesis.openapi.from_url(schema_url, config=config)
    assert schema["/items"]["GET"].base_url == schema_url.removesuffix("/openapi.json") + "/v2"


def _on_localhost(base_url):
    return base_url.replace("127.0.0.1", "localhost")


@pytest.fixture
def serve_two_hosts(ctx):
    def start(get_server_url=_on_localhost, *, own_definition=None, other_definition=None):
        target = ctx.openapi.make_flask_app({"/other": {"get": {}}})
        # A rejected request makes Schemathesis look for credentials that would be accepted.
        target.add_url_rule("/other", "other", lambda: (jsonify({}), 401))
        other = ctx.openapi.serve(target)
        app = ctx.openapi.make_flask_app(
            {
                "/own": {"get": own_definition or {}},
                "/other": {"get": {"servers": [{"url": get_server_url(other.base_url)}], **(other_definition or {})}},
            },
            components={
                "securitySchemes": {
                    "Token": {"type": "apiKey", "in": "header", "name": "X-Token"},
                    "QueryToken": {"type": "apiKey", "in": "query", "name": "token"},
                }
            },
            security=[{"Token": []}],
        )
        app.add_url_rule("/own", "own", lambda: jsonify({}))
        app.add_url_rule("/login", "login", lambda: jsonify({"token": "secret-login"}), methods=["POST"])
        return ctx.openapi.serve(app), other

    return start


def _call_operations(server, config=None):
    schema = schemathesis.openapi.from_url(server.schema_url, config=SchemathesisConfig.from_dict(config or {}))
    for path in ("/own", "/other"):
        for case in generate_many(schema[path]["GET"].as_strategy(), 1):
            case.call()


def _is_sent(server, path, secret):
    calls = server.calls_to(path)
    assert calls, f"No requests to {path}"
    return any(secret in str(call.headers) for call in calls)


@pytest.mark.parametrize(
    ("config", "secret"),
    [
        ({"headers": {"X-Custom": "secret"}}, "secret"),
        ({"operations": [{"include-method": "GET", "headers": {"X-Custom": "secret"}}]}, "secret"),
        ({"auth": {"basic": {"username": "test", "password": "test"}}}, "dGVzdDp0ZXN0"),
        ({"auth": {"openapi": {"Token": {"api_key": "secret"}}}}, "secret"),
        (
            {"auth": {"dynamic": {"openapi": {"Token": {"path": "/login", "extract_selector": "/token"}}}}},
            "secret-login",
        ),
    ],
    ids=["headers", "operation-headers", "basic", "openapi", "dynamic"],
)
def test_configured_credentials_stay_on_the_host_of_the_schema(serve_two_hosts, config, secret):
    own, other = serve_two_hosts()
    _call_operations(own, config)
    assert _is_sent(own, "/own", secret)
    assert not _is_sent(other, "/other", secret)


@pytest.mark.parametrize("security", [[], [{}, {"Token": []}]], ids=["undeclared", "optional"])
def test_credentials_are_not_tried_on_another_host_that_rejects_requests_without_them(cli, serve_two_hosts, security):
    own, other = serve_two_hosts(other_definition={"security": security})
    cli.run(
        own.schema_url,
        "--phases=coverage",
        "--mode=positive",
        config={"auth": {"openapi": {"Token": {"api_key": "secret"}}}},
    )
    assert not _is_sent(other, "/other", "secret")


@pytest.mark.parametrize(
    ("config", "security", "expression", "query"),
    [
        ({"headers": {"X-Custom": "secret"}}, "Token", "$request.header.X-Custom", None),
        (
            {"operations": [{"include-method": "GET", "headers": {"X-Custom": "secret"}}]},
            "Token",
            "$request.header.X-Custom",
            None,
        ),
        ({"auth": {"openapi": {"Token": {"api_key": "secret"}}}}, "Token", "$request.header.X-Token", None),
        ({"auth": {"openapi": {"QueryToken": {"api_key": "secret"}}}}, "QueryToken", "$request.query.token", None),
        (
            {"auth": {"openapi": {"QueryToken": {"api_key": "secret"}}}, "headers": {"X-Custom": "secret"}},
            "QueryToken",
            "$request.header.X-Custom",
            "page=1&token=secret",
        ),
    ],
    ids=["headers", "operation-headers", "auth-header", "auth-query", "query-string"],
)
def test_links_pass_credentials_only_within_the_host_of_the_schema(
    serve_two_hosts, response_factory, config, security, expression, query
):
    value = {"name": "value", "in": "query", "schema": {"type": "string"}}
    custom = {"name": "X-Custom", "in": "header", "schema": {"type": "string"}}
    links = {name: {"operationId": name, "parameters": {"query.value": expression}} for name in ("own", "other")}
    own, _ = serve_two_hosts(
        own_definition={
            "operationId": "own",
            "security": [{security: []}],
            "parameters": [value, custom],
            "responses": {"200": {"description": "OK", "links": links}},
        },
        other_definition={"operationId": "other", "parameters": [value]},
    )
    schema = schemathesis.openapi.from_url(own.schema_url, config=SchemathesisConfig.from_dict(config))
    source, target = schema["/own"]["GET"], schema["/other"]["GET"]
    [case] = generate_many(source.as_strategy(), 1)
    if query is not None:
        case.query = query
    output = StepOutput(response_factory.core(), case)
    passed = {}
    for link in collect_transitions([source, target]).operations[source.label].outgoing:
        transition = link.extract(output)
        assert transition.parent_id == case.id
        passed[link.target.label] = transition.parameters["query"]["value"].value.ok()
    assert passed == {"GET /own": "secret", "GET /other": UNRESOLVABLE}


def test_replay_does_not_send_credentials_to_another_host(cli, serve_two_hosts):
    own, other = serve_two_hosts()
    cli.run(own.schema_url, "--max-examples=1", "--phases=fuzzing", "--no-shrink", "--checks=status_code_conformance")
    other.requests.clear()
    cli.main("replay", "--header=X-Custom: secret", "--auth=test:test")
    assert not _is_sent(other, "/other", "secret")
    assert not _is_sent(other, "/other", "dGVzdDp0ZXN0")


def test_credentials_are_sent_to_another_port_of_the_same_host(serve_two_hosts):
    own, other = serve_two_hosts(lambda base_url: base_url)
    _call_operations(own, {"headers": {"X-Custom": "secret"}})
    assert _is_sent(other, "/other", "secret")


def test_credentials_are_sent_to_servers_of_a_schema_from_a_file(serve_two_hosts, tmp_path):
    own, other = serve_two_hosts()
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(own.spec))
    config = SchemathesisConfig.from_dict({"headers": {"X-Custom": "secret"}})
    [case] = generate_many(schemathesis.openapi.from_path(path, config=config)["/other"]["GET"].as_strategy(), 1)
    case.call()
    assert _is_sent(other, "/other", "secret")


def test_credentials_are_sent_to_the_configured_base_url(serve_two_hosts):
    own, other = serve_two_hosts()
    _call_operations(own, {"base-url": _on_localhost(own.base_url), "headers": {"X-Custom": "secret"}})
    assert _is_sent(own, "/other", "secret")
    assert other.requests == []


# Parsers disagree on which host the second URL names.
@pytest.mark.parametrize(
    "get_server_url",
    [
        lambda base_url: _on_localhost(base_url).replace("://", "://127.0.0.1@"),
        lambda base_url: _on_localhost(base_url) + "\\@127.0.0.1/",
    ],
    ids=["user-info", "backslash"],
)
def test_credentials_are_not_sent_to_a_host_posing_as_the_host_of_the_schema(serve_two_hosts, get_server_url):
    own, other = serve_two_hosts(get_server_url)
    _call_operations(own, {"headers": {"X-Custom": "secret"}})
    assert other.requests != []
    assert "secret" not in str([request.headers for request in other.requests])


def test_reproduction_command_has_no_credentials_when_curl_would_reach_another_host(serve_two_hosts):
    # `requests` connects to 127.0.0.1, `curl` to localhost.
    own, _ = serve_two_hosts(lambda _: "http://127.0.0.1\\@localhost")
    config = SchemathesisConfig.from_dict({"headers": {"X-Custom": "secret"}})
    [case] = generate_many(
        schemathesis.openapi.from_url(own.schema_url, config=config)["/other"]["GET"].as_strategy(), 1
    )
    command = case.as_curl_command()
    assert "@localhost/other" in command
    assert "secret" not in command


def test_malformed_server_url_does_not_prevent_loading_the_operation(serve_two_hosts):
    own, _ = serve_two_hosts(lambda _: "http://localhost:99999999")
    operation = schemathesis.openapi.from_url(own.schema_url)["/other"]["GET"]
    with pytest.raises(requests.exceptions.InvalidURL):
        operation.Case().call()


@pytest.mark.parametrize("scope", ["schema", "strategy"])
def test_auth_provider_credentials_stay_on_the_host_of_the_schema(serve_two_hosts, scope):
    own, other = serve_two_hosts()
    schema = schemathesis.openapi.from_url(own.schema_url)
    storage = schema.auth if scope == "schema" else AuthStorage()

    @storage.auth()
    class Auth:
        def get(self, case, context):
            return "secret"

        def set(self, case, data, context):
            case.headers["X-Custom"] = data

    kwargs = {} if scope == "schema" else {"auth_storage": storage}
    for path in ("/own", "/other"):
        for case in generate_many(schema[path]["GET"].as_strategy(**kwargs), 1):
            case.call()
    assert _is_sent(own, "/own", "secret")
    assert not _is_sent(other, "/other", "secret")


def test_client_certificate_is_not_presented_to_another_host(ctx, app_runner, tmp_path):
    other = ctx.openapi.make_flask_app({"/other": {"get": {}}})
    running = app_runner.run_client_cert_flask_app(other, tmp_path)
    app = ctx.openapi.make_flask_app(
        {"/other": {"get": {"servers": [{"url": f"https://localhost:{running.port}"}]}}},
    )
    config = SchemathesisConfig.from_dict({"request-cert": str(running.cert_path), "tls-verify": False})
    schema = schemathesis.openapi.from_url(app_runner.openapi_url(app), config=config)
    # The other host refuses clients without a certificate.
    with pytest.raises(requests.exceptions.ConnectionError):
        schema["/other"]["GET"].Case().call()
