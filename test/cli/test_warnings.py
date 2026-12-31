import itertools
import json

import pytest
import strawberry
from _pytest.main import ExitCode
from flask import Flask, Response, jsonify, request

import schemathesis
from schemathesis.cli.commands.run.warnings import auth_flow_suggestion
from schemathesis.core.transforms import deepclone
from test.apps.catalog.openapi import basic


def _serve_schema(ctx, cli, app_runner, schema: dict, routes):
    app = ctx.openapi.make_flask_app_from_schema(schema)

    for method, path, handler in routes:
        app.add_url_rule(path, f"{method}_{path}", handler, methods=[method])

    return app_runner.openapi_url(app)


def test_warnings_failing_the_run_are_named_in_the_final_line(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.basic()

    assert (
        cli.run(
            api.schema_url,
            "--checks=not_a_server_error",
            "--phases=fuzzing",
            "--max-examples=1",
            "--warnings=missing_auth,missing_test_data",
            config={"warnings": {"fail-on": True}},
        )
        == snapshot_cli
    )


def test_final_line_does_not_count_warnings_that_do_not_fail_the_run(ctx, cli):
    api = ctx.openapi.apps.basic()
    result = cli.run(
        api.schema_url,
        "--checks=not_a_server_error",
        "--phases=fuzzing",
        "--max-examples=1",
        "--include-path=/api/basic",
        "--include-path=/api/nope",
        config={"warnings": {"fail-on": ["missing_auth"]}},
    )
    assert result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0] == "Warnings fail the run"


def test_project_fail_on_applies_when_warnings_are_disabled_globally(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.basic()

    assert (
        cli.run(
            api.schema_url,
            "--checks=not_a_server_error",
            "--phases=fuzzing",
            "--max-examples=1",
            config={
                "warnings": False,
                "project": [{"title": api.spec["info"]["title"], "warnings": {"fail-on": ["missing_auth"]}}],
            },
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("project_warnings", "operation_warnings", "expected"),
    [
        (
            {"fail-on": ["missing_auth"]},
            {"display": ["missing_auth"]},
            (ExitCode.TESTS_FAILED, "Warnings fail the run"),
        ),
        ({"fail-on": True}, ["missing_auth"], (ExitCode.TESTS_FAILED, "Warnings fail the run")),
        ({"fail-on": True}, {"fail-on": False}, (ExitCode.OK, "1 warning")),
        ({"fail-on": True}, False, (ExitCode.OK, "No issues found")),
    ],
    ids=["display-table", "list", "fail-on-disabled", "warnings-disabled"],
)
def test_operation_warnings_inherit_project_fail_on(ctx, cli, project_warnings, operation_warnings, expected):
    api = ctx.openapi.apps.basic()

    result = cli.run(
        api.schema_url,
        "--checks=not_a_server_error",
        "--phases=fuzzing",
        "--max-examples=1",
        config={
            "warnings": project_warnings,
            "operations": [{"include-name": "GET /api/basic", "warnings": operation_warnings}],
        },
    )

    final_line = result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0]
    assert (result.exit_code, final_line) == expected


@pytest.mark.parametrize("fail_on", [["timeout_units"], True], ids=["specific", "all"])
def test_timeout_units_warning_with_fail_on(ctx, cli, fail_on):
    api = ctx.openapi.apps.success()

    result = cli.run(
        api.schema_url,
        "--request-timeout=5000",
        "--phases=fuzzing",
        "--max-examples=1",
        config={"warnings": {"fail-on": fail_on}},
    )

    final_line = result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0]
    assert (result.exit_code, final_line) == (ExitCode.TESTS_FAILED, "Warnings fail the run")


def test_missing_deserializer_warning_grouped_by_media_type(cli, ctx, snapshot_cli):
    html = {"text/html": {"schema": {"type": "object", "properties": {"id": {"type": "integer"}}}}}
    msgpack = {"application/msgpack": {"schema": {"type": "object", "properties": {"id": {"type": "integer"}}}}}
    schema_path = ctx.openapi.write_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": {"description": "Success", "content": html},
                        "404": {"description": "Not Found", "content": html},
                    }
                }
            },
            "/orders": {
                "get": {
                    "responses": {
                        "200": {"description": "Success", "content": html},
                        "404": {"description": "Not Found", "content": {**html, **msgpack}},
                    }
                }
            },
        }
    )

    api = ctx.openapi.apps.success()
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", "--max-examples=1") == snapshot_cli


def test_missing_deserializer_warning_names_unvalidated_media_type(cli, ctx, snapshot_cli):
    # JSON responses are validated; only the CSV and XML variants are skipped
    body = {"type": "object", "properties": {"id": {"type": "integer"}}}
    schema_path = ctx.openapi.write_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "Success",
                            "content": {
                                "application/json": {"schema": body},
                                "application/xml": {"schema": body},
                                "text/csv": {"schema": body},
                            },
                        }
                    }
                }
            }
        }
    )

    api = ctx.openapi.apps.success()
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "--warnings=missing_deserializer", "--max-examples=1")
        == snapshot_cli
    )


def _write_msgpack_schema(ctx):
    return ctx.openapi.write_schema(
        {
            "/users": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "integer"}}},
                            description="Success",
                            media_type="application/msgpack",
                        )
                    }
                }
            }
        }
    )


def test_missing_deserializer_warning_with_fail_on(cli, ctx, tmp_path, monkeypatch):
    schema_path = _write_msgpack_schema(ctx)

    config_file = tmp_path / "schemathesis.toml"
    config_file.write_text("""
[warnings]
fail-on = ["missing_deserializer"]
""")
    monkeypatch.chdir(tmp_path)

    api = ctx.openapi.apps.success()
    result = cli.run_and_assert(
        str(schema_path), f"--url={api.base_url}/api", "--max-examples=1", exit_code=ExitCode.TESTS_FAILED
    )

    assert "WARNINGS" in result.stdout
    assert "Schema validation skipped" in result.stdout


