import json
import platform
import re
import uuid
from xml.etree import ElementTree

import pytest
from _pytest.main import ExitCode
from flask import jsonify, request

from schemathesis.core.jsonschema.types import to_json_type_name
from test.apps.catalog.openapi import users
from test.apps.catalog.openapi.modifiers.stateful import (
    InvalidParameter,
    OmitRequiredField,
    ReturnPlainText,
    Slowdown,
    SlowOperations,
)
from test.utils import load_yaml_or_fail, refusing_url


@pytest.mark.skipif(platform.system() == "Windows", reason="Simpler to setup on Linux")
def test_default(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert (
        cli.run(
            api.schema_url,
            "-c not_a_server_error",
            "--workers=2",
            "--mode=positive",
            "--seed=1",
        )
        == snapshot_cli
    )


def test_sanitization(ctx, cli, tmp_path):
    api = ctx.openapi.apps.users_crud()
    cassette_path = tmp_path / "output.yaml"
    token = "secret"
    result = cli.run_and_assert(
        api.schema_url,
        "--phases=stateful",
        # The bug needs a create, update, read sequence, which takes several scenarios to reach.
        "--max-examples=50",
        # Some random seeds never reach that sequence within the budget.
        "--seed=1",
        "-c not_a_server_error",
        f"--header=Authorization: Bearer {token}",
        f"--report-vcr-path={cassette_path}",
        "--max-failures=1",
        exit_code=ExitCode.TESTS_FAILED,
    )
    assert token not in result.stdout


def test_max_failures(ctx, cli, snapshot_cli):
    api = ctx.openapi.serve(users.crud_with_failure())
    assert (
        cli.run(
            api.schema_url,
            "--no-shrink",
            # The bug needs a specific call sequence, which takes many scenarios to reach.
            "--max-examples=80",
            # Some random seeds never reach that sequence within the budget.
            "--seed=1",
            "--max-failures=2",
            "-c not_a_server_error",
            "--phases=fuzzing,stateful",
            "--mode=positive",
        )
        == snapshot_cli
    )


def test_with_cassette(ctx, tmp_path, cli):
    api = ctx.openapi.apps.users_crud()
    cassette_path = tmp_path / "output.yaml"
    cli.run(
        api.schema_url,
        "--max-examples=5",
        "--max-failures=1",
        "-c not_a_server_error",
        f"--report-vcr-path={cassette_path}",
    )
    assert cassette_path.exists()
    cassette = load_yaml_or_fail(cassette_path)
    assert len(cassette["http_interactions"]) >= 20
    assert cassette["seed"] not in (None, "None")


def test_with_cassette_stateful_only(ctx, tmp_path, cli):
    api = ctx.openapi.apps.users_crud()
    cassette_path = tmp_path / "output.yaml"
    cli.run(
        api.schema_url,
        "--max-examples=5",
        "--max-failures=1",
        "--phases=stateful",
        "-c not_a_server_error",
        f"--report-vcr-path={cassette_path}",
    )
    assert cassette_path.exists()
    cassette = load_yaml_or_fail(cassette_path)
    for interaction in cassette["http_interactions"]:
        assert interaction["phase"]["name"] == "stateful"


def test_junit(ctx, tmp_path, cli):
    api = ctx.openapi.apps.users_crud()
    junit_path = tmp_path / "junit.xml"
    cli.run_and_assert(
        api.schema_url,
        "--phases=stateful",
        "--no-shrink",
        # The bug needs a specific call sequence, which takes many scenarios to reach.
        "--max-examples=80",
        "--max-failures=1",
        "--seed=1",
        "-c not_a_server_error",
        f"--report-junit-path={junit_path}",
        exit_code=ExitCode.TESTS_FAILED,
    )
    assert junit_path.exists()
    xml_content = junit_path.read_text()
    root = ElementTree.fromstring(xml_content)
    structure = (
        root.tag,
        [
            (suite.attrib.get("name"), [(case.attrib.get("name"), [child.tag for child in case]) for case in suite])
            for suite in root
        ],
    )
    expected = ("testsuites", [("schemathesis", [("Stateful tests", ["failure"])])])
    assert structure == expected, xml_content


@pytest.mark.snapshot(replace_phase_statistic=True)
def test_stateful_only_with_error(ctx, cli, app_runner, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert (
        cli.run(
            api.schema_url,
            f"--url=http://127.0.0.1:{app_runner.run_resetting_server()}/api",
            "--phases=stateful",
            # The reported request body must not depend on the random seed.
            "--generation-deterministic",
        )
        == snapshot_cli
    )


def test_filtered_out(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud_with_success()
    assert (
        cli.run(
            api.schema_url,
            "--max-examples=40",
            "--include-path=/api/success",
            "--max-failures=1",
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_phase_statistic=True)
@pytest.mark.skipif(platform.system() == "Windows", reason="Linux specific error")
def test_proxy_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud_with_success()
    # The schema is read from a file, so the proxy fails only on API calls.
    with refusing_url() as proxy:
        assert (
            cli.run(str(ctx.makefile(api.spec)), f"--url={api.base_url}", f"--proxy={proxy}", "--phases=stateful")
            == snapshot_cli
        )


def test_keyboard_interrupt(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud_with_success()
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(context, case, kwargs):
    raise KeyboardInterrupt
"""
    )
    assert cli.run(api.schema_url, "--phases=stateful", hooks=module) == snapshot_cli


# Enough scenarios to demote the slow operation while the other operations stay healthy.
def test_one_slow_operation_does_not_abort_stateful_phase(ctx, cli):
    api = ctx.openapi.apps.stateful_users(
        SlowOperations({("DELETE", "/users/<int:user_id>"): 2.0}),
    )
    result = cli.run(
        api.schema_url,
        "--phases=stateful",
        "--max-examples=20",
        "--request-timeout=0.5",
        "-c",
        "not_a_server_error",
    )
    assert "Unhealthy API" not in result.stdout
    assert "UnhealthyAPIError" not in result.stdout
    # Negative-only assertions would also pass on a skipped phase.
    assert "Stateful" in result.stdout


# Three linked operations hang while creating and listing users keep responding, so the API is alive.
def test_operations_that_keep_hanging_are_dropped_while_others_respond(ctx, cli):
    hanging = ["/users/<int:user_id>", "/users/<user_id>"]
    api = ctx.openapi.apps.stateful_users(
        SlowOperations({(method, rule): 0.3 for method in ("GET", "PATCH", "DELETE") for rule in hanging}),
    )
    result = cli.run(
        api.schema_url,
        "--phases=stateful",
        "--max-examples=20",
        "--request-timeout=0.1",
        "-c",
        "not_a_server_error",
    )
    assert "Unhealthy API" not in result.stdout
    assert "Unresponsive Operation" in result.stdout
    hanging_requests = [request for request in api.requests if request.path.startswith("/users/")]
    assert len(hanging_requests) < 100, len(hanging_requests)


# Nothing responds, so the phase aborts once the API stays silent for a whole window, shrunk to keep the test short.
def test_phase_aborts_when_all_operations_fail_transport(ctx, cli, monkeypatch):
    monkeypatch.setattr("schemathesis.engine.health.PHASE_FATAL_WINDOW_SECONDS", 3.0)
    timeout = 0.5
    api = ctx.openapi.apps.stateful_users(Slowdown(seconds=2.0))
    result = cli.run(
        api.schema_url,
        "--phases=stateful",
        "--max-examples=20",
        f"--request-timeout={timeout}",
        "-c",
        "not_a_server_error",
    )
    assert "/users (" in result.stdout
    assert result.exit_code != 0
    silence = float(re.search(r"API stopped responding: no responses for ([\d.]+)s", result.stdout).group(1))
    # Every request waits out its timeout, so the silence before the abort limits how many were sent; none follow it.
    assert (len(api.requests) - 1) * timeout <= silence + 0.1, (len(api.requests), silence)


def test_stateful_only_without_links(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--phases=stateful") == snapshot_cli


def test_missing_link(ctx, cli, snapshot_cli):
    api = ctx.openapi.serve(users.create_user_only())
    assert cli.run(api.schema_url, "--phases=stateful") == snapshot_cli


@pytest.mark.parametrize(
    "link",
    [
        {"operationId": "nope", "parameters": {"id": "$response.body#/id"}},
        {"operationRef": "#/paths/~1nope/get", "parameters": {"id": "$response.body#/id"}},
        {"operationRef": "other.json#/paths/~1u/get", "parameters": {"id": "$response.body#/id"}},
        {"$ref": "#/components/links/nope"},
        {},
    ],
    ids=["unknown-operation-id", "unknown-operation-ref", "external-operation-ref", "unknown-ref", "no-target"],
)
def test_dangling_link_with_inferred_links(ctx, cli, snapshot_cli, link):
    app = ctx.openapi.make_flask_app(
        {
            "/u": {
                "post": {
                    "operationId": "create",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"n": {"type": "string"}},
                            "required": ["n"],
                        }
                    ),
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {"G": link},
                        }
                    },
                }
            },
            "/u/{id}": {
                "get": {
                    "operationId": "get",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
        }
    )
    assert cli.run_openapi_app(app, "--phases=stateful", "--max-examples=2") == snapshot_cli


CREATED_WITH_ID = {
    "description": "Created",
    "headers": {"Location": {"schema": {"type": "string"}}},
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
        }
    },
}


def _serve_items(ctx, links, *, version="3.0.2", is_shared=False, headers=None):
    created = {**CREATED_WITH_ID, "x-links" if version == "2.0" else "links": links}
    if version == "2.0":
        created = {"description": "Created", "schema": {"type": "object"}, "x-links": links}
    paths = {
        "/ok": {"get": {"responses": {"200": {"description": "OK"}}}},
        "/items": {
            "post": {"responses": {"201": {"$ref": "#/components/responses/Created"} if is_shared else created}}
        },
        "/items/{id}": {
            "get": {
                "operationId": "getItem",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "type": "integer"}
                    if version == "2.0"
                    else ctx.openapi.parameter("path", "id", {"type": "integer"})
                ],
            }
        },
    }
    extra = {}
    if is_shared:
        paths["/copies"] = {"post": {"responses": {"201": {"$ref": "#/components/responses/Created"}}}}
        extra["components"] = {"responses": {"Created": created}}
    app = ctx.openapi.make_flask_app(paths, version=version, **extra)
    app.add_url_rule("/ok", "ok", lambda: jsonify({}))
    app.add_url_rule("/items", "items", lambda: (jsonify({"id": 424242}), 201, headers or {}), methods=["POST"])
    app.add_url_rule("/copies", "copies", lambda: (jsonify({"id": 424242}), 201), methods=["POST"])
    app.add_url_rule("/items/<item_id>", "item", lambda item_id: jsonify({}))
    return ctx.openapi.serve(app)


@pytest.mark.parametrize(
    ("links", "kwargs", "target", "message"),
    [
        ([], {}, "links -> ?", "`links` must be an object, got array"),
        (5, {}, "links -> ?", "`links` must be an object, got integer"),
        ([], {"is_shared": True}, "links -> ?", "`links` must be an object, got array"),
        ([], {"headers": {"Location": "/items/424242"}}, "links -> ?", "`links` must be an object, got array"),
        ([], {"version": "2.0"}, "x-links -> ?", "`x-links` must be an object, got array"),
        ({"L": None}, {}, "L -> ?", "Link definition must be an object, got null"),
        ({"L": {"$ref": [5]}}, {}, "L -> [5]", "Reference '[5]' could not be resolved"),
        ({"L": {"operationId": []}}, {}, "L -> ?", "`operationId` must be a string, got array"),
        ({"L": {"operationId": 5}}, {}, "L -> ?", "`operationId` must be a string, got integer"),
        ({"L": {"operationRef": [5]}}, {}, "L -> ?", "`operationRef` must be a string, got array"),
        (
            {"L": {"operationId": "getItem", "parameters": [5]}},
            {},
            "L -> GET /items/{id}",
            "`parameters` must be an object, got array",
        ),
        (
            {"L": {"operationId": "getItem", "x-schemathesis": [5]}},
            {},
            "L -> GET /items/{id}",
            "`x-schemathesis` must be an object, got array",
        ),
        (
            {"L": {"operationId": "getItem", "x-schemathesis": True}},
            {},
            "L -> GET /items/{id}",
            "`x-schemathesis` must be an object, got boolean",
        ),
    ],
    ids=[
        "links-list",
        "links-number",
        "shared-links-list",
        "links-list-with-location-header",
        "swagger-2-links-list",
        "null-link",
        "reference-list",
        "operation-id-list",
        "operation-id-number",
        "operation-ref-list",
        "parameters-list",
        "extension-list",
        "extension-boolean",
    ],
)
def test_malformed_link_is_reported(ctx, cli, links, kwargs, target, message):
    api = _serve_items(ctx, links, **kwargs)

    result = cli.run(api.schema_url, "--max-examples=1", "-c", "not_a_server_error")

    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout
    assert "Invalid OpenAPI Links Definition" in result.stdout
    assert f"  POST /items -> [201] {target}\n\n     - {message}\n" in result.stdout
    # Swagger 2.0 apps are served under `/api`
    sent = {(request.method, request.path.removeprefix("/api")) for request in api.requests}
    assert {("GET", "/ok"), ("POST", "/items")} <= sent


@pytest.mark.parametrize(
    ("links", "kwargs"),
    [
        (None, {}),
        (None, {"is_shared": True}),
        (None, {"headers": {"Location": "/items/424242"}}),
        ({"L": {"operationId": "getItem", "parameters": None}}, {}),
        ({"L": {"operationId": "getItem", "x-schemathesis": None}}, {}),
    ],
    ids=["links", "shared-links", "links-with-location-header", "parameters", "extension"],
)
def test_null_in_links_keeps_inferred_links(ctx, cli, links, kwargs):
    api = _serve_items(ctx, links, **kwargs)

    result = cli.run(
        api.schema_url, "--phases=fuzzing,stateful", "--mode=positive", "--max-examples=5", "-c", "not_a_server_error"
    )

    assert result.exit_code == ExitCode.OK, result.stdout
    assert ("GET", "/items/424242") in {(request.method, request.path) for request in api.requests}


def test_not_enough_links(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert cli.run(api.schema_url, "--phases=stateful", "--include-method=POST") == snapshot_cli


def test_links_from_operation_with_unusable_body(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Missing"}),
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetUser": {"operationId": "getUser", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    },
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                }
            },
        }
    )
    assert cli.run_openapi_app(app, "--phases=stateful") == snapshot_cli


def test_invalid_parameter_reference(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.stateful_users(InvalidParameter())
    assert cli.run(api.schema_url, "--phases=stateful", "-n 1") == snapshot_cli


def test_lone_surrogates_in_link_parameters(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "Path": {"operationId": "getUser", "parameters": {"id": "\ud800x"}},
                                "Embedded": {
                                    "operationId": "getUser",
                                    "parameters": {"id": "\ud800{$response.body#/id}"},
                                },
                                "Rest": {
                                    "operationId": "getUser",
                                    "parameters": {
                                        "path.id": "$response.body#/id",
                                        "query.tags": ["ok", "\ud800"],
                                        "header.X-Tag": "\ud800",
                                        "cookie.tag": "\ud800",
                                    },
                                },
                                "Valid": {
                                    "operationId": "getUser",
                                    "parameters": {"id": "\u00e9\U0001f600{$response.body#/\ud800}"},
                                },
                            },
                        }
                    }
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "string"}),
                        ctx.openapi.parameter("query", "tags", {"type": "array", "items": {"type": "string"}}),
                        ctx.openapi.parameter("header", "X-Tag", {"type": "string"}),
                        ctx.openapi.parameter("cookie", "tag", {"type": "string"}),
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    assert cli.run_openapi_app(app, "--phases=stateful", "--max-examples=2") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_missing_body_parameter(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.stateful_users(OmitRequiredField())
    assert (
        cli.run(
            api.schema_url,
            "--phases=stateful",
            "-n 30",
            "-c not_a_server_error",
            "--mode=positive",
            config={"phases": {"stateful": {"inference": {"algorithms": []}}}},
        )
        == snapshot_cli
    )


EXTRACTION_FAILURE_LINKS = ["Link5", "Link2", "Link6", "Link1", "Link4", "Link3"]


def test_extraction_failures_order_is_stable(ctx, cli):
    links = {
        name: {"operationId": "getUser", "parameters": {"userId": "$response.body#/id"}}
        for name in EXTRACTION_FAILURE_LINKS
    }
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {"201": {"description": "Created", "links": links}},
                }
            },
            "/users/{userId}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "userId", {"type": "integer"})],
                    "responses": {"404": {"description": "Not found"}},
                }
            },
        }
    )

    @app.route("/users", methods=["POST"])
    def create_user():
        return jsonify({"name": "x"}), 201

    @app.route("/users/<int:user_id>", methods=["GET"])
    def get_user(user_id):
        return jsonify({}), 404

    result = cli.run_openapi_app(app, "--phases=stateful", "-n 50", "--workers=1", "--seed=42", "-c not_a_server_error")
    reported = [
        line.strip()
        for line in result.stdout.split("Failed to extract data from response:")[1].splitlines()
        if line.strip().startswith("POST /users -> ")
    ]
    assert reported == [
        f"POST /users -> [201] {name} -> GET /users/{{userId}}" for name in sorted(EXTRACTION_FAILURE_LINKS)
    ]


def test_link_with_multiple_failing_parameters(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                            "links": {
                                "GetItem": {
                                    "operationId": "getItem",
                                    "parameters": {"id": "$response.body#/id", "owner": "$response.body#/owner"},
                                }
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        ctx.openapi.parameter("path", "id", {"type": "integer"}),
                        ctx.openapi.parameter("query", "owner", {"type": "string"}),
                    ],
                }
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"name": "x"}), 201

    @app.route("/items/<int:item_id>", methods=["GET"])
    def get_item(item_id):
        return jsonify({})

    assert (
        cli.run_openapi_app(
            app,
            "--phases=stateful",
            "--max-examples=5",
            "-c not_a_server_error",
            config={"phases": {"stateful": {"inference": {"algorithms": []}}}},
        )
        == snapshot_cli
    )


def test_link_requestbody_extraction_fails_when_producer_missing_id(ctx, cli, snapshot_cli):
    openapi = {
        "openapi": "3.0.0",
        "info": {"title": "Minimal API", "version": "1.0.0"},
        "paths": {
            "/products": {
                "post": {
                    "operationId": "createProduct",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "enum": ["Product"]},
                                "price": {"type": "number", "enum": [9.99]},
                            },
                            "required": ["name", "price"],
                        },
                        required=None,
                    ),
                    "responses": {
                        "201": {
                            "description": "Created product",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "name": {"type": "string"},
                                            "price": {"type": "number"},
                                        },
                                        "required": ["id", "name", "price"],
                                    }
                                }
                            },
                            "links": {
                                "CreateOrder": {
                                    "operationId": "createOrder",
                                    # The producer omits `id`, so this runtime expression fails.
                                    "requestBody": {"product_id": "$response.body#/id", "quantity": 1},
                                }
                            },
                        }
                    },
                }
            },
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "product_id": {"type": "string"},
                                "quantity": {"type": "integer"},
                            },
                            "required": ["product_id", "quantity"],
                        },
                        required=None,
                    ),
                    "responses": {
                        "201": ctx.openapi.response(
                            {
                                "type": "object",
                                "properties": {"id": {"type": "string"}},
                                "required": ["id"],
                            },
                            description="Order created",
                        )
                    },
                }
            },
        },
    }

    app = ctx.openapi.make_flask_app_from_schema(openapi)
    products = {}
    next_id = 1
    next_order_id = 1

    @app.route("/products", methods=["POST"])
    def create_product():
        nonlocal next_id
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400

        name = data.get("name")
        price = data.get("price")
        # Rejecting negative bodies keeps the reported producer response identical across runs.
        if name != "Product" or price != 9.99:
            return {"error": "Invalid product"}, 400

        product_id = str(next_id)
        next_id += 1

        products[product_id] = {
            "id": product_id,
            "name": name,
            "price": float(price),
        }

        return jsonify({"name": products[product_id]["name"], "price": products[product_id]["price"]}), 201

    @app.route("/orders", methods=["POST"])
    def create_order():
        nonlocal next_order_id
        data = request.get_json() or {}
        if not isinstance(data, dict):
            return {"error": "Invalid input"}, 400

        product_id = data.get("product_id")
        if not isinstance(product_id, str):
            return {"error": "Invalid product_id"}, 400

        if product_id not in products:
            return jsonify({"detail": "product not found"}), 404
        order_id = str(next_order_id)
        next_order_id += 1
        return jsonify({"id": order_id}), 201

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=5",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("content", ["", "User data as plain text"])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_non_json_response(ctx, cli, snapshot_cli, content):
    api = ctx.openapi.apps.stateful_users(ReturnPlainText(body=content))
    assert (
        cli.run(
            api.schema_url,
            "--phases=stateful",
            "-n 10",
            "-c not_a_server_error",
            "--mode=positive",
            config={"phases": {"stateful": {"inference": {"algorithms": []}}}},
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_unique_inputs(ctx, cli, snapshot_cli):
    # See GH-2977
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/items": {
                "post": {
                    "responses": {
                        "200": {
                            "links": {"getItem": {"operationId": "GetById"}},
                        }
                    }
                }
            },
            "/item/{id}": {
                "get": {
                    "operationId": "GetById",
                    "responses": {"200": {"descrionn": "Ok"}},
                },
            },
        }
    )
    assert (
        cli.run(
            str(schema_path),
            f"--url={api.base_url}/api",
            "--phases=stateful",
            "--generation-unique-inputs",
            "--max-examples=10",
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_stateful_statistic=False)
def test_stateful_link_coverage_with_no_parameters_or_body(cli, snapshot_cli, ctx):
    session_schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    }

    sessions_list_schema = {
        "type": "object",
        "properties": {
            "sessions": {
                "type": "array",
                "items": session_schema,
            }
        },
        "required": ["sessions"],
    }

    app = ctx.openapi.make_flask_app(
        {
            "/sessions": {
                "post": {
                    "operationId": "createSession",
                    "responses": {
                        "200": {
                            "description": "Session created",
                            "content": {"application/json": {"schema": session_schema}},
                            "links": {
                                "GetSessions": {
                                    "operationId": "getSessions",
                                }
                            },
                        }
                    },
                },
                "get": {
                    "operationId": "getSessions",
                    "responses": {"200": ctx.openapi.response(sessions_list_schema, description="List of sessions")},
                },
            },
        }
    )

    sessions = {}
    next_id = 1

    @app.route("/sessions", methods=["POST"])
    def create_session():
        nonlocal next_id
        session_id = str(next_id)
        next_id += 1
        sessions[session_id] = {"id": session_id}
        return jsonify({"id": session_id}), 200

    @app.route("/sessions", methods=["GET"])
    def get_sessions():
        return jsonify({"sessions": list(sessions.values())}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "-c not_a_server_error",
            "--phases=stateful",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    "operation_ref",
    ["#/paths/~1items~1%7Bitem_id%7D/get", "#/paths/~1items~1{item_id}/get"],
    ids=["percent-encoded", "unencoded"],
)
def test_link_operation_ref_with_path_template(ctx, cli, operation_ref):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "string"}}}
                                }
                            },
                            "links": {
                                "GetItem": {
                                    "operationRef": operation_ref,
                                    "parameters": {"item_id": "$response.body#/id"},
                                }
                            },
                        }
                    },
                }
            },
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        },
        version="3.1.0",
    )
    created = []
    fetched = []

    @app.route("/items", methods=["POST"])
    def create_item():
        created.append(f"item-{len(created)}")
        return jsonify({"id": created[-1]}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        fetched.append(item_id)
        return jsonify({}), 200 if item_id in created else 404

    result = cli.run_openapi_app(
        app,
        "--phases=stateful",
        "--mode=positive",
        "-c not_a_server_error",
        "--max-examples=10",
        "--seed=1",
        config={"phases": {"stateful": {"inference": {"algorithms": []}}}},
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert set(fetched) & set(created)


def test_nested_link_refs(cli, snapshot_cli, ctx):
    # GH-3394: Links with nested $refs should be fully resolved
    app = ctx.openapi.make_flask_app(
        {
            "/foo": {
                "get": {
                    "operationId": "getFoo",
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                    }
                                }
                            },
                            "links": {
                                "Top": {"$ref": "#/components/links/Middle"},
                            },
                        }
                    },
                }
            },
            "/foo/{id}": {
                "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                "get": {
                    "operationId": "get-by-id",
                },
            },
        },
        version="3.1.0",
        components={
            "links": {
                "Bottom": {
                    "operationId": "get-by-id",
                    "parameters": {"id": "$response.body#/id"},
                },
                "Middle": {"$ref": "#/components/links/Bottom"},
            }
        },
    )

    next_id = 1

    @app.route("/foo", methods=["GET"])
    def get_foo():
        nonlocal next_id
        result = {"id": next_id}
        next_id += 1
        return jsonify(result), 200

    @app.route("/foo/<int:id>", methods=["GET"])
    def get_foo_by_id(id):
        return jsonify({"id": id}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--phases=stateful",
            "--max-examples=5",
            "-c not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("phase", ["stateful", "fuzzing"])
def test_nested_path_shared_parameter_propagation(cli, ctx, snapshot_cli, phase):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["name"],
                            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 20}},
                            "additionalProperties": False,
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response({"$ref": "#/components/schemas/User"}, description="User created"),
                    },
                },
            },
            "/users/{userId}/posts": {
                "parameters": [ctx.openapi.parameter("path", "userId", {"type": "string", "format": "uuid"})],
                "post": {
                    "operationId": "createPost",
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["content"],
                            "properties": {"content": {"type": "string", "minLength": 11, "maxLength": 100}},
                            "additionalProperties": False,
                        }
                    ),
                    "responses": {
                        "201": ctx.openapi.response({"$ref": "#/components/schemas/Post"}, description="Post created"),
                        "404": {"description": "User not found"},
                    },
                },
            },
            "/users/{userId}/posts/{postId}": {
                "parameters": [
                    ctx.openapi.parameter("path", "userId", {"type": "string", "format": "uuid"}),
                    ctx.openapi.parameter("path", "postId", {"type": "string", "format": "uuid"}),
                ],
                "get": {
                    "operationId": "getPost",
                    "responses": {
                        "200": ctx.openapi.response({"$ref": "#/components/schemas/Post"}, description="Post found"),
                        "404": {"description": "Post not found"},
                        "500": {"description": "Server error"},
                    },
                },
            },
        },
        components={
            "schemas": {
                "User": {
                    "type": "object",
                    "properties": {"id": {"type": "string", "format": "uuid"}, "name": {"type": "string"}},
                    "required": ["id", "name"],
                },
                "Post": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "format": "uuid"},
                        "userId": {"type": "string", "format": "uuid"},
                        "content": {"type": "string"},
                    },
                    "required": ["id", "userId", "content"],
                },
            }
        },
    )

    users = {}
    posts = {}

    @app.route("/users", methods=["POST"])
    def create_user():
        data = request.get_json(force=True, silent=True) or {}
        if not isinstance(data.get("name"), str) or not data["name"]:
            return jsonify({"error": "Invalid name"}), 400
        user_id = str(uuid.uuid4())
        users[user_id] = {"id": user_id, "name": data["name"]}
        return jsonify(users[user_id]), 201

    @app.route("/users/<user_id>/posts", methods=["POST"])
    def create_post(user_id):
        if user_id not in users:
            return jsonify({"error": "User not found"}), 404
        data = request.get_json(force=True, silent=True) or {}
        content = data.get("content", "")
        if not isinstance(content, str) or not content:
            return jsonify({"error": "Invalid content"}), 400
        post_id = str(uuid.uuid4())
        posts[post_id] = {"id": post_id, "userId": user_id, "content": content}
        return jsonify(posts[post_id]), 201

    @app.route("/users/<user_id>/posts/<post_id>", methods=["GET"])
    def get_post(user_id, post_id):
        post = posts.get(post_id)
        if post is None or post["userId"] != user_id:
            return jsonify({"error": "Post not found"}), 404
        # Bug only discoverable when both IDs are correct
        if len(post["content"]) > 10:
            return jsonify({"error": "Internal server error"}), 500
        return jsonify(post), 200

    assert (
        cli.run_openapi_app(
            app,
            f"--phases={phase}",
            "--max-examples=50",
            "--seed=1",
            "-c not_a_server_error",
            "--mode=positive",
        )
        == snapshot_cli
    )


def test_without_error_feedback_and_link_calibration(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert (
        cli.run(
            api.schema_url,
            "--phases=stateful",
            "-c not_a_server_error",
            "--mode=positive",
            "--max-examples=5",
            "--seed=1",
            config={
                "phases": {
                    "fuzzing": {"error-feedback": {"enabled": False}},
                    "stateful": {"link-calibration": False},
                }
            },
        )
        == snapshot_cli
    )


def test_links_between_error_responses_only(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/first": {
                "post": {
                    "responses": {
                        "409": {
                            "description": "Conflict",
                            "links": {"Next": {"operationId": "second", "parameters": {"q": "$response.body#/x"}}},
                        }
                    }
                }
            },
            "/second": {
                "get": {
                    "operationId": "second",
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"}, required=None)],
                    "responses": {"409": {"description": "Conflict"}},
                }
            },
        }
    )

    @app.route("/first", methods=["POST"])
    def first():
        return jsonify({"x": "value"}), 409

    @app.route("/second", methods=["GET"])
    def second():
        return jsonify({}), 409

    assert cli.run_openapi_app(app, "--phases=stateful", "--max-examples=5", "--seed=1") == snapshot_cli


def test_links_from_operations_that_produce_no_resources(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/first": {
                "post": {
                    "responses": {
                        "409": {
                            "description": "Conflict",
                            "links": {"Next": {"operationId": "second", "parameters": {"q": "$response.body#/x"}}},
                        }
                    }
                }
            },
            "/second": {
                "get": {
                    "operationId": "second",
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"}, required=None)],
                    "responses": {"409": {"description": "Conflict"}},
                }
            },
            "/users": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "integer"}}}, description="Created"
                        )
                    }
                }
            },
        }
    )

    @app.route("/first", methods=["POST"])
    def first():
        return jsonify({"x": "value"}), 409

    @app.route("/second", methods=["GET"])
    def second():
        return jsonify({}), 409

    @app.route("/users", methods=["POST"])
    def users():
        return jsonify({"id": 1}), 201

    assert cli.run_openapi_app(app, "--phases=stateful", "--max-examples=5", "--seed=1") == snapshot_cli


def test_known_stateful_failure_does_not_fail_the_run(ctx, cli, snapshot_cli, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "integer"}}}
                                }
                            },
                            "links": {
                                "GetUser": {"operationId": "getUser", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                }
            },
        }
    )

    @app.route("/users", methods=["POST"])
    def create_user():
        return jsonify({"id": 1}), 201

    @app.route("/users/<int:user_id>", methods=["GET"])
    def get_user(user_id):
        return jsonify({}), 500

    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "format_version": 1,
                "entries": [
                    {
                        "operation": "GET /users/{id}",
                        "check": "not_a_server_error",
                        "failure": "ServerError",
                        "signature": "500",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.run_openapi_app(
            app,
            "--phases=stateful",
            "--checks=not_a_server_error",
            "--max-examples=5",
            config={"baseline": str(baseline)},
        )
        == snapshot_cli
    )


def test_before_call_body_mutation_does_not_leak_into_later_links(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/catalogs": {
                "post": {
                    "operationId": "createCatalog",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "meta": {"type": "object", "properties": {"name": {"type": "string"}}}
                                        },
                                    }
                                }
                            },
                            "links": {
                                "ReplaceItem": {
                                    "operationId": "replaceItem",
                                    "parameters": {"name": "$response.body#/meta/name"},
                                    "requestBody": {"meta": "$response.body#/meta"},
                                },
                                "GetStatus": {
                                    "operationId": "getStatus",
                                    "parameters": {"name": "$response.body#/meta/name"},
                                },
                            },
                        }
                    },
                }
            },
            "/items/{name}": {
                "put": {
                    "operationId": "replaceItem",
                    "parameters": [ctx.openapi.parameter("path", "name", {"type": "string"})],
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                }
            },
            "/catalogs/{name}/status": {
                "get": {
                    "operationId": "getStatus",
                    "parameters": [ctx.openapi.parameter("path", "name", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    created = []
    status_names = []

    @app.route("/catalogs", methods=["POST"])
    def create_catalog():
        created.append(f"catalog-{len(created)}")
        return jsonify({"meta": {"name": created[-1]}}), 201

    @app.route("/items/<name>", methods=["PUT"])
    def replace_item(name):
        return jsonify({}), 200

    @app.route("/catalogs/<name>/status", methods=["GET"])
    def get_status(name):
        status_names.append(name)
        return jsonify({}), 200 if name in created else 404

    module = ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(context, case, kwargs):
    if case.operation.path == "/items/{name}" and isinstance(case.body, dict) and isinstance(case.body.get("meta"), dict):
        case.body["meta"]["name"] = "renamed-by-hook"
"""
    )
    cli.run_openapi_app(
        app,
        "--phases=stateful",
        "--mode=positive",
        "-c not_a_server_error",
        "--max-examples=10",
        "--seed=1",
        hooks=module,
    )
    assert "renamed-by-hook" not in status_names
    assert set(status_names) & set(created)


def test_inferred_link_to_templated_path_is_not_reported_as_schema_error(cli, ctx):
    # A time budget infers links before fuzzing, so a failing operation is explained against the schema with them.
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {"item_id": {"type": "string"}},
                                    "required": ["item_id"],
                                },
                            }
                        )
                    }
                }
            },
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                }
            },
            "/upload": {
                "post": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                }
            },
        },
        version="3.1.0",
    )

    @app.route("/items")
    def list_items():
        return jsonify([{"item_id": "a"}])

    @app.route("/items/<item_id>")
    def get_item(item_id):
        return jsonify({})

    @app.route("/upload", methods=["POST"])
    def upload():
        return jsonify({})

    module = ctx.write_pymodule(
        """
@schemathesis.hook.apply_to(path="/upload")
def map_query(context, query):
    raise AssertionError("Rejected by hook")
"""
    )
    # Timing-dependent output rules out a snapshot.
    result = cli.run_openapi_app(
        app, "--max-examples=1", "--max-time=60", "--max-failures=1", "-c", "not_a_server_error", hooks=module
    )
    assert "Unexpected error during testing of this API operation: Rejected by hook" in result.stdout
    assert "Invalid `operationRef` definition" not in result.stdout