def test_warnings_off_via_cli(cli, ctx):
    schema_path = _write_msgpack_schema(ctx)

    api = ctx.openapi.apps.success()
    result = cli.run(str(schema_path), f"--url={api.base_url}/api", "--warnings=off", "--max-examples=1")

    assert "WARNINGS" not in result.stdout
    assert "Schema validation skipped" not in result.stdout


def test_final_line_counts_all_warning_kinds_in_run(cli, ctx, app_runner, snapshot_cli):
    # The footer counts warning kinds, not only operations with missing auth.
    schema = ctx.openapi.build_schema(
        {
            "/auth": {"get": {"responses": {"200": ctx.openapi.response({"type": "object"})}}},
            "/missing": {"get": {"responses": {"200": ctx.openapi.response({"type": "object"})}}},
        }
    )

    def auth():  # type: ignore[no-untyped-def]
        return Response(status=401)

    def missing():  # type: ignore[no-untyped-def]
        return Response(status=404)

    schema_url = _serve_schema(ctx, cli, app_runner, schema, [("GET", "/auth", auth), ("GET", "/missing", missing)])
    assert cli.run(schema_url, "--checks=not_a_server_error", "--max-examples=1") == snapshot_cli


def test_warning_on_no_2xx(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.always_incorrect()
    assert (
        cli.run(
            api.schema_url,
            "-c not_a_server_error",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_warning_on_no_2xx_options_only(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.always_incorrect()
    assert (
        cli.run(
            api.schema_url,
            "--mode=all",
            "--phases=coverage",
            "-c not_a_server_error",
            "--phases=coverage",
            "--mode=negative",
            "-n 10",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ["args", "kwargs"],
    [
        ((), {}),
        (("--warnings=off",), {}),
        (("--warnings=missing_test_data",), {}),
        (
            (),
            {
                "config": {
                    "operations": [
                        {"include-name": "GET /api/failure", "warnings": False},
                    ],
                }
            },
        ),
        (
            (),
            {
                "config": {
                    "warnings": False,
                    "operations": [
                        {"include-name": "GET /api/failure", "warnings": ["missing_test_data"]},
                    ],
                }
            },
        ),
        (
            (),
            {
                "config": {
                    "operations": [
                        {"include-name": "GET /api/failure", "warnings": {"fail-on": ["missing_test_data"]}},
                    ],
                }
            },
        ),
    ],
    ids=["default", "disabled-all", "selected", "disabled-operation", "enabled-operation", "fail-on-operation"],
)
def test_warning_on_all_not_found(ctx, cli, snapshot_cli, args, kwargs):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            f"--url={api.base_url}/v4/",
            "-c not_a_server_error",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 10",
            *args,
            **kwargs,
        )
        == snapshot_cli
    )


def test_warning_on_many_operations(ctx, cli, snapshot_cli):
    api = ctx.openapi.serve(basic.success_failure_multiple_failures_custom_format())
    assert (
        cli.run(
            api.schema_url,
            f"--url={api.base_url}/v4/",
            "-c not_a_server_error",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_missing_test_data_advice_for_linked_operations(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert (
        cli.run(
            api.schema_url,
            "-c not_a_server_error",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_missing_test_data_advice_for_unusable_linked_data(ctx, cli, snapshot_cli):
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
                                "GetItem": {"operationId": "getItem", "parameters": {"item_id": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/items/{item_id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"id": "unknown"}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        return jsonify({"message": "Not found"}), 404

    assert (
        cli.run_openapi_app(
            app,
            "-c not_a_server_error",
            "--phases=fuzzing,stateful",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_withdrawn_missing_test_data_warning_does_not_fail_the_run(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {
                                    "operationId": "getItem",
                                    "parameters": {"item_id": "$response.body#/id"},
                                }
                            },
                        }
                    }
                }
            },
            "/items/{item_id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    items = set()

    @app.route("/items", methods=["POST"])
    def create_item():
        item_id = f"item-{len(items) + 1}"
        items.add(item_id)
        return jsonify({"id": item_id}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        if item_id in items:
            return jsonify({"id": item_id})
        return jsonify({"message": "Not found"}), 404

    result = cli.run_openapi_app(
        app,
        "-c not_a_server_error",
        "--phases=fuzzing,stateful",
        "--mode=positive",
        "--max-examples=10",
        config={"warnings": {"fail-on": ["missing_test_data"]}},
    )

    assert (
        "WARNINGS" in result.stdout,
        result.exit_code,
        result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0],
    ) == (False, ExitCode.OK, "No issues found")


def _run_missing_test_data(cli, app, phases, **config):
    result = cli.run_openapi_app(
        app,
        "-c not_a_server_error",
        f"--phases={phases}",
        "--mode=positive",
        "--max-examples=10",
        config={"warnings": {"fail-on": ["missing_test_data"]}, **config},
    )
    return (
        "Missing test data" in result.stdout,
        result.exit_code,
        result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0],
    )


def test_missing_test_data_warning_withdrawn_by_later_phase(ctx, cli):
    # The schema example refers to a resource the server lacks; generated values reach existing ones.
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [
                        {
                            "name": "item_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                            "example": "missing",
                        }
                    ],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
        }
    )

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        if item_id == "missing":
            return jsonify({"message": "Not found"}), 404
        return jsonify({"id": item_id})

    assert _run_missing_test_data(cli, app, "examples,fuzzing") == (False, ExitCode.OK, "No issues found")


def test_missing_test_data_per_operation_fail_on_ignores_other_operations(ctx, cli):
    # Only `GET /orders/{id}` fails on the warning, and a later phase withdraws it; `GET /items/{id}` stays warned.
    parameters = [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}, "example": "missing"}]
    responses = {"200": {"description": "OK"}, "404": {"description": "Not found"}}
    app = ctx.openapi.make_flask_app(
        {
            "/items/{id}": {"get": {"parameters": parameters, "responses": responses}},
            "/orders/{id}": {"get": {"parameters": parameters, "responses": responses}},
        }
    )

    @app.route("/items/<id>", methods=["GET"])
    def get_item(id):
        return jsonify({"message": "Not found"}), 404

    @app.route("/orders/<id>", methods=["GET"])
    def get_order(id):
        if id == "missing":
            return jsonify({"message": "Not found"}), 404
        return jsonify({"id": id})

    assert _run_missing_test_data(
        cli,
        app,
        "examples,fuzzing",
        warnings=True,
        operations=[{"include-name": "GET /orders/{id}", "warnings": {"fail-on": ["missing_test_data"]}}],
    ) == (True, ExitCode.OK, "1 warning")


def test_missing_test_data_warning_withdrawn_by_documented_redirect(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"item_id": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/items/{item_id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        {
                            "name": "item_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                            "example": "missing",
                        }
                    ],
                    "responses": {"303": {"description": "See Other"}, "404": {"description": "Not found"}},
                }
            },
        }
    )
    items = set()

    @app.route("/items", methods=["POST"])
    def create_item():
        item_id = f"item-{len(items) + 1}"
        items.add(item_id)
        return jsonify({"id": item_id}), 201

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        if item_id in items:
            return Response(status=303, headers={"Location": f"https://example.com/{item_id}"})
        return jsonify({"message": "Not found"}), 404

    assert _run_missing_test_data(cli, app, "examples,stateful", **{"max-redirects": 0}) == (
        False,
        ExitCode.OK,
        "No issues found",
    )


def test_missing_test_data_advice_from_dependency_graph(ctx, cli, snapshot_cli):
    # Inferred graph advice: `POST /orders` feeds the receipt, nothing feeds invoices, `GET /status` needs no resource.
    app = ctx.openapi.make_flask_app(
        {
            "/orders": {
                "post": {
                    "responses": {
                        "201": ctx.openapi.response(
                            {"type": "object", "properties": {"id": {"type": "string"}}}, description="Created"
                        )
                    }
                }
            },
            "/orders/{orderId}/receipt": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "orderId", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
            "/invoices/{invoiceId}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "invoiceId", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
            "/status": {"get": {"responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}}}},
        }
    )

    @app.route("/orders", methods=["POST"])
    def create_order():
        return jsonify({"id": "order-1"}), 201

    @app.route("/orders/<order_id>/receipt", methods=["GET"])
    def get_receipt(order_id):
        return jsonify({"message": "Not found"}), 404

    @app.route("/invoices/<invoice_id>", methods=["GET"])
    def get_invoice(invoice_id):
        return jsonify({"message": "Not found"}), 404

    @app.route("/status", methods=["GET"])
    def get_status():
        return jsonify({"message": "Not found"}), 404

    assert (
        cli.run_openapi_app(
            app,
            "-c not_a_server_error",
            "--phases=fuzzing",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_missing_test_data_advice_counts_inferred_links(ctx, cli, snapshot_cli):
    item = {"type": "object", "properties": {"id": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            "/categories": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {"type": "object", "properties": {"data": {"type": "array", "items": item}}},
                            description="OK",
                        )
                    }
                }
            },
            "/categories/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {
                        "200": ctx.openapi.response(item, description="OK"),
                        "404": {"description": "Not found"},
                    },
                }
            },
        }
    )

    @app.route("/categories", methods=["GET"])
    def list_categories():
        return jsonify({"data": [{"id": "1"}, {"id": "2"}]})

    @app.route("/categories/<category_id>", methods=["GET"])
    def get_category(category_id):
        return jsonify({"message": "Not found"}), 404

    assert (
        cli.run_openapi_app(
            app,
            "-c not_a_server_error",
            "--phases=fuzzing,stateful",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_missing_test_data_advice_grouped_by_cause(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.users_crud()
    assert (
        cli.run(
            api.schema_url,
            f"--url={api.base_url}/v4/",
            "-c not_a_server_error",
            "--phases=fuzzing,stateful",
            "--mode=positive",
            "-n 10",
        )
        == snapshot_cli
    )


def test_constants_extraction_warning_displayed(cli, ctx):
    @schemathesis.python.constants
    def broken_source():
        raise RuntimeError("boom in source")

    api = ctx.openapi.apps.success()
    result = cli.run(api.schema_url, "--max-examples=1")

    assert "WARNINGS" in result.stdout
    assert "broken_source" in result.stdout


def _base_path_app(ctx, app_runner, schema):
    app = ctx.openapi.make_flask_app_from_schema(schema)

    @app.route("/api/users")
    def users():
        return Response('{"ok": true}', status=200, content_type="application/json")

    return app_runner.openapi_url(app)


USERS = {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}}


@pytest.mark.parametrize(
    "schema_kwargs",
    [{"version": "2.0"}, {"servers": [{"url": "/api"}]}],
    ids=["swagger-basepath", "openapi-servers"],
)
def test_warns_when_base_url_omits_the_declared_path(ctx, cli, app_runner, snapshot_cli, schema_kwargs):
    schema_url = _base_path_app(ctx, app_runner, ctx.openapi.build_schema(USERS, **schema_kwargs))
    base = schema_url.rsplit("/", 1)[0]

    assert cli.run(schema_url, f"--url={base}", "--max-examples=2", "--phases=fuzzing") == snapshot_cli


def test_silent_when_the_url_already_has_the_path(ctx, cli, app_runner, snapshot_cli):
    schema_url = _base_path_app(ctx, app_runner, ctx.openapi.build_schema(USERS, version="2.0"))
    base = schema_url.rsplit("/", 1)[0]

    assert cli.run(schema_url, f"--url={base}/api", "--max-examples=2", "--phases=fuzzing") == snapshot_cli


def test_silent_when_the_schema_declares_no_base_path(ctx, cli, app_runner, snapshot_cli):
    schema_url = _base_path_app(ctx, app_runner, ctx.openapi.build_schema(USERS))
    base = schema_url.rsplit("/", 1)[0]

    assert cli.run(schema_url, f"--url={base}", "--max-examples=2", "--phases=fuzzing") == snapshot_cli


def test_gone_operations_do_not_suggest_another_base_url(ctx, cli, app_runner, snapshot_cli):
    # A server that knows the operation was removed got the request at the right address.
    app = ctx.openapi.make_flask_app_from_schema(ctx.openapi.build_schema(USERS, version="2.0"))
    app.add_url_rule("/users", "users", lambda: ("", 410))
    schema_url = app_runner.openapi_url(app)

    assert (
        cli.run(
            schema_url,
            f"--url={schema_url.rsplit('/', 1)[0]}",
            "--max-examples=2",
            "--phases=fuzzing",
            "--checks=positive_data_acceptance",
        )
        == snapshot_cli
    )


ORDERS = {
    "/orders/{orderId}": {
        "get": {
            "parameters": [{"name": "orderId", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}, "404": {"description": "Not Found"}},
        }
    }
}


def _rejected_once_then_served(ctx, cli, app_runner, paths, routes):
    schema = ctx.openapi.build_schema(
        {
            "/thing": {
                "get": {
                    "parameters": [
                        {"name": "q", "in": "query", "schema": {"type": "integer"}, "examples": {"only": {"value": 7}}}
                    ],
                }
            },
            **paths,
        }
    )
    calls = {"n": 0}

    def thing():
        calls["n"] += 1
        if calls["n"] == 1:
            return Response(status=401)
        return Response('{"ok": true}', status=200, content_type="application/json")

    return _serve_schema(ctx, cli, app_runner, schema, [("GET", "/thing", thing), *routes])


def _not_found(order_id):
    return Response(status=404)


@pytest.mark.parametrize(
    ("paths", "routes", "final_line"),
    [
        ({}, [], "No issues found"),
        (ORDERS, [("GET", "/orders/<order_id>", _not_found)], "1 warning"),
    ],
    ids=["no-other-warnings", "other-warning-not-in-fail-on"],
)
def test_withdrawn_missing_auth_warning_does_not_fail_the_run(ctx, cli, app_runner, paths, routes, final_line):
    schema_url = _rejected_once_then_served(ctx, cli, app_runner, paths, routes)
    result = cli.run(
        schema_url,
        "-c not_a_server_error",
        "--max-examples=5",
        "--phases=examples,fuzzing",
        config={"warnings": {"fail-on": ["missing_auth"]}},
    )
    assert (
        result.exit_code,
        result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0],
        "Authentication failed" in result.stdout,
    ) == (ExitCode.OK, final_line, False)


LOW_VALID_RATE_ARGS = ("--max-examples=10", "--phases=fuzzing", "-m", "positive", "--warnings=low_valid_rate")


def _orders_app(ctx, *, accept_every, rejection_status=404):
    app = ctx.openapi.make_flask_app(ORDERS)
    calls = itertools.count()

    @app.route("/orders/<order_id>")
    def orders(order_id):
        if next(calls) % accept_every == 0:
            return jsonify({"id": order_id})
        return jsonify({"error": "unavailable"}), rejection_status

    return app


def test_low_valid_rate_is_opt_in(ctx, cli):
    app = _orders_app(ctx, accept_every=10)

    result = cli.run_openapi_app(app, "--max-examples=10", "--phases=fuzzing", "-m", "positive")

    assert "Low valid-input rate" not in result.stdout


@pytest.mark.parametrize(
    ("rejection_status", "expected"),
    [
        (422, ("(1/10, 9 rejected)", "refused on their data")),
        (409, ("(1/10, 9 conflicts)", "collided with existing resources")),
        (410, ("(1/10, 9 not found)", "addressed resources that do not exist")),
    ],
    ids=["rejections-from-missing-resources", "conflicts-from-rejections", "deleted-resources-from-rejections"],
)
def test_low_valid_rate_distinguishes(ctx, cli, rejection_status, expected):
    app = _orders_app(ctx, accept_every=10, rejection_status=rejection_status)

    result = cli.run_openapi_app(app, *LOW_VALID_RATE_ARGS, "--checks=not_a_server_error")

    assert {line: line in result.stdout for line in expected} == dict.fromkeys(expected, True)


@pytest.mark.parametrize("rejection_status", [429, 300], ids=["rate-limited-requests", "redirect-responses"])
def test_no_low_valid_rate_warning_for(ctx, cli, rejection_status):
    app = _orders_app(ctx, accept_every=10, rejection_status=rejection_status)

    result = cli.run_openapi_app(app, *LOW_VALID_RATE_ARGS, "--checks=not_a_server_error")

    assert "Low valid-input rate" not in result.stdout


def test_no_low_valid_rate_warning_when_most_requests_are_accepted(ctx, cli):
    app = _orders_app(ctx, accept_every=1)

    result = cli.run_openapi_app(app, *LOW_VALID_RATE_ARGS)

    assert "Low valid-input rate" not in result.stdout


def test_low_valid_rate_threshold_is_configurable(ctx, cli, tmp_path, monkeypatch):
    config_file = tmp_path / "schemathesis.toml"
    config_file.write_text("""
[warnings]
display = ["low_valid_rate"]

[warnings.low_valid_rate]
threshold = 0.05
""")
    monkeypatch.chdir(tmp_path)
    app = _orders_app(ctx, accept_every=10)

    result = cli.run_openapi_app(app, "--max-examples=10", "--phases=fuzzing", "-m", "positive")

    assert "Low valid-input rate" not in result.stdout


def _erratic_books_schema():
    calls = itertools.count()

    @strawberry.type
    class Book:
        id: str
        title: str

    @strawberry.type
    class Query:
        @strawberry.field
        def get_book(self, book_id: str) -> Book:
            if next(calls) % 10 == 0:
                return Book(id=book_id, title="Hitchhiker")
            raise ValueError("Book not found")

    return strawberry.Schema(query=Query)


def test_low_valid_rate_for_graphql(ctx, cli, snapshot_cli):
    # GraphQL returns 200 whether it served the query or only returned errors.
    api = ctx.graphql.apps.from_schema(_erratic_books_schema())

    assert cli.run(api.schema_url, *LOW_VALID_RATE_ARGS, "--continue-on-failure") == snapshot_cli


def test_low_valid_rate_for_grpc(ctx, cli, snapshot_cli):
    server = ctx.grpc.apps.users()
    # The server finds user 1 and not user 404.
    module = ctx.write_pymodule(
        """
import itertools

calls = itertools.count()

@schemathesis.hook
def map_body(context, body):
    return {"userId": 404 if next(calls) % 10 else 1}
        """
    )

    assert (
        cli.run(server.target, "--include-name=pkg.Users/GetUser", *LOW_VALID_RATE_ARGS, hooks=module) == snapshot_cli
    )


GRAPHQL_SDL = """
type Book {
  id: String!
  title: String!
}

type Query {
  getBook(bookId: String!): Book!
}
"""


def test_missing_test_data_for_graphql(ctx, cli, snapshot_cli):
    # A 200 with neither `data` nor `errors` fails no check, so nothing else in the run says the query was never served.
    sdl = ctx.graphql.write_sdl(GRAPHQL_SDL)
    api = ctx.graphql.apps.canned_response({"data": None})

    assert (
        cli.run(
            str(sdl),
            f"--url={api.schema_url}",
            "--max-examples=5",
            "--phases=fuzzing",
            "-m",
            "positive",
        )
        == snapshot_cli
    )


def test_state_conflict_for_graphql(ctx, cli, snapshot_cli):
    sdl = ctx.graphql.write_sdl(GRAPHQL_SDL)
    api = ctx.graphql.apps.canned_response(
        {"data": None, "errors": [{"message": "Checked out", "path": ["getBook"], "extensions": {"code": "CONFLICT"}}]}
    )
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def classify_call_outcome(context, case, response):
    return schemathesis.CallOutcome.CONFLICT
"""
    )

    assert (
        cli.run(
            str(sdl),
            f"--url={api.schema_url}",
            "--max-examples=5",
            "--phases=fuzzing",
            "--mode=positive",
            "--checks=not_a_server_error",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("code", "status_code"),
    [("UNAUTHENTICATED", 200), ("FORBIDDEN", 200), ("UNAUTHENTICATED", 401)],
    ids=["UNAUTHENTICATED", "FORBIDDEN", "http-401"],
)
def test_missing_auth_for_graphql(ctx, cli, snapshot_cli, code, status_code):
    # GraphQL servers report a missing login in `errors` of a 200 response, some also with an HTTP 401.
    sdl = ctx.graphql.write_sdl(GRAPHQL_SDL)
    api = ctx.graphql.apps.canned_response(
        {"data": None, "errors": [{"message": "Not authenticated", "path": ["getBook"], "extensions": {"code": code}}]},
        status_code=status_code,
    )

    assert cli.run(str(sdl), f"--url={api.schema_url}", "--max-examples=5", "--phases=fuzzing") == snapshot_cli


GRAPHQL_SDL_WITH_MUTATION = f"""{GRAPHQL_SDL}
type Mutation {{
  addBook(title: String!): Book!
}}
"""


# The canned responses ignore the selection set.
def test_missing_test_data_for_graphql_survives_stateful(ctx, cli, app_runner, snapshot_cli):
    # The mutation is served, so the stateful phase reaches the query - but it still returns no data.
    sdl = ctx.graphql.write_sdl(GRAPHQL_SDL_WITH_MUTATION)

    app = Flask(__name__)

    @app.route("/graphql", methods=["POST"])
    def graphql():
        if "addBook" in request.get_data(as_text=True):
            return jsonify({"data": {"addBook": {"id": "1", "title": "Hitchhiker"}}})
        return jsonify({"data": None})

    assert (
        cli.run(
            str(sdl),
            f"--url={app_runner.openapi_url(app, path='/graphql')}",
            "--max-examples=5",
            "-m",
            "positive",
            "--exclude-checks=response_schema_conformance",
        )
        == snapshot_cli
    )


def test_validation_mismatch_ignores_undeclared_method_probes(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/bookings/{booking_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "booking_id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not found"}},
                }
            },
            "/bookings": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                    "responses": {"201": {"description": "Created"}, "422": {"description": "Invalid"}},
                }
            },
        }
    )

    @app.route("/bookings/<booking_id>", methods=["GET"], provide_automatic_options=False)
    def get_booking(booking_id):
        return jsonify({"detail": "Not found"}), 404

    @app.route("/bookings", methods=["POST"], provide_automatic_options=False)
    def create_booking():
        return jsonify({"detail": "Invalid"}), 422

    assert cli.run_openapi_app(app, "--phases=coverage", "-c not_a_server_error") == snapshot_cli


def test_validation_mismatch_ignores_negative_rejections(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("path", "item_id", {"type": "integer"}),
                        ctx.openapi.parameter(
                            "query", "p0", {"type": "integer", "minimum": 1, "maximum": 100}, required=False
                        ),
                    ],
                    "responses": {
                        "200": {"description": "OK"},
                        "404": {"description": "Not found"},
                        "422": {"description": "Invalid"},
                    },
                }
            }
        }
    )

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        try:
            int(item_id)
            values = [int(value) for value in request.args.getlist("p0")]
        except ValueError:
            return jsonify({"detail": "Invalid"}), 422
        if len(values) > 1 or any(not 1 <= value <= 100 for value in values):
            return jsonify({"detail": "Invalid"}), 422
        return jsonify({"detail": "Not found"}), 404

    assert cli.run_openapi_app(app, "--phases=coverage", "--max-examples=10") == snapshot_cli


CLASSIFY_CONFLICT_AS_REJECTION = """
@schemathesis.hook
def classify_call_outcome(context, case, response):
    if response.status_code == 409:
        return schemathesis.CallOutcome.REJECTED
"""


@pytest.mark.parametrize(
    ("status", "hooks", "expected"),
    [
        (422, "", {"Schema validation mismatch"}),
        (409, "", set()),
        (409, CLASSIFY_CONFLICT_AS_REJECTION, {"Schema validation mismatch"}),
    ],
    ids=["rejected", "conflict", "conflict-classified-as-rejection"],
)
def test_validation_mismatch_ignores_conflicts(ctx, cli, status, hooks, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "delete": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer", "minimum": 1})],
                    "responses": {"204": {"description": "Deleted"}, "409": {"description": "Referenced"}},
                }
            }
        }
    )

    @app.route("/items/<item_id>", methods=["DELETE"])
    def delete_item(item_id):
        return jsonify({"detail": "Unavailable"}), status

    result = cli.run_openapi_app(app, "--max-examples=10", "-c not_a_server_error", hooks=ctx.write_pymodule(hooks))

    assert {
        title for title in ("Schema validation mismatch", "Missing test data") if title in result.stdout
    } == expected, result.stdout


# Oversized strings go out after the other coverage cases; a size limit refusing them is not a schema mismatch.
def test_no_validation_mismatch_when_only_oversized_strings_are_rejected(ctx, cli):
    api = ctx.openapi.apps.notes_with_size_limit()

    result = cli.run(
        api.schema_url, "--phases=coverage", "--mode=positive", "--exclude-checks=positive_data_acceptance"
    )

    assert "Schema validation mismatch" not in result.stdout


def test_missing_test_data_ignores_negative_not_found(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}, "422": {"description": "Invalid"}},
                }
            }
        }
    )

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        try:
            int(item_id)
        except ValueError:
            return jsonify({"detail": "Not found"}), 404
        return jsonify({"detail": "Invalid"}), 422

    assert cli.run_openapi_app(app, "--phases=coverage", "-c not_a_server_error") == snapshot_cli


# The auth-rejected operation keeps its own warning; only the throttled one is reported as rate-limited.
def test_rate_limited_operation_warning(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "required": ["name"],
                            "properties": {"name": {"type": "string", "maxLength": 5}},
                        }
                    ),
                    "responses": {
                        "200": {"description": "OK"},
                        "400": {"description": "Invalid"},
                        "429": {"description": "Too Many Requests"},
                    },
                }
            },
            "/profile": {"get": {"responses": {"200": {"description": "OK"}, "401": {"description": "No auth"}}}},
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return jsonify({"detail": "Too Many Requests"}), 429

    @app.route("/profile", methods=["GET"])
    def profile():
        return jsonify({"detail": "Unauthorized"}), 401

    assert cli.run_openapi_app(app, "--max-examples=10", "-c not_a_server_error") == snapshot_cli


def _never_accepted_app(ctx, rejections, body):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {"get": {"responses": {"200": {"description": "OK"}}}},
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )
    statuses = itertools.cycle(rejections)

    @app.route("/items", methods=["GET"])
    def list_items():
        return jsonify([])

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        return body, next(statuses)

    return app


# Below the share each warning needs on its own, yet the operation never accepted a valid request.
@pytest.mark.parametrize(
    ("rejections", "body"),
    [
        ([401, 429], {"detail": "Rejected"}),
        ([429, 401, 403], {"detail": "Rejected"}),
        ([429, 429, 401], {"detail": "Rejected"}),
        ([404, 404, 300], {"detail": "Rejected"}),
        ([410], {"detail": "Rejected"}),
        ([410, 404], {"detail": "Rejected"}),
        ([400, 400, 300], {"detail": "Rejected"}),
        ([409], {"detail": "Rejected"}),
        ([409], ""),
        ([409, 409, 404], {"detail": "Rejected"}),
        ([409, 409, 400], {"detail": "Rejected"}),
        ([201, *[409] * 50], {"detail": "Rejected"}),
    ],
    ids=[
        "auth",
        "auth-split-across-codes",
        "rate-limited",
        "not-found",
        "gone",
        "gone-or-not-found",
        "rejected",
        "conflict",
        "conflict-without-body",
        "conflict-over-not-found",
        "conflict-over-rejected",
        "conflicts-after-success",
    ],
)
def test_operation_never_accepting_valid_requests_warns_by_most_common_status(ctx, cli, snapshot_cli, rejections, body):
    app = _never_accepted_app(ctx, rejections, body)

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "--phases=fuzzing",
            "--mode=positive",
            "--seed=1",
            "-c not_a_server_error",
            config={
                "warnings": {
                    "fail-on": [
                        "missing_auth",
                        "rate_limited",
                        "missing_test_data",
                        "validation_mismatch",
                        "state_conflict",
                    ]
                }
            },
        )
        == snapshot_cli
    )


# Coverage requests only made-up IDs, and the stateful phase follows the link to an existing report.
# More examples may request made-up IDs as often as the existing report.
@pytest.mark.parametrize(
    ("created", "generated_status", "linked_status"),
    [
        ({"id": "report-1"}, 404, 409),
        ({"id": "report-1"}, 404, 200),
        ({"id": "report-1"}, 409, 200),
        ({"id": "report-1"}, 404, 401),
        ({}, 404, 200),
    ],
    ids=["conflict", "served", "served-after-conflicts", "unauthorized", "no-linked-value"],
)
@pytest.mark.snapshot(replace_phase_statistic=True)
def test_linked_requests_decide_the_warning_for_missing_resources(
    ctx, cli, snapshot_cli, created, generated_status, linked_status
):
    report = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app(
        {
            "/reports": {
                "post": {
                    "responses": {
                        "202": {
                            **ctx.openapi.response(report, description="Accepted"),
                            "links": {
                                "GetFile": {
                                    "operationId": "getFile",
                                    "parameters": {"report_id": "$response.body#/id"},
                                }
                            },
                        }
                    }
                }
            },
            "/reports/{report_id}/file": {
                "get": {
                    "operationId": "getFile",
                    "parameters": [ctx.openapi.parameter("path", "report_id", {"type": "string"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )

    @app.route("/reports", methods=["POST"])
    def create_report():
        return jsonify(created), 202

    @app.route("/reports/<report_id>/file", methods=["GET"])
    def get_file(report_id):
        body = json.dumps({"detail": "Report is not ready"}, indent=2)
        return body, linked_status if report_id == "report-1" else generated_status

    assert (
        cli.run_openapi_app(
            app,
            "-c not_a_server_error",
            "--phases=coverage,stateful",
            "--mode=positive",
            "--max-examples=1",
            config={"phases": {"coverage": {"extra-data-sources": {"responses": False}}}},
        )
        == snapshot_cli
    )


def test_state_conflict_for_grpc(ctx, cli, snapshot_cli):
    server = ctx.grpc.apps.users()
    # The server refuses user 9 with `FAILED_PRECONDITION`.
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def map_body(context, body):
    return {"userId": 9}
        """
    )

    assert (
        cli.run(
            server.target,
            "--include-name=pkg.Users/GetUser",
            "--phases=fuzzing",
            "--mode=positive",
            "--max-examples=10",
            hooks=module,
        )
        == snapshot_cli
    )