def _linked_items_app(ctx):
    return ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"itemId": "$response.body#/id"}}
                            },
                        }
                    },
                }
            },
            "/items/{itemId}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "itemId", {"type": "integer"})],
                }
            },
        }
    )


# An exception leaking out of the stateful thread is printed as a traceback.
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_negative_only_steps_without_negatable_parameters_still_run(ctx, cli):
    app = _linked_items_app(ctx)
    fetched = []

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": 42}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        fetched.append(item_id)
        return jsonify({}), 200

    cli.run_openapi_app(
        app,
        "--phases=stateful",
        "--mode=negative",
        "-c negative_data_rejection",
        "--max-examples=10",
        "--seed=1",
    )
    assert "42" in fetched


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_skip_raised_during_stateful_skips_the_suite(ctx, cli):
    app = _linked_items_app(ctx)

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": 42}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        return jsonify({}), 200

    module = ctx.write_pymodule(
        """
from schemathesis.core.control import SkipTest

@schemathesis.hook
def before_call(context, case, **kwargs):
    raise SkipTest("Skipped by hook")
"""
    )
    result = cli.run_openapi_app(app, "--phases=stateful", "--max-examples=10", "--seed=1", hooks=module)
    assert "⏭  Stateful" in result.stdout


def _deletable_items_app(ctx):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                        "required": ["id"],
                                    }
                                }
                            },
                            "links": {
                                "DeleteItem": {"operationId": "deleteItem", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/items/{id}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {
                        "204": {"description": "Deleted"},
                        "403": {"description": "Forbidden"},
                        "500": {"description": "Error"},
                    },
                }
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": 1}), 201

    return app


@pytest.mark.parametrize(
    ("status_code", "exit_code"), [(403, ExitCode.OK), (500, ExitCode.TESTS_FAILED)], ids=["refused", "server-error"]
)
def test_request_the_api_keeps_refusing_is_not_repeated(ctx, cli, status_code, exit_code):
    app = _deletable_items_app(ctx)

    @app.route("/items/<int:item_id>", methods=["DELETE"])
    def delete_item(item_id):
        return jsonify({"error": "Refused"}), status_code

    api = ctx.openapi.serve(app)

    result = cli.run(api.schema_url, "--phases=stateful", "--max-examples=30", "-c", "not_a_server_error")

    assert result.exit_code == exit_code, result.stdout
    assert "Flaky" not in result.stdout
    refused = [request for request in api.requests if request.method == "DELETE" and request.path == "/items/1"]
    assert len(refused) == 5, len(refused)


@pytest.mark.parametrize("status_code", [429, 503], ids=["rate-limited", "unavailable"])
def test_request_refused_by_a_temporary_condition_is_sent_again(ctx, cli, status_code):
    app = _deletable_items_app(ctx)
    refusals = 6

    @app.route("/items/<int:item_id>", methods=["DELETE"])
    def delete_item(item_id):
        if len(deletions) < refusals:
            deletions.append(status_code)
            return jsonify({"error": "Try later"}), status_code
        deletions.append(204)
        return "", 204

    deletions = []
    api = ctx.openapi.serve(app)

    cli.run(api.schema_url, "--phases=stateful", "--max-examples=30", "-c", "not_a_server_error")

    assert deletions[refusals:] != [], deletions


@pytest.mark.parametrize(
    "command",
    [("run", "--phases=stateful", "--max-examples=10"), ("fuzz", "--max-time=10")],
    ids=["run", "fuzz"],
)
@pytest.mark.parametrize("location", ["path", "query"])
@pytest.mark.parametrize("target", ["parameter", "body-field-parameter", "body-field", "whole-body"])
def test_link_reuses_array_parameter(ctx, cli, target, location, command):
    def ids(items):
        parameter = ctx.openapi.parameter(location, "ids", {"type": "array", "minItems": 2, "items": items})
        return {**parameter, "explode": False}

    source = f"$request.{location}.ids"
    link = {
        "parameter": {"parameters": {"ids": source}},
        "body-field": {"requestBody": {"ids": source}},
        "body-field-parameter": {"parameters": {"body.ids": source}},
        "whole-body": {"requestBody": source, "x-schemathesis": {"merge_body": False}},
    }[target]
    suffix = "/{ids}" if location == "path" else ""
    app = ctx.openapi.make_flask_app(
        {
            f"/users{suffix}": {
                "get": {
                    "parameters": [ids({"enum": ["linked-1", "linked-2"]})],
                    "responses": {
                        "200": {"description": "OK", "links": {"Order": {"operationId": "createOrder", **link}}}
                    },
                }
            },
            f"/orders{suffix}": {
                "post": {
                    "operationId": "createOrder",
                    "parameters": [ids({"type": "string"})],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": ["object", "array"],
                            "properties": {"ids": {"type": "array", "maxItems": 2, "items": {"type": "string"}}},
                        }
                    ),
                }
            },
        }
    )

    def users(ids=None):
        return jsonify({})

    def orders(ids=None):
        body = request.get_json(silent=True)
        if target == "parameter":
            sent = (ids or request.args["ids"]).split(",")
        elif target == "whole-body":
            sent = body
        else:
            sent = body.get("ids") if isinstance(body, dict) else None
        is_linked = isinstance(sent, list) and bool(sent) and {"linked-1", "linked-2"}.issuperset(map(str, sent))
        return jsonify({}), 500 if is_linked else 200

    route = "/<ids>" if location == "path" else ""
    app.add_url_rule(f"/users{route}", view_func=users)
    app.add_url_rule(f"/orders{route}", view_func=orders, methods=["POST"])

    result = cli.main(
        command[0],
        ctx.openapi.serve(app).schema_url,
        *command[1:],
        "--mode=positive",
        "--seed=1",
        "-c",
        "not_a_server_error",
    )

    assert re.findall(r"Server error|Runtime Error", result.output.split("SUMMARY")[1]) == ["Server error"], (
        result.output
    )