def test_fail_on_list_displays_the_warnings_it_names(ctx, cli, snapshot_cli):
    app = _orders_app(ctx, accept_every=10)

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=10",
            "--phases=fuzzing",
            "--mode=positive",
            "--checks=not_a_server_error",
            config={"warnings": {"fail-on": ["low_valid_rate"]}},
        )
        == snapshot_cli
    )


def test_fail_on_all_covers_warnings_enabled_on_the_command_line(ctx, cli):
    app = _orders_app(ctx, accept_every=10)

    result = cli.run_openapi_app(
        app,
        "--max-examples=10",
        "--phases=fuzzing",
        "--mode=positive",
        "--checks=not_a_server_error",
        "--warnings=low_valid_rate",
        config={"warnings": {"fail-on": True}},
    )

    assert result.exit_code == ExitCode.TESTS_FAILED
    assert "Warnings fail the run" in result.stdout


@pytest.mark.parametrize("extra", [[], ["--checks=not_a_server_error"]], ids=["all-checks", "passing-checks"])
def test_method_not_allowed_warning_in_cli_output(cli, ctx, snapshot_cli, extra):
    api = ctx.openapi.apps.unimplemented_method()
    assert (
        cli.run(
            api.schema_url,
            "--max-examples=10",
            "--phases=examples,coverage,fuzzing",
            "--mode=positive",
            "--continue-on-failure",
            *extra,
        )
        == snapshot_cli
    )


def test_method_not_allowed_warning_hidden_when_not_displayed(cli, ctx, snapshot_cli):
    api = ctx.openapi.apps.unimplemented_method()

    assert (
        cli.run(
            api.schema_url,
            "--max-examples=10",
            "--phases=examples,coverage,fuzzing",
            "--mode=positive",
            "--continue-on-failure",
            "--warnings=missing_auth",
        )
        == snapshot_cli
    )


# Only phases whose accepted share falls below the threshold are listed.
def test_low_valid_rate_lists_only_phases_below_threshold(ctx, cli, snapshot_cli):
    app = _orders_app(ctx, accept_every=10)

    assert (
        cli.run_openapi_app(
            app, "--max-examples=10", "--phases=coverage,fuzzing", "-m", "positive", "--warnings=low_valid_rate"
        )
        == snapshot_cli
    )


SIGN_UP_THEN_LOG_IN = {
    "/auth/register": {
        "post": {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["email", "password"],
                            "properties": {"email": {"type": "string"}, "password": {"type": "string"}},
                        }
                    }
                }
            },
            "responses": {"200": {"description": "OK"}},
        }
    },
    "/auth/login": {
        "post": {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["email", "password"],
                            "properties": {"email": {"type": "string"}, "password": {"type": "string"}},
                        }
                    }
                }
            },
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "response": {"type": "object", "properties": {"accessToken": {"type": "string"}}}
                                },
                            }
                        }
                    },
                }
            },
        }
    },
    "/orders": {"get": {"security": [{"bearerAuth": []}], "responses": {"200": {"description": "OK"}}}},
    "/profile": {"get": {"security": [{"bearerAuth": []}], "responses": {"200": {"description": "OK"}}}},
}