@pytest.mark.parametrize(
    "command",
    [("run", "--phases=stateful", "--max-examples=10"), ("fuzz", "--max-time=60")],
    ids=["run", "fuzz"],
)
@pytest.mark.parametrize(
    "name",
    ["\u65e5\u672c", "a\nb", ["a", "\u65e5\u672c"], {"a": "\u65e5\u672c"}],
    ids=["non-latin-1", "line-break", "array", "object"],
)
def test_link_values_that_headers_cannot_hold_are_generated(ctx, cli, name, command):
    name_schema = {"type": to_json_type_name(name), "items": {"type": "string"}}
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "links": {
                                "GetProfile": {
                                    "operationId": "getProfile",
                                    "parameters": {"X-Id": "$response.body#/id", "X-Name": "$response.body#/name"},
                                }
                            },
                        }
                    }
                }
            },
            "/profile": {
                "get": {
                    "operationId": "getProfile",
                    "parameters": [
                        ctx.openapi.parameter("header", "X-Id", {"type": "string"}),
                        ctx.openapi.parameter("header", "X-Name", name_schema),
                    ],
                }
            },
        }
    )

    is_fixed = False

    @app.route("/users")
    def users():
        return jsonify({"id": "linked-1", "name": name})

    @app.route("/profile")
    def profile():
        return jsonify({}), 500 if request.headers.get("X-Id") == "linked-1" and not is_fixed else 200

    result = cli.main(
        command[0],
        ctx.openapi.serve(app).schema_url,
        *command[1:],
        "--mode=positive",
        "--seed=1",
        "-c",
        "not_a_server_error",
    )

    assert re.findall(r"Server error|(?:Runtime|Network) Error", result.output.split("SUMMARY")[1]) == [
        "Server error"
    ], result.output

    replayed = [cli.main("replay").output]
    is_fixed = True
    replayed.append(cli.main("replay").output)

    assert re.findall(r"^  ([+x!] [A-Z]+)", "".join(replayed), re.MULTILINE) == ["x FAILED", "+ FIXED"], replayed