def _serve_sign_up_then_log_in(ctx, cli, app_runner):
    schema = ctx.openapi.build_schema(
        SIGN_UP_THEN_LOG_IN,
        components={"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
    )
    return _serve_schema(
        ctx,
        cli,
        app_runner,
        schema,
        [
            ("POST", "/auth/register", lambda: jsonify({})),
            ("POST", "/auth/login", lambda: jsonify({})),
            ("GET", "/orders", lambda: (jsonify({}), 401)),
            ("GET", "/profile", lambda: (jsonify({}), 401)),
        ],
    )


def test_missing_auth_warning_suggests_login_config(ctx, cli, app_runner, snapshot_cli):
    schema_url = _serve_sign_up_then_log_in(ctx, cli, app_runner)
    assert (
        cli.run(schema_url, "--max-examples=5", "--phases=examples,fuzzing", "-c not_a_server_error", "--seed=1")
        == snapshot_cli
    )


def _sign_up_then_log_in(ctx, *, login_media_type="application/json", credential="email"):
    paths = deepclone(SIGN_UP_THEN_LOG_IN)
    for path in ("/auth/register", "/auth/login"):
        content = paths[path]["post"]["requestBody"]["content"]
        schema = content.pop("application/json")["schema"]
        schema["properties"] = {credential: {"type": "string"}, "password": {"type": "string"}}
        schema["required"] = [credential, "password"]
        content[login_media_type if path == "/auth/login" else "application/json"] = {"schema": schema}
    return ctx.openapi.load_schema(
        paths, components={"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}}
    )


def test_auth_flow_suggestion_for_form_login(ctx):
    assert auth_flow_suggestion(_sign_up_then_log_in(ctx, login_media_type="application/x-www-form-urlencoded")) == (
        "POST /auth/register and POST /auth/login look like a sign-up and login flow. "
        "Register an account, then add to schemathesis.toml:\n\n"
        "    [auth.dynamic.openapi.bearerAuth]\n"
        '    path = "/auth/login"\n'
        '    payload = { email = "${LOGIN_EMAIL}", password = "${LOGIN_PASSWORD}" }\n'
        '    payload_content_type = "application/x-www-form-urlencoded"\n'
        '    extract_selector = "/response/accessToken"'
    )


@pytest.mark.parametrize(
    ("credential", "payload"),
    [
        ("e-mail", 'e-mail = "${LOGIN_E_MAIL}", password = "${LOGIN_PASSWORD}"'),
        ("user", 'password = "${LOGIN_PASSWORD}", user = "${LOGIN_USER}"'),
    ],
    ids=["hyphenated", "shadows-os-variable"],
)
def test_auth_flow_suggestion_placeholders(ctx, credential, payload):
    assert f"    payload = {{ {payload} }}\n" in auth_flow_suggestion(_sign_up_then_log_in(ctx, credential=credential))


@pytest.mark.parametrize(
    "credentials", [("-H", "Authorization: Bearer expired"), ("--auth", "user:pass")], ids=["header", "basic-auth"]
)
def test_missing_auth_warning_keeps_generic_tip_when_credentials_are_provided(ctx, cli, app_runner, credentials):
    schema_url = _serve_sign_up_then_log_in(ctx, cli, app_runner)
    stdout = cli.run(
        schema_url,
        "--max-examples=5",
        "--phases=examples,fuzzing",
        "-c not_a_server_error",
        *credentials,
    ).stdout
    assert (
        "💡 Ensure valid authentication credentials are set via `--auth` or `-H`" in stdout,
        "sign-up" in stdout,
    ) == (
        True,
        False,
    )


def test_auth_flow_suggestion_skips_graphql(ctx):
    assert auth_flow_suggestion(ctx.graphql.load_sdl("type Query { ping: Int }")) is None


def test_method_not_allowed_warning_with_fail_on(cli, ctx):
    api = ctx.openapi.apps.unimplemented_method()

    result = cli.run(
        api.schema_url,
        "--max-examples=10",
        "--phases=examples,coverage,fuzzing",
        "--mode=positive",
        "--checks=not_a_server_error",
        config={"warnings": {"fail-on": ["method_not_allowed"]}},
    )

    final_line = result.stdout.strip().splitlines()[-1].strip("= ").rsplit(" in ", 1)[0]
    assert (result.exit_code, final_line) == (ExitCode.TESTS_FAILED, "Warnings fail the run")


def test_low_valid_rate_counts_skipped_duplicates_across_phases(ctx, cli, app_runner, tmp_path, monkeypatch):
    schema = ctx.openapi.build_schema(
        {
            "/items/{item_id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "item_id", {"type": "integer", "minimum": 1})],
                    "responses": {
                        "200": {"description": "OK"},
                        "404": {"description": "Not found"},
                    },
                }
            }
        }
    )

    def get_item(item_id):
        if int(item_id) in (1, 2, 3):
            return jsonify({"id": int(item_id)})
        return jsonify({"error": "missing"}), 404

    schema_url = _serve_schema(ctx, cli, app_runner, schema, [("GET", "/items/<item_id>", get_item)])
    (tmp_path / "schemathesis.toml").write_text("""
[dictionaries.existing_ids]
values = [1, 2, 3]

[parameters]
"path.item_id" = { dictionary = "existing_ids", probability = 0.25 }

[warnings]
display = ["low_valid_rate"]
""")
    monkeypatch.chdir(tmp_path)
    report_path = tmp_path / "report.json"

    result = cli.run(
        schema_url,
        "--phases=coverage,fuzzing",
        "--mode=positive",
        "--generation-unique-inputs",
        "--max-examples=15",
        "--seed=6",
        "--checks=not_a_server_error",
        f"--report-json-path={report_path}",
    )

    report = json.loads(report_path.read_text())
    assert (
        report["valid_rates"]["GET /items/{item_id}"]["fuzzing"]["accepted"],
        report["warnings"]["low_valid_rate"],
        "Low valid-input rate" in result.stdout,
    ) == (3, [], False)
