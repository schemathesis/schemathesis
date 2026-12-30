import _thread
import importlib
import json
import os
import pathlib
import platform
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import sysconfig
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
from urllib.parse import urljoin

import hypothesis
import jsonschema_rs
import pytest
import requests
import strawberry
import trustme
import yaml
from _pytest.main import ExitCode
from flask import Flask, Response, jsonify, redirect, request, url_for
from hypothesis.internal.observability import with_observability_callback

import schemathesis
import schemathesis.engine.run.setup
from schemathesis.cli.commands.run.context import ExecutionContext
from schemathesis.cli.commands.run.handlers.output import OutputHandler
from schemathesis.config import SchemathesisConfig
from schemathesis.config._output import MAX_PAYLOAD_SIZE
from schemathesis.core import time_budget
from schemathesis.core.hooks import HOOKS_MODULE_ENV_VAR
from schemathesis.core.shell import ShellType
from schemathesis.core.transport import StatusClass
from schemathesis.engine import Status, events
from schemathesis.engine.run import Phase, PhaseName
from schemathesis.engine.run.probes import HEADER_NAME
from test.apps.catalog.graphql import bookstore as graphql_bookstore
from test.apps.catalog.openapi import basic as openapi_basic
from test.apps.catalog.openapi import stateful
from test.apps.catalog.openapi import users as openapi_users
from test.apps.fragments import handlers
from test.apps.fragments.schemas import PAYLOAD_SCHEMA, linked_users
from test.fixtures.app_runner import accept_connections, wait_for_port
from test.utils import (
    DEEPLY_NESTED_ARRAY,
    HERE,
    crash_cache_dir,
    get_schema_path,
    internal_error_dir,
    raise_on_event,
    refusing_url,
)

SIMPLE_PATH = get_schema_path("simple_swagger.yaml")


def test_commands_help(cli, snapshot_cli):
    assert cli.main() == snapshot_cli


def test_run_subprocess(testdir):
    # The installed `schemathesis` entry point must run.
    result = testdir.run(str(pathlib.Path(sys.executable).with_name("schemathesis")))
    assert result.ret == ExitCode.INTERRUPTED


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_run_as_module(testdir):
    result = testdir.run(sys.executable, "-m", "schemathesis.cli")
    assert result.ret == ExitCode.INTERRUPTED


@pytest.mark.parametrize(
    "args",
    [
        (),
        (SIMPLE_PATH,),
        (SIMPLE_PATH, "--url=test"),
        (SIMPLE_PATH, "--url=127.0.0.1:8080"),
        ("http://127.0.0.1", "--request-timeout=-5"),
        ("http://127.0.0.1", "--request-timeout=0"),
        ("http://127.0.0.1", "--auth=123"),
        ("http://127.0.0.1", "--auth=:pass"),
        ("http://127.0.0.1", "--auth=тест:pass"),
        ("http://127.0.0.1", "--auth=user:тест"),
        ("http://127.0.0.1", "--header=123"),
        ("http://127.0.0.1", "--header=:"),
        ("http://127.0.0.1", "--header= :"),
        ("http://127.0.0.1", "--header=тест:test"),
        ("http://127.0.0.1", "--header=test:тест"),
        ("//test",),
        ("http://127.0.0.1", "--max-response-time=0"),
        ("unknown.json",),
        ("unknown.json", "--url=http://127.0.0.1"),
        ("--help",),
        ("http://127.0.0.1", "--generation-codec=foobar"),
        ("http://127.0.0.1", "--report=unknown"),
        (SIMPLE_PATH, "--url=http://127.0.0.1:abc"),
        (SIMPLE_PATH, "--url=http://127.0.0.1:99999"),
        (SIMPLE_PATH, "--origin=http://127.0.0.1:abc"),
        ("grpc://127.0.0.1:abc",),
        ("http://127.0.0.1", "--base-url=http://127.0.0.1"),
        ("http://127.0.0.1", "-b", "http://127.0.0.1"),
        ("http://127.0.0.1", "--hypothesis-max-examples=5"),
        ("http://127.0.0.1", "--stateful=links"),
        ("http://127.0.0.1", "--show-trace"),
        ("http://127.0.0.1", "--max-example=5"),
        # Longer than any file name the filesystem allows
        ("a" * 300,),
    ],
)
def test_run_output(cli, args, snapshot_cli):
    assert cli.run(*args) == snapshot_cli


def test_run_rejects_unknown_phase(cli, snapshot_cli):
    assert cli.run("http://127.0.0.1:1/openapi.json", "--phases=examples,foo") == snapshot_cli


def test_hooks_module_not_found(cli, snapshot_cli):
    assert cli.run("http://127.0.0.1:1", hooks="hook") == snapshot_cli
    assert os.getcwd() in sys.path


def test_hooks_with_inner_import_error(ctx, cli, snapshot_cli):
    module = ctx.write_pymodule("import something_else")
    assert cli.run("http://127.0.0.1:1", hooks=module) == snapshot_cli


def test_hooks_invalid(ctx, cli):
    module = ctx.write_pymodule("1 / 0")

    result = cli.run("http://127.0.0.1:1", hooks=module)

    assert result.exit_code == 2, result.stdout
    lines = result.stdout.strip().split("\n")
    assert lines[0] == "Unable to load Schemathesis hooks"
    assert lines[8] == "ZeroDivisionError: division by zero"


@pytest.mark.parametrize("command", ["run", "fuzz"])
@pytest.mark.parametrize(
    "config",
    [
        {},
        {"request-cert-key": "client.key"},
        # The key from the command line does not apply to a certificate set for a single operation
        {"operations": [{"include-name": "GET /api/success", "request-cert": "client.pem"}]},
    ],
    ids=["no-certificate", "only-key-in-config", "operation-certificate"],
)
def test_certificate_key_without_certificate(cli, tmp_path, command, config):
    result = cli.main(command, "http://127.0.0.1", f"--request-cert-key={tmp_path}", config=config)
    assert result.exit_code == 2, result.stdout
    assert result.stderr == (
        f"Usage: schemathesis {command} [OPTIONS] LOCATION\n"
        f"Try 'schemathesis {command} --help' for help.\n\n"
        "Error: The `--request-cert` option must be specified if `--request-cert-key` is used.\n"
    )


@pytest.mark.parametrize("header", ["Authorization", "authorization"])
def test_auth_and_authorization_header_are_disallowed(ctx, cli, header, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--auth=test:test", f"--header={header}:token123") == snapshot_cli


@pytest.mark.parametrize("workers", [1, 2])
def test_schema_not_available(cli, workers, snapshot_cli):
    assert cli.run("http://127.0.0.1:1/schema.yaml", f"--workers={workers}") == snapshot_cli


def test_workers_out_of_range_lists_compact_choices(cli, snapshot_cli):
    assert cli.run("http://127.0.0.1:1/schema.yaml", "--workers=999") == snapshot_cli


@pytest.mark.skipif(
    platform.python_implementation() == "PyPy",
    reason="PyPy's JSON decoder reports empty input as an unexpected NUL character",
)
@pytest.mark.snapshot_suffix(platform.python_implementation().lower())
def test_empty_schema_file(testdir, cli, snapshot_cli):
    filename = testdir.makefile(".json", schema="")
    assert cli.run(str(filename), "--url=http://127.0.0.1:1") == snapshot_cli


def _malformed_schema_file(tmp_path):
    path = tmp_path / "schema.json"
    path.write_text("{broken")
    return [str(path), "--url=http://127.0.0.1:1"]


def _unreachable_schema(tmp_path):
    return ["http://127.0.0.1:1/openapi.json"]


def _wait_for_unreachable_schema(tmp_path):
    return ["http://127.0.0.1:1/openapi.json", "--wait-for-schema=1"]


@pytest.mark.parametrize(
    ("command", "make_args"),
    [
        pytest.param("run", _malformed_schema_file, id="malformed-schema-run"),
        pytest.param("fuzz", _malformed_schema_file, id="malformed-schema-fuzz"),
        pytest.param("run", _unreachable_schema, id="unreachable-schema-run"),
        pytest.param("fuzz", _unreachable_schema, id="unreachable-schema-fuzz"),
        pytest.param("fuzz", _wait_for_unreachable_schema, id="wait-for-schema-timeout-fuzz"),
    ],
)
def test_fatal_error_exit_code(cli, tmp_path, command, make_args):
    result = cli.main(command, *make_args(tmp_path))
    assert result.exit_code == 2, result.stdout


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_config_file_error_exit_code(cli, command):
    result = cli.main("--config-file=unknown-file.toml", command, "http://127.0.0.1:1/openapi.json")
    assert result.exit_code == 2, result.stdout


@pytest.mark.parametrize(
    "args",
    [["run", "--max-examples=1"], ["fuzz", "--max-time=1"]],
    ids=["run", "fuzz"],
)
def test_piped_output_has_no_blank_line_runs_or_trailing_whitespace(ctx, cli, args):
    api = ctx.openapi.apps.success_and_failure()
    command, *options = args
    stdout = cli.main(command, api.schema_url, *options).stdout
    lines = [line.strip() for line in stdout.splitlines()]
    assert not any(not first and not second for first, second in zip(lines, lines[1:], strict=False)), stdout
    assert [line for line in stdout.splitlines() if line != line.rstrip()] == [], stdout


@pytest.mark.parametrize("args", [["run"], ["fuzz", "--max-time=1"]], ids=["run", "fuzz"])
def test_runtime_config_error_exit_code(ctx, cli, snapshot_cli, args):
    api = ctx.openapi.apps.success()
    command, *options = args
    result = cli.main(command, api.schema_url, *options, config={"checks": {"no_such_check": {"threshold": 1}}})
    assert result.exit_code == 2, result.stdout
    assert result == snapshot_cli


def test_force_color_nocolor(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--force-color", "--no-color") == snapshot_cli


def test_certificates(cli, app_runner, tmp_path):
    app = openapi_basic.success().server
    presented = {}

    @app.before_request
    def record_client_certificate():
        presented.setdefault(request.path, set()).add(ssl.PEM_cert_to_DER_cert(request.environ["SSL_CLIENT_CERT"]))

    server = app_runner.run_client_cert_flask_app(app, tmp_path)
    cli.run_and_assert(
        f"https://127.0.0.1:{server.port}/openapi.json",
        f"--request-cert={server.cert_path}",
        f"--tls-verify={server.ca_path}",
        config={"request-cert": "other.pem", "request-cert-key": "other.key"},
    )
    assert presented["/openapi.json"] == presented["/api/success"] == {server.cert_der}


@pytest.mark.parametrize("args", [["run"], ["fuzz", "--max-time=30"]], ids=["run", "fuzz"])
@pytest.mark.parametrize(
    ("options", "in_config"),
    [
        (["--request-cert={cert}", "--request-cert-key={key}"], False),
        (["--request-cert-key={key}", "--request-cert={cert}"], False),
        (["--request-cert-key={key}"], True),
    ],
    ids=["key-after-certificate", "key-before-certificate", "certificate-in-config"],
)
def test_certificate_with_separate_key(cli, app_runner, tmp_path, args, options, in_config):
    app = openapi_basic.success().server
    presented = {}

    @app.before_request
    def record_client_certificate():
        presented.setdefault(request.path, set()).add(ssl.PEM_cert_to_DER_cert(request.environ["SSL_CLIENT_CERT"]))

    server = app_runner.run_client_cert_flask_app(app, tmp_path)
    # Without the key, the certificate alone is unusable
    key, marker, chain = server.cert_path.read_text().partition("-----BEGIN CERTIFICATE-----")
    paths = {"cert": tmp_path / "separate.pem", "key": tmp_path / "separate.key"}
    paths["cert"].write_text(marker + chain)
    paths["key"].write_text(key)
    command, *rest = args
    result = cli.main(
        command,
        f"https://127.0.0.1:{server.port}/openapi.json",
        f"--tls-verify={server.ca_path}",
        *(option.format(**paths) for option in options),
        *rest,
        config={"request-cert": str(paths["cert"])} if in_config else {},
    )
    assert result.exit_code == 0, result.stdout
    assert presented["/openapi.json"] == presented["/api/success"] == {server.cert_der}


@pytest.mark.parametrize("args", [["run"], ["fuzz", "--max-time=1"]], ids=["run", "fuzz"])
def test_certificate_key_with_named_project_certificate(ctx, cli, tmp_path, args):
    api = ctx.openapi.apps.success()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.touch()
    key.touch()
    command, *rest = args
    result = cli.main(
        command,
        api.schema_url,
        f"--request-cert-key={key}",
        *rest,
        config={"project": [{"title": "Test", "request-cert": str(cert)}]},
    )
    assert result.exit_code == 0, result.stdout


def test_hypothesis_database_with_derandomize(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--generation-database=:memory:", "--generation-deterministic") == snapshot_cli


def collect_fuzzed_query_values(ctx, cli, *args):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})],
                }
            }
        }
    )
    received = []

    @app.route("/items")
    def items():
        received.append(request.args.get("id"))
        return jsonify({})

    cli.run_openapi_app(app, "--phases=fuzzing", "--max-examples=10", *args)
    return received


def test_explicit_seed_repeats_requests(ctx, cli):
    assert collect_fuzzed_query_values(ctx, cli, "--seed=1") == collect_fuzzed_query_values(ctx, cli, "--seed=1")


def collect_item_reads(ctx, cli, phase):
    item = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}
                                }
                            },
                        }
                    }
                }
            },
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "string"})],
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}},
                        }
                    },
                }
            },
        },
        components={"schemas": {"Item": item}},
    )
    items = [{"id": f"item-{index}"} for index in range(20)]
    shuffler = random.Random()
    received = []

    @app.route("/items")
    def list_items():
        shuffled = list(items)
        shuffler.shuffle(shuffled)
        return jsonify(shuffled)

    @app.route("/items/<id>")
    def get_item(id):
        received.append(id)
        return jsonify({"id": id})

    cli.run_openapi_app(app, f"--phases={phase}", "--max-examples=10", "--seed=1")
    return received


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
def test_explicit_seed_repeats_requests_when_a_collection_changes_order(ctx, cli, phase):
    assert collect_item_reads(ctx, cli, phase) == collect_item_reads(ctx, cli, phase)


def test_explicit_seed_takes_precedence_over_deterministic_mode(ctx, cli):
    assert collect_fuzzed_query_values(ctx, cli, "--seed=1", "--generation-deterministic") != (
        collect_fuzzed_query_values(ctx, cli, "--seed=2", "--generation-deterministic")
    )


def failing_items_app(ctx, received):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        value = int(request.args["id"])
        received.append(value)
        if value < 0:
            return jsonify({}), 500
        if value > 100:
            return jsonify({}), 418
        return jsonify({})

    return app


@pytest.mark.parametrize("shrink", [True, False], ids=["shrink", "no-shrink"])
def test_reported_failing_input(ctx, cli, shrink):
    received = []
    app = failing_items_app(ctx, received)
    args = () if shrink else ("--no-shrink",)
    result = cli.run_openapi_app(
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "--checks=not_a_server_error",
        "--max-examples=30",
        "--seed=1",
        *args,
    )
    # Without shrinking, the first failing input is reported and sent only once
    expected = [-1] if shrink else [value for value in received if value < 0]
    assert [int(value) for value in re.findall(r"/items\?id=(-?\d+)'", result.stdout)] == expected


def test_distinct_failures_shrink_separately(ctx, cli):
    app = failing_items_app(ctx, [])
    result = cli.run_openapi_app(
        app,
        "--phases=fuzzing",
        "--mode=positive",
        "--checks=not_a_server_error,status_code_conformance",
        "--max-examples=100",
        "--seed=1",
    )
    assert re.findall(r"/items\?id=(-?\d+)'", result.stdout) == ["101", "-1"]


@pytest.mark.parametrize("phase", ["fuzzing", "coverage"])
def test_reported_request_is_valid_if_invalid_ones_fail_the_same_way(ctx, cli, tmp_path, phase):
    schema = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    app = ctx.openapi.make_flask_app({"/items": {"post": {"requestBody": ctx.openapi.request_body(schema)}}})
    received = []

    @app.route("/items", methods=["POST"])
    def items():
        received.append(request.get_json(silent=True))
        # The first request is always valid, so the first failing one is invalid.
        return jsonify({}), 200 if len(received) == 1 else 500

    result = cli.run_openapi_app(
        app,
        f"--phases={phase}",
        "--checks=not_a_server_error",
        "--max-examples=10",
        "--seed=1",
        "--continue-on-failure",
    )
    assert not jsonschema_rs.is_valid(schema, received[1])
    (reported,) = re.findall(r"Test Case ID: (\w+)", result.stdout)
    (body,) = re.findall(r"-d '(.+)' http", result.stdout)
    assert jsonschema_rs.is_valid(schema, json.loads(body)), result.stdout
    (path,) = crash_cache_dir(tmp_path).glob("*/*_not_a_server_error_*.json")
    assert json.loads(path.read_text())["case_id"] == reported


def test_hypothesis_parameters(ctx, cli):
    api = ctx.openapi.apps.success()
    cli.run_and_assert(
        api.schema_url,
        "--generation-deterministic",
        "--max-examples=10",
        "--suppress-health-check=all",
        "--checks=not_a_server_error",
    )
    # `hypothesis.settings` validates the converted options, so a clean run proves the conversion.


@pytest.mark.usefixtures("hypothesis_ci_profile")
@pytest.mark.parametrize("args", [("--suppress-health-check=all",), ()], ids=["suppressed", "not-suppressed"])
def test_suppress_health_check_under_ci_profile(ctx, cli, snapshot_cli, args):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "array",
                            "minItems": 40,
                            "items": {
                                "type": "array",
                                "minItems": 20,
                                "items": {"type": "string", "pattern": "^[a-f]{20}$"},
                            },
                        }
                    ),
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        return jsonify({})

    assert (
        cli.run_openapi_app(app, "--max-examples=2", "--phases=fuzzing", "--checks=not_a_server_error", *args)
        == snapshot_cli
    )


@pytest.fixture
def settings_recorder(ctx):
    return ctx.write_pymodule(
        """
import hypothesis

@schemathesis.hook
def before_call(context, case, kwargs):
    current = hypothesis.settings.default
    checks = sorted(check.name for check in current.suppress_health_check)
    note(f"SETTINGS {current.derandomize} {current.print_blob} {checks}")
"""
    )


ALL_HEALTH_CHECKS = sorted(check.name for check in hypothesis.HealthCheck)


@pytest.mark.usefixtures("hypothesis_ci_profile")
@pytest.mark.parametrize("deterministic", [False, True])
@pytest.mark.parametrize(
    ("command", "factory", "suppressed"),
    [
        (("run", "--phases=fuzzing", "--max-examples=2"), openapi_basic.success, []),
        (("run", "--phases=stateful", "--max-examples=2"), stateful.stateful_users, ALL_HEALTH_CHECKS),
        (("fuzz", "--max-time=30"), openapi_basic.success, []),
    ],
    ids=["run-fuzzing", "run-stateful", "fuzz"],
)
def test_cli_ignores_hypothesis_ci_profile(ctx, cli, settings_recorder, command, factory, suppressed, deterministic):
    api = ctx.openapi.serve(factory())
    result = cli.main(
        command[0],
        api.schema_url,
        *command[1:],
        config={"generation": {"deterministic": deterministic}},
        hooks=settings_recorder,
    )
    assert {line for line in result.stdout.splitlines() if line.startswith("SETTINGS ")} == {
        f"SETTINGS {deterministic} False {suppressed}"
    }


@pytest.mark.skipif(platform.system() == "Windows", reason="Simpler to setup on Linux")
def test_cli_ignores_hypothesis_ci_profile_detected_from_environment(ctx, testdir, settings_recorder):
    api = ctx.openapi.apps.success()
    result = subprocess.run(
        [
            str(pathlib.Path(sys.executable).with_name("st")),
            "run",
            api.schema_url,
            "--phases=fuzzing",
            "--max-examples=2",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(testdir.tmpdir),
        env={**os.environ, "CI": "true", HOOKS_MODULE_ENV_VAR: settings_recorder, "PYTHONPATH": str(testdir.tmpdir)},
    )
    assert {line for line in result.stdout.splitlines() if line.startswith("SETTINGS ")} == {"SETTINGS False False []"}


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_cli_run_only_failure(ctx, cli, workers, snapshot_cli):
    api = ctx.openapi.apps.failure()
    assert cli.run(api.schema_url, f"--workers={workers}", "-c not_a_server_error") == snapshot_cli


def test_cli_binary_body(ctx, cli, hypothesis_max_examples):
    api = ctx.openapi.apps.upload_file()
    result = cli.run_and_assert(
        api.schema_url,
        "--suppress-health-check=filter_too_much",
        "--mode=positive",
        f"--max-examples={hypothesis_max_examples or 1}",
    )
    assert " HYPOTHESIS OUTPUT " not in result.stdout


def test_openapi_auth_skips_malformed_security_requirements(cli, ctx):
    api = ctx.openapi.apps.ignored_auth()
    schema_path = ctx.openapi.write_schema(
        {
            "/ignored_auth": {
                "get": {
                    "security": [
                        None,
                        {"ApiKeyAuth": []},
                    ],
                }
            }
        },
        components={
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "name": "X-API-Key",
                    "in": "header",
                }
            }
        },
    )

    result = cli.run(
        str(schema_path),
        f"--url={api.base_url}/api",
        "--max-examples=1",
        "--checks=not_a_server_error",
        config={"auth": {"openapi": {"ApiKeyAuth": {"api_key": "secret"}}}},
    )

    assert result.exit_code == ExitCode.OK, result.stdout
    # The coverage phase also sends one request without credentials.
    assert {request.headers.get("X-Api-Key") for request in api.requests} == {None, "secret"}


@pytest.mark.parametrize("workers", [1, 2])
def test_cli_run_output_empty(ctx, cli, workers):
    api = ctx.openapi.serve(openapi_basic.no_operations())
    result = cli.run_and_assert(api.schema_url, f"--workers={workers}", exit_code=ExitCode.INTERRUPTED)
    assert " HYPOTHESIS OUTPUT " not in result.stdout
    assert " SUMMARY " in result.stdout

    lines = result.stdout.strip().split("\n")
    assert "= The schema defines no API operations =" in lines[-1]


@pytest.mark.parametrize("version", ["2.0", "3.0.2"], ids=["swagger-2.0", "openapi-3.0"])
def test_schema_without_required_paths(ctx, cli, snapshot_cli, version):
    app = ctx.openapi.make_flask_app_from_schema(ctx.openapi.build_schema(None, version=version))
    assert cli.run_openapi_app(app) == snapshot_cli


@pytest.mark.parametrize(
    ("version", "paths"),
    [("2.0", []), ("3.0.2", 1), ("3.1.0", "a")],
    ids=["swagger-2.0-list", "openapi-3.0-integer", "openapi-3.1-string"],
)
def test_schema_with_non_mapping_paths(ctx, cli, snapshot_cli, version, paths):
    schema = ctx.openapi.build_schema({}, version=version)
    schema["paths"] = paths
    app = ctx.openapi.make_flask_app_from_schema(schema)
    assert cli.run_openapi_app(app) == snapshot_cli


def test_yaml_schema_file_without_version(cli, snapshot_cli, tmp_path):
    schema_path = tmp_path / "schema.yaml"
    schema_path.write_text("paths: {}\n")
    assert cli.run(str(schema_path), "--url=http://127.0.0.1:1") == snapshot_cli


def test_workers_beyond_operations_start_no_extra_threads(ctx, cli, app_runner, tmp_path):
    # Every started thread costs memory, so a huge `workers` value with a small API must not start them all.
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(ctx.openapi.build_schema({"/users": {"get": {}}})))
    url = f"http://127.0.0.1:{app_runner.run_resetting_server()}"
    local = threading.local()

    def run_counting_threads(workers):
        started = []

        def trace(frame, event, arg):
            if not getattr(local, "seen", False):
                local.seen = True
                started.append(threading.current_thread().name)

        threading.settrace(trace)
        try:
            result = cli.run(str(schema_path), f"--url={url}", "--phases=examples", config={"workers": workers})
        finally:
            threading.settrace(None)
        return result.exit_code, len(started)

    assert run_counting_threads(1000) == run_counting_threads(1)


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_cli_run_changed_base_url(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert cli.run(api.schema_url, "--url", api.base_url, "-c not_a_server_error") == snapshot_cli


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("/doesnt_exist", "Failed to load schema due to client error (HTTP 404 Not Found)"),
        ("/api/failure", "Failed to load schema due to server error (HTTP 500 Internal Server Error)"),
    ],
)
@pytest.mark.parametrize("workers", [1, 2])
def test_execute_missing_schema(ctx, cli, url, message, workers):
    api = ctx.openapi.apps.failure()
    result = cli.run_and_assert(f"{api.base_url}{url}", f"--workers={workers}", exit_code=2)
    assert message in result.stdout


def test_timeout_reclassified_as_error_on_flaky_replay(ctx, cli):
    # A timed-out request must be reported as a network error, never as a check failure.
    counter = [0]
    counter_lock = threading.Lock()

    app = ctx.openapi.make_flask_app({"/flaky": {"get": {}}})

    @app.route("/flaky")
    def flaky():
        with counter_lock:
            counter[0] += 1
            n = counter[0]
        if n % 2 == 1:
            time.sleep(0.2)
        return jsonify({"ok": True})

    result = cli.run_openapi_app(
        app,
        "--request-timeout=0.08",
        "--workers=1",
        "--phases=fuzzing",
    )
    assert " 1 failed" not in result.stdout, result.stdout
    assert "Network Error" in result.stdout, result.stdout


def test_timeout_that_does_not_repeat_next_to_check_failure(ctx, cli, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "limit", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )
    calls = count()

    # Accepts invalid `limit` values
    @app.route("/items")
    def items():
        if next(calls) == 0:
            time.sleep(1)
        return jsonify([])

    report = tmp_path / "junit.xml"
    result = cli.run_openapi_app(
        app,
        "--request-timeout=0.5",
        "--max-examples=10",
        "--phases=fuzzing",
        "--generation-deterministic",
        "-H",
        "Authorization: Bearer SECRET-TOKEN",
        f"--report-junit-path={report}",
    )
    assert "Read timed out after 0.5 seconds" in result.stdout
    assert "Schema-violating request accepted" in result.stdout
    assert "1 failure, 1 error in" in result.stdout
    assert "SECRET-TOKEN" not in result.stdout + report.read_text()


def test_fuzzing_stopped_while_replaying_failures_is_not_an_error(ctx, cli, snapshot_cli):
    # The default example count and this seed stop fuzzing on repeating responses while Hypothesis replays its failures.
    app = ctx.openapi.make_flask_app(
        {
            "/orders": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["item", "quantity"],
                                    "properties": {
                                        "item": {"type": "string", "minLength": 1},
                                        "quantity": {"type": "integer", "minimum": 1, "maximum": 100},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}, "400": {"description": "Invalid"}},
                }
            }
        }
    )

    @app.route("/orders", methods=["POST"])
    def orders():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({}), 400
        return jsonify({"item": body["item"], "quantity": int(body["quantity"])}), 201

    assert cli.run_openapi_app(app, "--seed=1", "--phases=fuzzing") == snapshot_cli


@pytest.mark.parametrize("workers", [1, 2])
def test_connection_timeout(ctx, cli, workers):
    # Timeout on a slow endpoint surfaces as a Network Error and fails the run.
    api = ctx.openapi.apps.slow()

    @schemathesis.check
    def noop(ctx, response, case):
        pass

    result = cli.run(
        api.schema_url,
        "--request-timeout=0.05",
        f"--workers={workers}",
        "--phases=fuzzing",
        "--checks=noop",
    )
    assert result.exit_code == 1, result.stdout
    assert "Network Error" in result.stdout, result.stdout
    assert "GET /api/slow" in result.stdout, result.stdout
    assert "Read timed out" in result.stdout, result.stdout


# Only the first request stalls, and only past the default timeout, so a missing timeout fails instead of hanging.
def test_default_request_timeout(ctx, cli):
    app = ctx.openapi.make_flask_app({"/stall": {"get": {}}})
    release = threading.Event()
    calls = count()

    @app.route("/stall")
    def stall():
        if next(calls) == 0:
            release.wait(15)
        return jsonify({})

    try:
        result = cli.run_openapi_app(app, "--max-examples=1", "--phases=fuzzing", "--checks=not_a_server_error")
    finally:
        release.set()
    assert "Read timed out after 10 seconds" in result.stdout, result.stdout


def test_stateful_timeout_skips_the_step(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(linked_users())
    release = threading.Event()
    calls = count()
    handlers.register_linked_users_create(app)

    # Too few timeouts to flag the operation as unresponsive
    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        if next(calls) < 3:
            release.wait()
        return jsonify({"id": user_id})

    try:
        result = cli.run_openapi_app(
            app,
            "--max-examples=1",
            "--generation-deterministic",
            "--phases=stateful",
            "--checks=not_a_server_error",
            config={"operations": [{"include-name": "GET /users/{userId}", "request-timeout": 0.5}]},
        )
    finally:
        release.set()
    assert result == snapshot_cli
    errored = int(re.search(r", (\d+) errored", result.stdout).group(1))
    # A loaded machine may also time out requests that were not held.
    assert errored >= 3, result.stdout


@pytest.mark.snapshot(replace_test_cases=False)
def test_fuzzing_timeout_outlasting_time_budget(ctx, cli, snapshot_cli, run_clock):
    # The first request times out on its own; the second one is still waiting when `--max-time` runs out.
    app = ctx.openapi.make_flask_app(
        {
            "/first": {"get": {}},
            "/second": {"get": {}},
        }
    )
    release = threading.Event()

    @app.route("/first")
    def first():
        run_clock.advance(3)
        release.wait()
        return jsonify({})

    @app.route("/second")
    def second():
        release.wait()
        return jsonify({})

    try:
        result = cli.run_openapi_app(
            app,
            "--max-time=5",
            "--request-timeout=3",
            "--phases=fuzzing",
            "--checks=not_a_server_error",
        )
    finally:
        release.set()
    assert result == snapshot_cli


def _stall_before_headers(release):
    release.wait()
    return jsonify({})


def _stall_mid_body(release):
    def body():
        yield b"{"
        release.wait()
        yield b"}"

    return Response(body(), content_type="application/json")


@pytest.mark.parametrize("stall", [_stall_before_headers, _stall_mid_body], ids=["before-headers", "mid-body"])
def test_max_time_cuts_hanging_request(ctx, cli, snapshot_cli, stall, run_clock):
    app = ctx.openapi.make_flask_app(
        {
            "/a/hanging": {"get": {}},
            **{
                f"/b/fast{index}": {
                    "get": {
                        "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"}, required=None)],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
                for index in range(3)
            },
        }
    )
    release = threading.Event()

    @app.route("/a/hanging")
    def hanging():
        return stall(release)

    @app.route("/b/fast<int:index>")
    def fast(index):
        return jsonify({})

    started = time.monotonic()
    try:
        result = cli.run_openapi_app(
            app,
            "--max-time=2",
            "--request-timeout=30",
            "--phases=fuzzing",
            "--checks=not_a_server_error",
        )
    finally:
        release.set()
    assert time.monotonic() - started < 15
    assert result == snapshot_cli


def test_max_time_cuts_hanging_request_in_coverage_phase(ctx, cli, snapshot_cli, run_clock):
    app = ctx.openapi.make_flask_app({"/hanging": {"get": {}}})
    release = threading.Event()
    received = []

    @app.route("/hanging")
    def hanging():
        received.append(request.path)
        release.wait()
        return jsonify({})

    try:
        result = cli.run_openapi_app(
            app,
            "--max-time=2",
            "--request-timeout=30",
            "--request-retries=1",
            "--phases=coverage",
            "--checks=not_a_server_error",
        )
    finally:
        release.set()
    assert received == ["/hanging"]
    assert result == snapshot_cli


@pytest.mark.parametrize(
    "command",
    [("run", "--phases=examples"), ("run", "--phases=fuzzing"), ("run", "--phases=stateful"), ("fuzz",)],
    ids=["examples", "fuzzing", "stateful", "fuzz"],
)
def test_max_time_cuts_hanging_external_example(ctx, cli, snapshot_cli, app_runner, command, run_clock):
    release = threading.Event()
    received = []
    examples_app = Flask("examples")

    @examples_app.route("/<name>")
    def example(name):
        received.append(name)
        release.wait(timeout=5)
        run_clock.advance_to(2)
        return "42"

    examples_url = app_runner.openapi_url(examples_app, path="")
    paths = linked_users()
    examples = {name: {"externalValue": f"{examples_url}/{name}"} for name in ("first", "second")}
    paths["/users"]["post"]["requestBody"] = {
        "content": {"application/json": {"schema": {"type": "integer"}, "examples": examples}}
    }
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/users", methods=["POST"])
    def create_user():
        return jsonify({"id": 1}), 201

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        return jsonify({"id": user_id})

    subcommand, *args = command
    url = ctx.openapi.serve(app).schema_url
    try:
        result = cli.main(subcommand, url, *args, "--max-time=2", "--checks=not_a_server_error")
    finally:
        release.set()
    assert received == ["first"]
    assert result == snapshot_cli


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=coverage"),
        ("run", "--phases=fuzzing", "--max-examples=2"),
        ("run", "--phases=stateful", "--max-examples=2"),
        ("fuzz",),
    ],
    ids=["coverage", "fuzzing", "stateful", "fuzz"],
)
def test_max_time_cuts_wait_for_rate_limit(ctx, cli, snapshot_cli, command, run_clock):
    app = ctx.openapi.make_flask_app(linked_users())
    received = []

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=1):
        received.append(request.path)
        # The wait for the next request lasts as long as the time left on this clock.
        run_clock.advance_to(1.9)
        return jsonify({"id": 1}), 201

    subcommand, *args = command
    url = ctx.openapi.serve(app).schema_url
    result = cli.main(subcommand, url, *args, "--max-time=2", "--rate-limit=1/m", "--checks=not_a_server_error")
    assert len(received) == 1
    assert result == snapshot_cli


# `st fuzz` sends one scenario even without time left, but its requests must not wait for the rate limit.
def test_rate_limit_adds_no_wait_after_max_time(ctx, cli, snapshot_cli, run_clock):
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"security": [{"Basic": []}]}}},
        components={"securitySchemes": {"Basic": {"type": "http", "scheme": "basic"}}},
    )
    received = []

    @app.before_request
    def spend_time_on_probe():
        if request.headers.get(HEADER_NAME) is not None:
            run_clock.advance_to(2)

    @app.route("/items")
    def items():
        received.append(request.path)
        return jsonify({})

    url = ctx.openapi.serve(app).schema_url
    result = cli.main("fuzz", url, "--max-time=2", "--rate-limit=1/m", "--auth=user:password", "--checks=ignored_auth")
    assert received == ["/items"]
    assert result == snapshot_cli


def test_max_time_cuts_wait_before_request_retry(cli, snapshot_cli, raw_http_server, run_clock):
    url = raw_http_server(lambda connection: None)
    # The first wait lasts 1 second and the second one 2 seconds.
    assert (
        cli.run(url, "--max-time=2", "--request-retries=2", "--phases=fuzzing", "--checks=not_a_server_error")
        == snapshot_cli
    )
    assert run_clock.elapsed == pytest.approx(2)


def test_max_time_does_not_count_the_request_it_cuts_in_stateful_phase(ctx, cli, run_clock):
    app = ctx.openapi.make_flask_app(linked_users())
    release = threading.Event()
    answered = []
    cut = []
    is_cut_recorded = threading.Event()

    @app.route("/users", methods=["POST"])
    def create_user():
        answered.append("POST /users")
        # Leaves two seconds of the limit for the hanging request.
        run_clock.advance_to(28)
        return jsonify({"id": 1}), 201

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        cut.append(f"GET /users/{user_id}")
        is_cut_recorded.set()
        release.wait()
        return jsonify({"id": user_id})

    try:
        result = cli.run_openapi_app(
            app, "--max-time=30", "--request-timeout=30", "--phases=stateful", "--checks=not_a_server_error"
        )
    finally:
        release.set()
    assert is_cut_recorded.wait(timeout=30)
    assert cut == ["GET /users/1"]
    assert f"  {len(answered)} generated, {len(answered)} passed" in result.stdout


def test_max_time_reports_unreached_operations(ctx, cli, snapshot_cli, run_clock):
    operation = {
        "get": {
            "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"}, required=None)],
            "responses": {"200": {"description": "OK"}},
        }
    }
    app = ctx.openapi.make_flask_app(
        {
            "/a/fast": operation,
            "/b/hanging": {"get": {}},
            "/c/fast0": operation,
            "/c/fast1": operation,
            "/d/broken": {"get": {"parameters": [{"$ref": "#/components/parameters/Unknown"}]}},
        }
    )
    release = threading.Event()

    @app.route("/a/fast")
    @app.route("/c/fast<int:index>")
    def fast(index=None):
        # Leaves two seconds of the limit for the hanging request.
        run_clock.advance_to(28)
        return jsonify({})

    @app.route("/b/hanging")
    def hanging():
        release.wait()
        return jsonify({})

    try:
        result = cli.run_openapi_app(
            app, "--max-time=30", "--phases=fuzzing", "--checks=not_a_server_error", "--workers=1"
        )
    finally:
        release.set()
    assert result == snapshot_cli


@pytest.fixture
def raw_http_server(ctx):
    # Serves the schema, then responds to every other request with `reply`, for responses no framework would send.
    schema = json.dumps(ctx.openapi.build_schema(SUCCESS_PATHS)).encode()
    listeners = []

    def handle(connection, reply):
        with connection:
            request_line = connection.recv(65536).split(b"\r\n", 1)[0]
            if b" /openapi.json " in request_line:
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(schema)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + schema
                )
            else:
                reply(connection)

    def start(reply):
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)
        accept_connections(
            listener,
            lambda connection: threading.Thread(target=handle, args=(connection, reply), daemon=True).start(),
        )
        return f"http://127.0.0.1:{listener.getsockname()[1]}/openapi.json"

    yield start
    for listener in listeners:
        listener.close()


SUCCESS_PATHS = {"/api/success": {"get": {"responses": {"200": {"description": "OK"}}}}}


# The timeout must cover a busy server getting the headers out; a late header times out differently.
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_read_content_timeout(cli, raw_http_server, snapshot_cli):
    release = threading.Event()

    def stall_mid_body(connection):
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\n{")
        release.wait()

    try:
        result = cli.run(
            raw_http_server(stall_mid_body), "--request-timeout=0.5", "--max-examples=1", "--phases=fuzzing"
        )
    finally:
        release.set()
    assert result == snapshot_cli


@pytest.mark.parametrize("workers", [1, 2])
def test_unsatisfiable_parameters(ctx, cli, workers, snapshot_cli):
    # Contradictory parameter definitions get a clearer error than Hypothesis's own.
    api = ctx.openapi.apps.unsatisfiable()
    assert cli.run(api.schema_url, "--mode=positive", f"--workers={workers}") == snapshot_cli


def test_invalid_operation(ctx, cli, snapshot_cli):
    # The `id` parameter declares `type: int`, a typo for `integer`.
    api = ctx.openapi.apps.invalid()
    assert cli.run(api.schema_url, "--phases=fuzzing", "--mode=positive") == snapshot_cli


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
def test_schema_errors(cli, ctx, snapshot_cli, version):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/invalid-type": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter(
                            "header",
                            "h",
                            {
                                "$ref": "#/components/schemas/S",
                                "type": "invalid",
                            },
                            required=None,
                        ),
                    ],
                    "responses": {"default": {"description": "Ok"}},
                }
            },
            "/ref-to-non-schema": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"$ref": "#/info/title"}, required=None)],
                    "responses": {"default": {"description": "Ok"}},
                }
            },
            "/unsatisfiable-ref": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "$ref": "#/components/schemas/ObjectType",
                        }
                    ),
                    "responses": {"default": {"description": "Ok"}},
                }
            },
            "/unsatisfiable-query": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter("query", "id", {"type": "integer", "minimum": 100, "maximum": 10})
                    ],
                    "responses": {"default": {"description": "Ok"}},
                }
            },
            "/unsatisfiable-array-items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "array",
                            "minItems": 1,
                            # Each `oneOf` branch contradicts the sibling `minimum`, so no item can be generated.
                            "items": {
                                "type": "integer",
                                "minimum": 10,
                                "oneOf": [{"maximum": 1}, {"maximum": 2}, {"maximum": 3}],
                            },
                        }
                    ),
                    "responses": {"default": {"description": "Ok"}},
                }
            },
        },
        # Open API 3.0 ignores keywords next to `$ref`, so only 3.1 reads the invalid `type`.
        version=version,
        components={
            "schemas": {
                "S": {"maxProperties": 5},
                "IntegerType": {"type": "integer", "minimum": 100, "maximum": 1000},
                "StringType": {"type": "string", "pattern": "^[A-Z]{3,10}$"},
                "ObjectType": {
                    "type": "object",
                    "properties": {
                        "nested": {"$ref": "#/components/schemas/NestedSchema"},
                        "another": {
                            "allOf": [
                                {"$ref": "#/components/schemas/IntegerType"},
                                {"$ref": "#/components/schemas/StringType"},
                            ]
                        },
                    },
                    "required": ["nested", "another"],
                },
                "NestedSchema": {"type": "array", "items": {"type": "boolean"}, "minItems": 5},
            }
        },
    )
    assert (
        cli.run(
            str(schema_path), f"--url={api.base_url}/api", "--phases=fuzzing", "--mode=positive", "--max-examples=10"
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_status_code_conformance(ctx, cli, workers, snapshot_cli):
    api = ctx.openapi.apps.teapot()
    assert cli.run(api.schema_url, "-c", "status_code_conformance", f"--workers={workers}") == snapshot_cli


def test_headers_conformance_valid(ctx, cli):
    api = ctx.openapi.apps.headers()
    result = cli.run_and_assert(api.schema_url, "-c", "response_headers_conformance", "-H", "X-Custom-Header: 42")

    lines = result.stdout.split("\n")
    assert "1. Received a response with missing headers: X-Custom-Header" not in lines


def test_continue_on_failure(ctx, cli):
    api = ctx.openapi.apps.multiple_failures()

    def generated(*flags):
        result = cli.run_and_assert(api.schema_url, "--seed=1", *flags, exit_code=ExitCode.TESTS_FAILED)
        return int(re.search(r"(\d+) generated", result.stdout).group(1))

    assert generated("--continue-on-failure") > generated()


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_multiple_failures_different_check(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.multiple_failures()
    assert (
        cli.run(
            api.schema_url,
            "-c",
            "status_code_conformance",
            "-c",
            "not_a_server_error",
            "--mode=positive",
            "--generation-deterministic",
        )
        == snapshot_cli
    )


def recorded_urls(tmp_path):
    # Replay sends requests to these URLs, so credentials are dropped rather than masked with a placeholder.
    [manifest] = crash_cache_dir(tmp_path).glob("*/manifest.json")
    data = json.loads(manifest.read_text())
    return {"schema_location": data["schema_location"], "base_url": data["base_url"]}


@pytest.mark.parametrize("workers", [1, 2])
def test_connection_error(ctx, cli, tmp_path, workers, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(api.schema_url, "--url=http://user:secret@127.0.0.1:1/api", f"--workers={workers}", "--mode=positive")
        == snapshot_cli
    )
    assert recorded_urls(tmp_path) == {"schema_location": api.schema_url, "base_url": "http://127.0.0.1:1/api"}


# A listener with a full accept queue drops new connection attempts, so they time out instead of being refused.
@pytest.mark.skipif(platform.system() == "Darwin", reason="A full accept queue still takes new connections on macOS")
def test_server_that_times_out_connections(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "api_key", {"type": "string"})],
                }
            }
        }
    )
    with socket.create_server(("127.0.0.1", 0), backlog=0) as server:
        port = server.getsockname()[1]
        pending = []
        # The OS decides how many connections the queue holds, so fill it until an attempt gets no response.
        for _ in range(100):
            connection = socket.socket()
            connection.settimeout(0.1)
            pending.append(connection)
            try:
                connection.connect(("127.0.0.1", port))
            except OSError:
                break
        try:
            lines = cli.run_openapi_app(
                app,
                f"--url=http://127.0.0.1:{port}",
                "--phases=fuzzing",
                "-n",
                "1",
                "--request-timeout=0.2",
                config={"parameters": {"api_key": "s3cr3t"}},
            ).stdout.splitlines()
        finally:
            for connection in pending:
                connection.close()
    assert [line.strip() for line in lines if "API capabilities" in line or "✘" in line] == [
        "⚠️  API capabilities: unknown, server unreachable"
    ]
    # The error masks the same query values as the command reproducing it
    assert lines[lines.index("Network Error") : lines.index("Need more help?")] == [
        "Network Error",
        "",
        "Connection failed",
        "",
        "    Max retries exceeded with url: /items?api_key=%5BFiltered%5D",
        "",
        "Reproduce with:",
        "",
        f"    curl -X GET 'http://127.0.0.1:{port}/items?api_key=%5BFiltered%5D'",
        "",
    ]


@pytest.mark.snapshot(replace_test_cases=False)
def test_connection_error_cases_are_not_reported_as_skipped(ctx, cli, app_runner, snapshot_cli):
    api = ctx.openapi.apps.success()
    url = f"http://127.0.0.1:{app_runner.run_resetting_server()}/api"
    assert cli.run(api.schema_url, f"--url={url}", "--phases=fuzzing", "-n", "5") == snapshot_cli


@pytest.mark.snapshot(replace_test_cases=False, replace_traceback=True)
def test_crashed_check_cases_are_reported_as_errored(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        """
@schemathesis.check
def broken_check(ctx, response, case):
    raise ZeroDivisionError("boom")
"""
    )
    assert (
        cli.run(
            api.schema_url,
            "--max-examples=5",
            "--phases=fuzzing",
            "--checks=broken_check",
            hooks=module,
        )
        == snapshot_cli
    )


EXIT_IN_CHECK = """
import sys

@schemathesis.check
def leaving(ctx, response, case):
    if case.path == "/api/success":
        sys.exit("license expired")
"""
EXIT_IN_FORMAT = """
import sys
from hypothesis import strategies as st

schemathesis.openapi.format("leaving", st.just("").map(lambda value: sys.exit("license expired")))
"""
# Errors in generated data do not stop fuzzing, so the check ends the run once the exit happened.
EXIT_IN_FORMAT_THEN_FAILURE = """
import sys
from hypothesis import strategies as st

EXITS = []

def leave(value):
    EXITS.append(value)
    sys.exit("license expired")

schemathesis.openapi.format("leaving", st.just("").map(leave))

@schemathesis.check
def fails_after_exit(ctx, response, case):
    assert not EXITS or case.path != "/api/next"
"""
EXIT_IN_SERIALIZER = """
import sys

@schemathesis.serializer("text/plain")
def leaving(ctx, value):
    sys.exit("license expired")
"""


# An exit that ends only the worker thread leaves the rest of its operations untested, and the run passes.
@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=fuzzing", "--max-examples=3", "--workers=1"),
        ("run", "--phases=fuzzing", "--max-examples=3", "--workers=3"),
        ("fuzz", "--max-time=30", "--max-failures=5", "--continue-on-failure"),
    ],
    ids=["run", "run-workers", "fuzz"],
)
@pytest.mark.parametrize("hooks", [EXIT_IN_CHECK, EXIT_IN_FORMAT], ids=["check", "format"])
def test_exit_in_user_code_is_an_error_of_the_operation(ctx, cli, app_runner, hooks, command):
    app = ctx.openapi.make_flask_app(
        {
            "/api/success": {
                "get": {"parameters": [ctx.openapi.parameter("query", "q", {"type": "string", "format": "leaving"})]}
            },
            "/api/failure": {"get": {}},
        }
    )
    app.add_url_rule("/api/success", "success", lambda: {})
    app.add_url_rule("/api/failure", "failure", lambda: ({}, 500))
    result = cli.main(
        command[0],
        app_runner.openapi_url(app),
        *command[1:],
        "--checks=all",
        "--mode=positive",
        hooks=ctx.write_pymodule(hooks),
    )
    assert (
        result.exit_code,
        "SystemExit: license expired" in result.stdout,
        "UnexpectedExit" in result.stdout,
        "Errored: 1" in result.stdout,
        "Server error: 1" in result.stdout,
    ) == (1, True, False, True, True), result.stdout


@pytest.mark.parametrize(
    ("command", "hooks", "expected"),
    [
        (("run", "--phases=stateful", "--max-examples=10"), EXIT_IN_FORMAT, "Runtime Error: 1"),
        (("fuzz", "--max-time=30"), EXIT_IN_FORMAT_THEN_FAILURE, " POST /api/success "),
        (("fuzz", "--max-time=30"), EXIT_IN_SERIALIZER, "Runtime Error: 1"),
        (("fuzz", "--max-time=30"), EXIT_IN_CHECK, "Errored: 1"),
    ],
    ids=["stateful-format", "fuzz-format", "fuzz-serializer", "fuzz-check"],
)
def test_exit_in_user_code_fails_the_run(ctx, cli, app_runner, command, hooks, expected):
    app = ctx.openapi.make_flask_app(
        {
            "/api/success": {
                "post": {
                    "parameters": [
                        ctx.openapi.parameter("query", "q", {"type": "string", "format": "leaving"}, required=False)
                    ],
                    "requestBody": {"required": True, "content": {"text/plain": {"schema": {"type": "string"}}}},
                    "responses": {"200": {"description": "OK", "links": {"Next": {"operationId": "next"}}}},
                }
            },
            "/api/next": {"get": {"operationId": "next"}},
        }
    )
    app.add_url_rule("/api/success", "success", lambda: {}, methods=["POST"])
    app.add_url_rule("/api/next", "next", lambda: {})
    result = cli.main(
        command[0],
        app_runner.openapi_url(app),
        *command[1:],
        "--checks=all",
        "--mode=positive",
        hooks=ctx.write_pymodule(hooks),
    )
    assert (result.exit_code, "SystemExit: license expired" in result.stdout, expected in result.stdout) == (
        1,
        True,
        True,
    ), result.stdout


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_chunked_encoding_error(cli, raw_http_server, snapshot_cli):
    def empty_chunk_length(connection):
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n\r\n"
        )

    assert cli.run(raw_http_server(empty_chunk_length), "--phases=fuzzing") == snapshot_cli


@pytest.mark.skipif(
    platform.system() == "Windows", reason="conn.close() on Windows does not raise ConnectionError on the client side"
)
def test_remote_disconnected_error(cli, snapshot_cli):
    listener = socket.create_server(("127.0.0.1", 0))

    def close_without_response(connection):
        with connection:
            connection.recv(65536)

    accept_connections(listener, close_without_response)
    with listener:
        assert cli.run(f"http://127.0.0.1:{listener.getsockname()[1]}/openapi.json") == snapshot_cli


@pytest.mark.skipif(
    platform.system() == "Windows", reason="conn.close() on Windows does not raise ConnectionError on the client side"
)
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_remote_disconnected_error_with_empty_header(cli, raw_http_server, snapshot_cli):
    # An empty header value on a request the server drops must still render in the error report.
    def close_without_response(connection):
        pass

    assert cli.run(raw_http_server(close_without_response), config={"headers": {"X-Empty": ""}}) == snapshot_cli


@pytest.mark.skipif(
    platform.system() == "Windows", reason="conn.close() on Windows does not raise ConnectionError on the client side"
)
@pytest.mark.snapshot(replace_reproduce_with=True)
def test_dropped_connection_is_reported_beside_a_later_failure(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/unstable": {"get": {"responses": {"200": {"description": "OK"}}}}})
    calls = count()

    @app.route("/unstable")
    def unstable():
        if next(calls) == 0:
            request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)
        return jsonify({}), 500

    assert (
        cli.run_openapi_app(app, "--phases=fuzzing", "--mode=positive", "--checks=not_a_server_error") == snapshot_cli
    )


def test_server_error_closing_keep_alive_connection_is_not_a_network_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.crash_closes_connection()
    assert (
        cli.run(api.schema_url, "--phases=fuzzing", "--continue-on-failure", "--mode=positive", "--max-examples=5")
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Linux specific error")
def test_proxy_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # The schema is read from a file, so the proxy fails only on API calls.
    with refusing_url() as proxy:
        assert cli.run(str(ctx.makefile(api.spec)), f"--url={api.base_url}", f"--proxy={proxy}") == snapshot_cli


def test_proxy_from_environment(ctx, cli):
    api = ctx.openapi.apps.success()
    # The base URL has no server, so only requests that go through the proxy arrive.
    cli.run_and_assert(
        str(ctx.makefile(api.spec)),
        "--url=http://api.invalid",
        "--max-examples=1",
        env={"http_proxy": api.base_url, "no_proxy": ""},
    )
    assert "/api/success" in {request.path for request in api.requests}


@pytest.mark.parametrize("variable", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
def test_ca_bundle_from_environment(cli, app_runner, tmp_path, variable):
    server = app_runner.run_client_cert_flask_app(openapi_basic.success().server, tmp_path)
    cli.run_and_assert(
        f"https://127.0.0.1:{server.port}/openapi.json",
        f"--request-cert={server.cert_path}",
        "--max-examples=1",
        env={variable: str(server.ca_path)},
    )


@pytest.fixture
def digits_format(ctx):
    return ctx.write_pymodule(
        """
    import string
    from hypothesis import strategies as st

    schemathesis.openapi.format(
        "digits",
        st.text(
            min_size=1,
            alphabet=st.characters(
                whitelist_characters=string.digits,
                whitelist_categories=()
            )
        )
    )
    """
    )


def test_hooks_valid(ctx, cli, digits_format):
    api = ctx.openapi.apps.custom_format()
    result = cli.run(
        "--suppress-health-check=filter_too_much",
        "--phases=fuzzing",
        "--mode=positive",
        api.schema_url,
        hooks=digits_format,
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    test_cases = [request for request in api.requests if request.path == "/api/custom_format" and "id" in request.query]
    assert test_cases
    # The custom string format produces digits.
    assert all(request.query["id"].isdigit() for request in test_cases)


@pytest.fixture
def conditional_check(ctx):
    return ctx.write_pymodule("""
@schemathesis.check
def conditional_check(ctx, response, case):
    # skip this check
    return True
""")


def test_conditional_checks(ctx, cli, hypothesis_max_examples, conditional_check):
    api = ctx.openapi.apps.success()
    result = cli.run(
        "-c",
        "conditional_check",
        api.schema_url,
        f"--max-examples={hypothesis_max_examples or 1}",
        hooks=conditional_check,
    )

    assert result.exit_code == ExitCode.OK


@pytest.fixture(
    params=[
        'AssertionError("Custom check failed!")',
        "AssertionError",
    ]
)
def new_check(ctx, request):
    exception = request.param
    return ctx.write_pymodule(
        f"""
@schemathesis.check
def new_check(ctx, response, result):
    raise {exception}
"""
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_register_check(ctx, new_check, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run("-c", "new_check", "--mode=positive", api.schema_url, hooks=new_check) == snapshot_cli


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.filterwarnings("ignore:Exception in thread")
def test_keyboard_interrupt(ctx, cli, workers, snapshot_cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(INTERRUPT_ON_SECOND_RESPONSE)
    result = cli.run(api.schema_url, f"--workers={workers}", "--mode=positive", hooks=module)
    if workers == 1:
        assert result == snapshot_cli
    else:
        assert "skipped" in result.stdout


@pytest.mark.filterwarnings("ignore:Exception in thread")
def test_keyboard_interrupt_threaded(ctx, cli, snapshot_cli):
    # The hook runs on the worker threads, so the interrupt starts there rather than in the main thread.
    api = ctx.openapi.apps.success_and_failure()
    module = ctx.write_pymodule(INTERRUPT_ON_ADD_EXAMPLES)
    assert cli.run(api.schema_url, "--workers=2", "--generation-deterministic", hooks=module) == snapshot_cli


def test_keyboard_interrupt_during_schema_loading(ctx, cli, tmp_path, snapshot_cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(INTERRUPT_ON_SCHEMA_LOAD)
    report_path = tmp_path / "report.json"
    assert cli.run(api.schema_url, f"--report-json-path={report_path}", hooks=module) == snapshot_cli
    report = json.loads(report_path.read_text())
    assert (report["exit_code"], report["complete"], report["stop_reason"]) == (130, False, "interrupted")


INTERRUPT_ON_SCHEMA_LOAD = """
@schemathesis.hook
def before_load_schema(context, raw_schema):
    raise KeyboardInterrupt
"""

INTERRUPT_ON_ADD_EXAMPLES = """
@schemathesis.hook
def before_add_examples(context, examples):
    raise KeyboardInterrupt
"""


INTERRUPT_ON_SECOND_RESPONSE = """
calls = 0

@schemathesis.hook
def after_call(context, case, response):
    global calls
    calls += 1
    if calls > 1:
        raise KeyboardInterrupt
"""


@pytest.mark.parametrize(
    ("command", "status", "args", "failures"),
    [
        ("run", 200, ["--phases=fuzzing", "--max-examples=10"], 0),
        ("run", 500, ["--phases=fuzzing", "--max-examples=10", "--continue-on-failure"], 1),
        ("fuzz", 200, ["--max-time=10"], 0),
    ],
    ids=["run", "run-after-failure", "fuzz"],
)
def test_keyboard_interrupt_exit_code(ctx, cli, app_runner, tmp_path, command, status, args, failures):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "id", {"type": "integer"})],
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({}), status

    module = ctx.write_pymodule(INTERRUPT_ON_SECOND_RESPONSE)
    report_path = tmp_path / "report.json"
    result = cli.main(
        command,
        app_runner.openapi_url(app),
        "--checks=not_a_server_error",
        f"--report-json-path={report_path}",
        *args,
        hooks=module,
    )
    report = json.loads(report_path.read_text())
    assert (result.exit_code, report["exit_code"], report["stop_reason"], len(report["failures"])) == (
        130,
        130,
        "interrupted",
        failures,
    ), result.stdout


def test_keyboard_interrupt_exit_code_during_hooks_loading(ctx, cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule("raise KeyboardInterrupt")
    assert cli.run(api.schema_url, hooks=module).exit_code == 130


def _raise_keyboard_interrupt():
    raise KeyboardInterrupt


def _press_ctrl_c_twice():
    signal.raise_signal(signal.SIGINT)
    signal.raise_signal(signal.SIGINT)


@pytest.mark.parametrize("interrupt", [_raise_keyboard_interrupt, _press_ctrl_c_twice], ids=["raise", "ctrl-c-twice"])
def test_keyboard_interrupt_in_custom_handler_during_stateful(ctx, cli, snapshot_cli, interrupt):
    @schemathesis.cli.handler()
    class Interrupter(schemathesis.cli.EventHandler):
        def handle_event(self, context, event) -> None:
            if isinstance(event, events.ScenarioStarted) and event.phase == PhaseName.STATEFUL_TESTING:
                interrupt()

    api = ctx.openapi.apps.users_crud()
    assert cli.run(api.schema_url, "--phases=stateful", "--max-examples=1") == snapshot_cli
    assert [thread.name for thread in threading.enumerate() if thread.name == "schemathesis_stateful_tests"] == []


# Ctrl-C lands while the stateful phase waits for a response.
def test_keyboard_interrupt_while_stateful_phase_waits_for_a_response(ctx, cli):
    app = ctx.openapi.make_flask_app(linked_users())
    interrupted = []

    @app.route("/users", methods=["POST"])
    def create_user():
        if not interrupted:
            interrupted.append(True)
            _thread.interrupt_main()
        return jsonify({"id": 1}), 201

    @app.route("/users/<user_id>")
    def get_user(user_id):
        return jsonify({"id": 1})

    # Under a time limit the phase repeats, so the run is still going whenever Ctrl-C reaches the main thread.
    result = cli.run_openapi_app(app, "--phases=stateful", "--max-examples=1", "--max-time=30")
    assert result.exit_code == 130, result.stdout
    assert re.fullmatch(r"=+ Interrupted after \d+\.\d{2}s =+", result.stdout.strip().splitlines()[-1])
    assert [thread.name for thread in threading.enumerate() if thread.name == "schemathesis_stateful_tests"] == []


@pytest.mark.parametrize(
    "args",
    [("run", "--phases=stateful", "--max-examples=1"), ("fuzz", "--max-time=30", "--workers=1")],
    ids=["stateful", "fuzz"],
)
def test_keyboard_interrupt_while_workers_start(ctx, cli, app_runner, args):
    app = ctx.openapi.make_flask_app(linked_users())
    calls = []
    is_sent = threading.Event()
    is_interrupted = threading.Event()

    @app.route("/users", methods=["POST"])
    @app.route("/users/<user_id>")
    def users(user_id=None):
        is_sent.set()
        assert is_interrupted.wait(timeout=30)
        # Gives a run that doesn't wait for its workers the time to call the hook first.
        time.sleep(0.25)
        calls.append("response")
        return jsonify({"id": 1}), 201

    @app.route("/cleanup")
    def cleanup():
        calls.append("teardown")
        return ""

    schema_url = app_runner.openapi_url(app)
    module = ctx.write_pymodule(
        f"""
from urllib.request import urlopen

@schemathesis.hook
def teardown(ctx, schema):
    urlopen("{urljoin(schema_url, "/cleanup")}").close()
"""
    )

    # The main thread stays in `Thread.start` until the worker sends a request, as on a busy machine
    def interrupt_on_start(frame, event, arg):
        if (
            event == "return"
            and frame.f_code is threading.Thread.start.__code__
            and frame.f_locals["self"].name.startswith("schemathesis_")
        ):
            sys.setprofile(None)
            assert is_sent.wait(timeout=30)
            try:
                signal.raise_signal(signal.SIGINT)
            finally:
                is_interrupted.set()

    command, *options = args
    sys.setprofile(interrupt_on_start)
    try:
        result = cli.main(command, schema_url, *options, hooks=module)
    finally:
        sys.setprofile(None)

    assert result.exit_code == 130, result.stdout
    assert calls == ["response", "teardown"]


# Ctrl-C lands while the CLI displays an event, between the steps of a phase.
def test_keyboard_interrupt_while_handling_an_event(ctx, cli):
    interrupted = []

    @schemathesis.cli.handler()
    class Interrupter(schemathesis.cli.EventHandler):
        def handle_event(self, context, event) -> None:
            if (
                isinstance(event, events.ScenarioStarted)
                and event.phase == PhaseName.STATEFUL_TESTING
                and not interrupted
            ):
                interrupted.append(True)
                signal.raise_signal(signal.SIGINT)

    api = ctx.openapi.apps.users_crud()
    # A request may finish before Ctrl-C lands; it must not add a failure to the last line.
    result = cli.run(api.schema_url, "--phases=stateful", "--max-examples=1", "--checks=not_a_server_error")
    assert result.exit_code == 130, result.stdout
    assert re.fullmatch(r"=+ Interrupted after \d+\.\d{2}s =+", result.stdout.strip().splitlines()[-1])
    assert [thread.name for thread in threading.enumerate() if thread.name == "schemathesis_stateful_tests"] == []


# Ctrl-C lands while the CLI displays the failure that ends the phase at the failure limit.
def test_keyboard_interrupt_while_handling_the_last_event_of_a_phase(ctx, cli):
    interrupted = []

    @schemathesis.cli.handler()
    class Interrupter(schemathesis.cli.EventHandler):
        def handle_event(self, context, event) -> None:
            if isinstance(event, events.ScenarioFinished) and event.status == Status.FAILURE and not interrupted:
                interrupted.append(True)
                signal.raise_signal(signal.SIGINT)

    api = ctx.openapi.apps.failure()
    result = cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", "--max-failures=1")
    assert result.exit_code == 130, result.stdout
    assert re.fullmatch(r"=+ 1 failure, interrupted after \d+\.\d{2}s =+", result.stdout.strip().splitlines()[-1])


def test_multiple_files_schema(ctx, cli, hypothesis_max_examples):
    api = ctx.openapi.apps.teapot()
    uri = pathlib.Path(HERE).as_uri() + "/"
    schema = ctx.openapi.build_schema(
        {
            "/teapot": {
                "post": {
                    "parameters": [
                        {
                            # The CLI runs from another working directory, so the `$ref` uses an absolute URI.
                            "schema": {"$ref": urljoin(uri, "data/petstore_v2.yaml#/definitions/Pet")},
                            "name": "user",
                            "in": "body",
                            "required": True,
                        }
                    ],
                }
            }
        },
        version="2.0",
    )
    schema_path = ctx.makefile(schema)
    result = cli.run(
        str(schema_path),
        f"--url={api.base_url}/api",
        f"--max-examples={hypothesis_max_examples or 5}",
        "--generation-deterministic",
        "-c not_a_server_error",
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    teapot_calls = api.calls_to("/api/teapot", method="POST")
    payload = teapot_calls[0].json()
    assert isinstance(payload["name"], str)
    assert isinstance(payload["photoUrls"], list)


def test_required_as_boolean(ctx, cli, snapshot_cli):
    # Happens in the wild, even though it is incorrect
    api = ctx.openapi.apps.success()
    variants = [
        (required, kwargs) for required in (True, False) for kwargs in ({}, {"required": []}, {"required": ["region"]})
    ]
    schema_path = ctx.openapi.write_schema(
        {
            f"/success{index}": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "properties": {"region": {"required": required, "type": "string"}},
                            "type": "object",
                            **kwargs,
                        }
                    ),
                    "responses": {"200": {"description": "OK"}},
                }
            }
            for index, (required, kwargs) in enumerate(variants)
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "-c not_a_server_error", "--max-examples=5")
        == snapshot_cli
    )


def test_invalid_response_definition(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "get": {
                    "responses": {
                        "default": ctx.openapi.response(
                            {
                                # Seen in real-life schema
                                "properties": "ABC",
                            },
                            description="text",
                        )
                    }
                }
            }
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "-c response_schema_conformance", "--max-examples=1")
        == snapshot_cli
    )


def test_invalid_response_definition_behind_reference(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "get": {
                    "responses": {
                        "default": ctx.openapi.response({"$ref": "#/components/schemas/Offset"}, description="text")
                    }
                }
            }
        },
        components={
            "schemas": {
                "Base": {"type": "object"},
                "Offset": {
                    "allOf": [{"$ref": "#/components/schemas/Base"}, {"properties": {"earliest": {"type": "int64"}}}]
                },
            }
        },
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "-c response_schema_conformance", "--max-examples=1")
        == snapshot_cli
    )


def test_no_useless_traceback(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "post": {
                    "parameters": [
                        {"name": "key", "in": "query", "required": True, "schema": {"type": "integer"}, "example": 42}
                    ],
                    "requestBody": ctx.openapi.request_body(
                        {
                            "properties": {
                                "region": {
                                    "nullable": True,
                                    "pattern": "^[\\p{Tibetan}]+$",
                                    "type": "string",
                                },
                            },
                            "required": ["region"],
                            "type": "object",
                        }
                    ),
                }
            }
        }
    )
    # Shrinking adds a random number of `405` responses, which may cross the skip threshold
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", "--mode=positive", "--no-shrink") == snapshot_cli


def test_negative_mode_with_unsupported_regex_in_body(cli, ctx, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"name": {"type": "string", "pattern": "(?<=a+)b"}},
                            "required": ["name"],
                        }
                    ),
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )

    @app.route("/items", methods=["POST"])
    def items():
        return jsonify({}), 400

    assert (
        cli.run_openapi_app(app, "--phases=fuzzing", "--mode=negative", "--max-examples=5", "--seed=1") == snapshot_cli
    )


@pytest.mark.skipif(not yaml.__with_libyaml__, reason="Pure-Python PyYAML words the error differently")
@pytest.mark.parametrize(
    ("suffix", "encoding"),
    [("\x00", "utf-8"), ("", "utf-16"), ("x-tags: [a", "utf-8")],
    ids=["control-byte", "utf16", "unclosed-list"],
)
def test_invalid_yaml(testdir, cli, simple_openapi, snapshot_cli, ctx, suffix, encoding):
    api = ctx.openapi.apps.success()
    schema_file = testdir.tmpdir / "schema.yaml"
    schema_file.write_binary((yaml.dump(simple_openapi) + suffix).encode(encoding))
    assert cli.run(str(schema_file), f"--url={api.base_url}/api") == snapshot_cli


@pytest.mark.skipif(not yaml.__with_libyaml__, reason="Pure-Python PyYAML words the error differently")
@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("schema.txt", "\ufeffopenapi: 3.0.0\ninfo: {title: t, version: 1\npaths: {}\n"),
        ("api", '{\n  "info": {"title": "t"},\n  "openapi": "3.0.0",\n  "paths": {]\n}\n'),
    ],
    ids=["yaml", "json"],
)
def test_invalid_openapi_in_file_with_other_extension(cli, tmp_path, snapshot_cli, filename, content):
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    assert cli.run(str(path), "--url=http://127.0.0.1:1") == snapshot_cli


@pytest.mark.parametrize("filename", ["schema.json", "schema.graphql", "schema"])
def test_unreadable_schema_file(cli, tmp_path, snapshot_cli, filename):
    path = tmp_path / filename
    path.touch(mode=0)
    if os.access(path, os.R_OK):
        pytest.skip("filesystem ignored mode 0 (likely running as root or Windows)")
    assert cli.run(str(path), "--url=http://127.0.0.1:1") == snapshot_cli


@pytest.mark.skipif(
    sys.version_info >= (3, 13) or platform.system() == "Windows",
    reason="Cover only tracebacks that highlight error positions in every line",
)
def test_useful_traceback(ctx, cli, snapshot_cli, with_error):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "-c", "with_error", hooks=with_error) == snapshot_cli


# Errors raised from two places make Hypothesis report them together as a group.
@pytest.mark.snapshot(replace_traceback=True)
def test_multiple_generation_errors_in_fuzzing(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "kind", {"enum": ["a", "b"]})],
                }
            }
        }
    )
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def map_query(ctx, query):
    if query["kind"] == "a":
        raise ValueError("Generation failed")
    raise ValueError("Generation failed")
"""
    )
    assert (
        cli.run_openapi_app(app, "--phases=fuzzing", "--mode=positive", "--max-examples=10", hooks=module)
        == snapshot_cli
    )


@pytest.mark.parametrize("media_type", ["multipart/form-data", "multipart/mixed", "multipart/*"])
def test_multipart_upload(ctx, tmp_path, hypothesis_max_examples, cli, media_type):
    api = ctx.openapi.apps.success()
    cassette_path = tmp_path / "output.yaml"
    # The body has a binary field and an array of binary items.
    responses = {"200": ctx.openapi.response({"type": "object"})}
    schema_path = ctx.openapi.write_schema(
        {
            "/property": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"file": {"type": "string", "format": "binary"}},
                            "required": ["file"],
                            "additionalProperties": False,
                        },
                        media_type=media_type,
                    ),
                    "responses": responses,
                }
            },
            "/array": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {
                                "files": {
                                    "type": "array",
                                    "items": {"type": "string", "format": "binary"},
                                    "minItems": 1,
                                }
                            },
                            "required": ["files"],
                            "additionalProperties": False,
                        },
                        media_type=media_type,
                    ),
                    "responses": responses,
                }
            },
        }
    )
    result = cli.run_and_assert(
        str(schema_path),
        f"--url={api.base_url}/api",
        f"--max-examples={hypothesis_max_examples or 5}",
        "--generation-deterministic",
        f"--report-vcr-path={cassette_path}",
        "-c not_a_server_error",
        "--mode=positive",
    )
    assert "= ERRORS =" not in result.stdout

    with cassette_path.open(encoding="utf-8") as fd:
        raw = fd.read()
        cassette = yaml.safe_load(raw)

    def decode(idx):
        request = cassette["http_interactions"][idx]["request"]
        if "body" not in request:
            return None
        return request["body"]["string"].encode()

    first_decoded = decode(0)
    if first_decoded:
        assert re.search(rb'Content-Disposition: form-data; name="file"; filename="file(\.\w+)?"\r\n', first_decoded)
    last_decoded = decode(-1)
    if last_decoded:
        assert re.search(rb'Content-Disposition: form-data; name="files"; filename="files(\.\w+)?"\r\n', last_decoded)
    # The API operation itself is not checked.


@pytest.mark.parametrize(
    "field_name,field_schema,content_type",
    [
        ("image", {"type": "string", "format": "binary"}, "image/png"),
        ("metadata", {"type": "string"}, "application/json"),
        ("files", {"type": "array", "items": {"type": "string", "format": "binary"}}, "image/jpeg"),
    ],
    ids=["binary", "string", "array"],
)
def test_multipart_encoding_content_type(ctx, cli, snapshot_cli, field_name, field_schema, content_type):
    schema_def = {
        "type": "object",
        "properties": {field_name: field_schema},
        "required": [field_name],
    }
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": schema_def,
                                "encoding": {field_name: {"contentType": content_type}},
                            }
                        },
                    },
                }
            }
        }
    )

    @app.route("/upload", methods=["POST"])
    def upload():
        if field_name in request.files:
            file_obj = request.files[field_name]
            if file_obj.content_type != content_type:
                return jsonify({"error": f"Expected {content_type}, got: {file_obj.content_type}"}), 500
        return jsonify({"status": "ok"}), 200

    assert (
        cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--max-examples=5",
            "--mode=positive",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
def test_coverage_multipart_comma_separated_content_type(ctx, cli, snapshot_cli, version):
    app = ctx.openapi.make_flask_app(
        {
            "/upload": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {"file": {"type": "string", "format": "binary"}},
                                },
                                "encoding": {"file": {"contentType": "image/png, image/jpeg"}},
                            }
                        },
                    },
                    "responses": {"201": {"description": "Stored"}, "400": {"description": "Bad part"}},
                }
            }
        },
        version=version,
    )
    received = []

    @app.route("/upload", methods=["POST"])
    def upload():
        content_type = request.files["file"].content_type if "file" in request.files else None
        received.append(content_type)
        if content_type is not None and "," in content_type:
            return jsonify({"error": content_type}), 400
        return jsonify({}), 201

    result = cli.run_openapi_app(
        app, "--phases=coverage", "--mode=positive", "--checks=positive_data_acceptance", "--max-examples=10"
    )
    assert set(received) - {None} == {"image/png"}
    assert result == snapshot_cli


def test_no_schema_in_media_type(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/property": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"multipart/form-data": {}},
                    },
                }
            },
        }
    )

    @app.route("/property", methods=["POST"])
    def property_handler():
        return jsonify({}), 200

    assert cli.run_openapi_app(app, "--max-examples=1", "--checks=not_a_server_error") == snapshot_cli


@pytest.mark.parametrize(
    "content",
    [
        {"application.json": {"schema": {"type": "object"}}},
        {"": {"schema": {"type": "object"}}, "application/json": {"schema": PAYLOAD_SCHEMA}},
    ],
    ids=["only-malformed", "valid-sibling"],
)
@pytest.mark.filterwarnings("error")
def test_malformed_media_type_in_request_body(ctx, cli, snapshot_cli, content):
    api = ctx.openapi.apps.payload()
    schema_path = ctx.openapi.write_schema(
        {
            "/payload": {
                "post": {
                    "requestBody": {"required": True, "content": content},
                }
            }
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "--max-examples=1", "--checks=not_a_server_error")
        == snapshot_cli
    )


MALFORMED_KEYWORD_OPERATIONS = {
    "query-min-length": {
        "parameters": [{"name": "q", "in": "query", "required": True, "schema": {"type": "string", "minLength": "x"}}]
    },
    "query-maximum": {
        "parameters": [{"name": "q", "in": "query", "required": True, "schema": {"type": "integer", "maximum": "x"}}]
    },
    "query-min-items": {
        "parameters": [
            {
                "name": "q",
                "in": "query",
                "required": True,
                "schema": {"type": "array", "items": {"type": "integer"}, "minItems": "x"},
            }
        ]
    },
    "query-max-items": {
        "parameters": [
            {
                "name": "q",
                "in": "query",
                "required": True,
                "schema": {"type": "array", "items": {"type": "integer"}, "maxItems": "x"},
            }
        ]
    },
    "query-disallowed-empty-min-length": {
        "parameters": [
            {
                "name": "q",
                "in": "query",
                "allowEmptyValue": False,
                "schema": {"type": "string", "minLength": "x"},
            }
        ]
    },
    "body-min-length": {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object", "properties": {"name": {"type": "string", "minLength": "x"}}}
                }
            },
        }
    },
    "body-contains-unknown-type": {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "array", "contains": {"type": "foo"}}}},
        }
    },
}


@pytest.mark.parametrize("phase", ["coverage", "fuzzing"])
def test_malformed_keyword(ctx, cli, snapshot_cli, phase):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            f"/{name}": {"post": {**operation, "responses": {"200": {"description": "OK"}}}}
            for name, operation in MALFORMED_KEYWORD_OPERATIONS.items()
        }
    )
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", f"--phases={phase}") == snapshot_cli


@pytest.mark.parametrize(
    ("version", "response"),
    [
        ("3.0.2", {"headers": {"X-Rate": None}}),
        ("2.0", {"headers": {"X-Rate": None}}),
        ("3.0.2", {"headers": ["X-Rate"]}),
        ("3.0.2", {"headers": {"X-Rate": {"$ref": "#/x-rates"}}}),
        ("3.0.2", {"content": {"application/json": {"schema": ["id"]}}}),
        ("3.1.0", {"content": {"application/json": {"schema": 5}}}),
        (
            "3.0.2",
            {
                "content": {
                    "application/json": {
                        "schema": {
                            "anyOf": [
                                {"type": "object", "properties": {"id": {"type": "integer"}}},
                                {"type": [["null"]]},
                            ]
                        }
                    }
                }
            },
        ),
        ("3.0.2", {"$ref": "/responses.json#/header"}),
        ("3.0.2", {"$ref": "/responses.json#/headers"}),
        ("3.0.2", {"$ref": "/responses.json#/schema"}),
    ],
    ids=[
        "null-header",
        "null-header-v2",
        "headers-list",
        "header-reference-to-list",
        "schema-list",
        "schema-number",
        "nested-type-list",
        "null-header-in-another-file",
        "headers-list-in-another-file",
        "schema-list-in-another-file",
    ],
)
def test_malformed_response_definition(ctx, cli, snapshot_cli, version, response):
    if "$ref" not in response:
        response = {"description": "OK", **response}
    app = ctx.openapi.make_flask_app(
        {
            "/malformed": {"get": {"responses": {"200": response}}},
            "/valid": {"get": {"responses": {"200": {"description": "OK"}}}},
        },
        version=version,
        **{"x-rates": ["X-Rate"]},
    )
    requested = []

    @app.route("/responses.json")
    def responses():
        return jsonify(
            {
                "header": {"description": "OK", "headers": {"X-Rate": None}},
                "headers": {"description": "OK", "headers": ["X-Rate"]},
                "schema": {"description": "OK", "content": {"application/json": {"schema": ["id"]}}},
            }
        )

    @app.route("/<path:path>")
    def endpoint(path):
        requested.append(path.rsplit("/", 1)[-1])
        return jsonify({"id": 1})

    # Other operations are still tested
    assert cli.run_openapi_app(app, "--max-examples=1", "--mode=positive") == snapshot_cli
    assert "valid" in requested


@pytest.mark.parametrize("phase", ["examples", "coverage", "fuzzing"])
def test_non_string_pattern(ctx, cli, snapshot_cli, phase):
    app = ctx.openapi.make_flask_app(
        {
            "/data": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"a": {"type": "string", "pattern": ["x"]}},
                        }
                    ),
                }
            }
        }
    )

    @app.route("/data", methods=["POST"])
    def data():
        return jsonify({})

    assert cli.run_openapi_app(app, f"--phases={phase}", "--checks=not_a_server_error") == snapshot_cli


@pytest.mark.parametrize(
    "operation",
    [
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"a": {"type": "integer", "minimum": "5"}},
                        }
                    }
                },
            }
        },
        {"parameters": [{"name": "q", "in": "query", "required": True, "schema": {"type": "integer", "minimum": "5"}}]},
    ],
    ids=["body", "query"],
)
def test_negative_mode_malformed_keyword(ctx, cli, snapshot_cli, operation):
    app = ctx.openapi.make_flask_app({"/items": {"post": {**operation}}})
    assert cli.run_openapi_app(app, "--max-examples=5", "--phases=fuzzing", "--mode=negative") == snapshot_cli


def test_nested_binary_in_yaml(ctx, cli, app_runner, snapshot_cli):
    paths = {
        "/property": {
            "post": {
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "object",
                        "properties": {"file": {"type": "string", "format": "binary"}},
                        "required": ["file"],
                    },
                    media_type="*/*",
                ),
                "responses": {"200": ctx.openapi.response({"type": "object"})},
            }
        },
    }
    schema = ctx.openapi.build_schema(paths)
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths)
    assert (
        cli.run(str(schema_path), f"--url={base_url}/api", "--max-examples=10", "-c not_a_server_error") == snapshot_cli
    )


def test_urlencoded_form(ctx, cli):
    api = ctx.openapi.serve(openapi_basic.form())
    cli.run_and_assert(api.schema_url, "--mode=positive")


def _urlencoded_operation(version, schema):
    if version == "2.0":
        return {
            "consumes": ["application/x-www-form-urlencoded"],
            "parameters": [{"name": "body", "in": "body", "required": True, "schema": schema}],
            "responses": {"200": {"description": "OK"}},
        }
    return {
        "requestBody": {"required": True, "content": {"application/x-www-form-urlencoded": {"schema": schema}}},
        "responses": {"200": {"description": "OK"}},
    }


# `exclusiveMinimum: true` without `minimum` is rejected by the Draft 4 meta-schema.
@pytest.mark.parametrize(
    ("version", "keyword"),
    [("2.0", "exclusiveMinimum"), ("2.0", "exclusiveMaximum"), ("3.0.3", "exclusiveMinimum")],
    ids=["swagger-exclusive-minimum", "swagger-exclusive-maximum", "openapi-30-exclusive-minimum"],
)
def test_urlencoded_example_with_dangling_exclusive_bound(ctx, cli, snapshot_cli, version, keyword):
    schema = {
        "type": "object",
        "properties": {"bound": {"type": "integer", keyword: True}, "value": {"type": "integer", "example": 1}},
    }
    app = ctx.openapi.make_flask_app({"/form": {"post": _urlencoded_operation(version, schema)}}, version=version)

    @app.route("/form", methods=["POST"])
    @app.route("/api/form", methods=["POST"])
    def form():
        return jsonify({})

    assert cli.run_openapi_app(app, "--phases=examples") == snapshot_cli


@pytest.mark.parametrize("workers", [1, 2])
def test_maximize_response_time(ctx, cli, workers):
    api = ctx.openapi.apps.success()
    observations = []
    with with_observability_callback(lambda observation, _: observations.append(observation), all_threads=True):
        cli.run_and_assert(api.schema_url, f"--workers={workers}", "--generation-maximize=response_time")

    assert any(
        "target:response_time" in observation.features
        for observation in observations
        if observation.type == "test_case"
    )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            ("--exclude-deprecated",),
            "Selected: 1/2",
        ),
        (
            (),
            "Selected: 2/2",
        ),
    ],
)
def test_exclude_deprecated(ctx, cli, options, expected):
    api = ctx.openapi.apps.success()
    definition = {"responses": {"200": ctx.openapi.response({"type": "object"})}}
    schema_path = ctx.openapi.write_schema(
        {
            "/users": {
                "get": definition,
                "post": {
                    "deprecated": True,
                    **definition,
                },
            }
        }
    )
    result = cli.run_and_assert(
        str(schema_path),
        f"--url={api.base_url}/api",
        "--max-examples=1",
        "--checks=not_a_server_error",
        *options,
    )
    assert expected in result.stdout


def test_duplicated_filters(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert cli.run(api.schema_url, "--include-path=success", "--include-path=success") == snapshot_cli


def test_invalid_filter(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert cli.run(api.schema_url, "--include-by=fooo") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_filter_case_sensitivity(ctx, cli, snapshot_cli):
    # Method filters ignore case.
    api = ctx.openapi.apps.success_and_failure()
    assert cli.run(api.schema_url, "--include-method=get", "--checks=not_a_server_error") == snapshot_cli


@pytest.mark.parametrize("value", ["--include-by=/x-property == 42", "--exclude-by=/x-property != 42"])
def test_filter_by(ctx, cli, snapshot_cli, value):
    api = ctx.openapi.serve(openapi_basic.upload_file_and_custom_format())
    assert cli.run(api.schema_url, "--mode=positive", "--max-examples=1", value) == snapshot_cli


def test_schema_serving_endpoint_is_not_tested(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/openapi.json": {"get": {}},
            "/users": {"get": {}},
        }
    )

    @app.route("/users")
    def users():
        return jsonify([])

    assert cli.run_openapi_app(app, "--max-examples=5") == snapshot_cli


def test_colon_in_headers(ctx, cli):
    api = ctx.openapi.apps.success()
    header = "X-FOO"
    value = "bar:spam"
    cli.run_and_assert(api.schema_url, f"--header={header}:{value}")

    # Werkzeug normalises header names to title case
    assert api.requests[0].headers["X-Foo"] == value


def test_headers_passed_to_schema_loading(cli, app_runner, ctx):
    # See GH-3440
    schema = ctx.openapi.build_schema({"/users": {"get": {}}})

    app = Flask("schemathesis_test")
    schema_requests = []

    @app.route("/openapi.json")
    def openapi():
        schema_requests.append(dict(request.headers))
        auth = request.headers.get("Authorization")
        if auth != "Bearer secret-token":
            return jsonify({"error": "Unauthorized"}), 401
        return jsonify(schema)

    @app.route("/users")
    def users():
        return jsonify([])

    cli.run_and_assert(
        app_runner.openapi_url(app),
        "-H",
        "Authorization: Bearer secret-token",
        "--max-examples=1",
    )

    assert len(schema_requests) >= 1
    assert schema_requests[0].get("Authorization") == "Bearer secret-token"


def test_yaml_parsing_of_floats(ctx, cli, testdir):
    api = ctx.openapi.apps.success()
    # YAML parses a time-like pattern such as 00:00:00.00 as a float; the non-string pattern is ignored.
    schema = """info:
  description: Test
  title: Test
  version: 0.1.0
openapi: 3.0.2
paths:
  /test:
    get:
      parameters:
      - in: query
        name: q
        schema:
          pattern: 00:00:00.00
          type: string
      responses:
        '200':
          description: OK"""
    schema_file = testdir.makefile(".yaml", schema=schema)
    cli.run_and_assert(
        str(schema_file),
        f"--url={api.base_url}/api",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        "--mode=positive",
    )


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_max_response_time_invalid(ctx, cli, workers, snapshot_cli):
    api = ctx.openapi.apps.slow()
    # Fuzz only the declared GET; undeclared-method probes can exceed the tight limit and make the reported method vary.
    assert (
        cli.run(api.schema_url, "--max-response-time=0.05", "--phases=fuzzing", f"--workers={workers}") == snapshot_cli
    )


def test_max_response_time_valid(ctx, cli):
    api = ctx.openapi.apps.slow()
    cli.run_and_assert(api.schema_url, "--max-response-time=200")


@pytest.mark.parametrize(
    ("request_timeout", "max_response_time"),
    [("2000", 30000), ("1e6", 2.5e6)],
    ids=["thousands", "large-values"],
)
def test_timeouts_given_in_milliseconds_warning(ctx, cli, snapshot_cli, request_timeout, max_response_time):
    api = ctx.openapi.apps.success()

    assert (
        cli.run(
            api.schema_url,
            f"--request-timeout={request_timeout}",
            "--phases=fuzzing",
            "--max-examples=1",
            config={"checks": {"max_response_time": max_response_time}},
        )
        == snapshot_cli
    )


def test_no_timeout_units_warning_below_1000_seconds(ctx, cli):
    api = ctx.openapi.apps.success()

    result = cli.run(
        api.schema_url, "--request-timeout=999", "--max-response-time=999", "--phases=fuzzing", "--max-examples=1"
    )

    assert "Schemathesis takes seconds" not in result.stdout


@pytest.mark.parametrize(
    "args, config",
    [
        (("--warnings=off",), None),
        (("--warnings=missing_auth",), None),
        ((), {"warnings": {"enabled": False}}),
        ((), {"warnings": {"display": ["missing_auth"]}}),
    ],
    ids=["cli-off", "cli-other-kind", "config-disabled", "config-other-kind"],
)
def test_timeout_units_warning_can_be_disabled(ctx, cli, args, config):
    api = ctx.openapi.apps.success()

    result = cli.run(
        api.schema_url, "--request-timeout=2000", "--phases=fuzzing", "--max-examples=1", *args, config=config
    )

    assert "Schemathesis takes seconds" not in result.stdout


@pytest.mark.snapshot(replace_reproduce_with=False, remove_last_line=True)
def test_exit_first(ctx, cli, snapshot_cli, ensure_reachability_module):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            "--max-failures=1",
            "--phases=fuzzing",
            "--checks=not_a_server_error,EnsureReachability",
            hooks=ensure_reachability_module,
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_cycle_metrics=True)
def test_max_time_reports_the_first_cycle_in_full(ctx, cli, snapshot_cli):
    # Each phase still reports everything it covered on its first pass, budget or no budget.
    app = ctx.openapi.make_flask_app(linked_users())
    counter = count()
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        # Fuzzing is bounded by `--max-examples`, so only the linked calls can reach the bug.
        return ("", 500) if next(counter) >= 5 else jsonify({"id": user_id})

    assert (
        cli.run_openapi_app(
            app,
            "--max-time=30",
            "--max-failures=1",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=fuzzing,stateful",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


def test_max_time_live_cycle_line_counts_errors(ctx, cli):
    api = ctx.openapi.apps.slow()
    result = cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--max-time=30",
        "--max-failures=1",
        "--request-timeout=0.001",
        env={"PYTEST_VERSION": None, "FORCE_COLOR": "1"},
    )
    assert re.search(r"\d+ cases  🚫 1 error  ⏳ \S+ left", result.stdout)


def test_max_time_counts_every_operation_once(ctx, cli, snapshot_cli, run_clock):
    # A phase repeats until the budget is gone; its block still counts operations, not passes over them.
    app = ctx.openapi.make_flask_app(
        {
            "/users": {"get": {}},
            "/boom": {"get": {}},
        }
    )

    @app.route("/users")
    def users():
        run_clock.advance(1.5)
        return jsonify([])

    @app.route("/boom")
    def boom():
        run_clock.advance(1.5)
        return "", 500

    assert (
        cli.run_openapi_app(
            app,
            "--max-time=30",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=fuzzing",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_phase_statistic=True)
def test_coverage_stops_at_failure_limit(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(api.schema_url, "--phases=coverage", "--max-examples=5", "--max-failures=1", "--seed=1") == snapshot_cli
    )


@pytest.mark.snapshot(replace_cycle_metrics=True)
def test_max_time_reports_a_failure_found_in_a_repeat(ctx, cli, snapshot_cli):
    # The collapsed line stands for every repeat, so a failure inside one has to show on it.
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})
    counter = count()

    @app.route("/users")
    def users():
        # The first cycle is bounded by `--max-examples`, so only a repeat can reach the bug.
        return ("", 500) if next(counter) >= 5 else jsonify([])

    assert (
        cli.run_openapi_app(
            app,
            "--max-time=30",
            "--max-failures=1",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=fuzzing",
        )
        == snapshot_cli
    )


def test_max_time_reports_coverage_once_with_its_repeats(ctx, cli, snapshot_cli):
    # Coverage repeats for operations whose error responses taught something; it still reads as one phase.
    api = ctx.openapi.apps.planted_bug()
    assert (
        cli.run(
            api.schema_url,
            "--max-time=30",
            "--generation-database=none",
            "--phases=coverage",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_cycle_metrics=True)
def test_max_time_reports_coverage_once_beside_fuzzing(ctx, cli, snapshot_cli, run_clock):
    # Rejections only start teaching after the first coverage pass, so coverage repeats between fuzzing passes.
    app = ctx.openapi.make_flask_app(
        {
            "/users": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"name": {"type": "string"}}}
                    ),
                    "responses": {"201": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )
    counter = count()

    @app.route("/users", methods=["POST"])
    def create_user():
        run_clock.advance(0.15)
        current = next(counter)
        if current < 20:
            return jsonify({}), 201
        return jsonify({"messages": [f"field{current} - must not be blank"]}), 400

    assert (
        cli.run_openapi_app(
            app,
            "--max-time=30",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=coverage,fuzzing",
            "--checks=not_a_server_error",
            "--warnings=off",
        )
        == snapshot_cli
    )


def test_reports_coverage_once_with_held_back_oversized_strings(ctx, cli, snapshot_cli):
    # Oversized strings go out in a pass of their own; its failures still show in the one coverage block.
    app = ctx.openapi.make_flask_app(
        {
            "/notes": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {"type": "object", "properties": {"text": {"type": "string"}}}
                    ),
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad"}},
                }
            }
        }
    )

    @app.route("/notes", methods=["POST"])
    def notes():
        if len(request.get_data()) > 1000:
            return jsonify({"detail": "Too long"}), 400
        return jsonify({})

    assert (
        cli.run_openapi_app(app, "--phases=coverage", "--mode=positive", "--checks=positive_data_acceptance")
        == snapshot_cli
    )


def test_long_operation_output(ctx, cli, snapshot_cli):
    # See GH-990
    # A narrow screen and a long operation name.
    long_path = f"/{'a' * 100}"
    short_path = f"/{'a' * 10}"
    app = ctx.openapi.make_flask_app(
        {
            long_path: {"get": {}},
            short_path: {"get": {}},
        }
    )

    @app.route(long_path)
    def long_operation():
        return "", 500

    @app.route(short_path)
    def short_operation():
        return jsonify({})

    # The failure header keeps separators on both sides.
    assert cli.run_openapi_app(app, "-c not_a_server_error") == snapshot_cli


def test_unsupported_regex(ctx, cli, app_runner, snapshot_cli):
    def make_definition(min_items, pattern=r"\p{Tibetan}"):
        return {
            "post": {
                "requestBody": ctx.openapi.request_body(
                    {
                        "type": "array",
                        # Java-style regular expression
                        "items": {"type": "string", "pattern": pattern},
                        "maxItems": 3,
                        "minItems": min_items,
                    }
                ),
                "responses": {"200": {"description": "OK"}},
            }
        }

    paths = {
        # Can't generate anything
        "/foo": make_definition(min_items=1),
        # Can generate an empty array
        "/bar": make_definition(min_items=0),
        # A quote inside the pattern changes how it is quoted when reported
        "/baz": make_definition(min_items=1, pattern=r"\p{Tibetan}'"),
        # Lone surrogates, which the validator can not read
        "/qux": make_definition(min_items=1, pattern="^[\ud800-\udfff]+$"),
    }
    schema = ctx.openapi.build_schema(paths)
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths)
    assert (
        cli.run(
            str(schema_path),
            "--max-examples=1",
            f"--url={base_url}/api",
            "-c not_a_server_error",
            "--mode=positive",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("extra", ["--auth='test:wrong'", "-H Authorization: Basic J3Rlc3Q6d3Jvbmcn"])
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_auth_override_on_protected_operation(ctx, cli, extra, snapshot_cli):
    # See GH-792
    # The code sample shows the overridden basic auth.
    api = ctx.openapi.apps.basic()
    assert cli.run(api.schema_url, "--output-sanitize=false", "--phases=fuzzing", extra) == snapshot_cli


@pytest.mark.parametrize("sanitize", ["true", "false"])
def test_url_credentials_in_output(ctx, cli, tmp_path, snapshot_cli, sanitize):
    api = ctx.openapi.apps.success()
    schema_url = api.schema_url.replace("http://", "http://user:secret@")
    assert cli.run(schema_url, f"--output-sanitize={sanitize}", "--max-examples=1", "--phases=fuzzing") == snapshot_cli
    assert recorded_urls(tmp_path) == {
        "schema_location": schema_url if sanitize == "false" else api.schema_url,
        "base_url": "",
    }


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_explicit_headers_in_output_on_errors(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.flaky()
    auth = "Basic J3Rlc3Q6d3Jvbmcn"
    assert (
        cli.run(api.schema_url, "--output-sanitize=false", f"-H Authorization: {auth}", "--mode=positive")
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_response_payload_encoding(ctx, cli, snapshot_cli):
    # See GH-1073
    # A non-UTF-8 failed response renders in its own encoding.
    api = ctx.openapi.serve(openapi_basic.cp866())
    assert cli.run(api.schema_url) == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False, replace_test_cases=False)
def test_response_schema_conformance_deduplication(ctx, cli, snapshot_cli):
    # See GH-907
    # Errors from the same validator with different messages are deduplicated.
    api = ctx.openapi.serve(openapi_basic.conformance())
    assert cli.run(api.schema_url, "--checks=response_schema_conformance") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_malformed_json_deduplication(ctx, cli, snapshot_cli):
    # See GH-1518
    # Non-JSON responses that differ each time are deduplicated.
    api = ctx.openapi.apps.malformed_json()
    assert cli.run(api.schema_url, "--checks=response_schema_conformance") == snapshot_cli


@pytest.mark.parametrize("kind", ["env_var", "arg"])
def test_no_color(ctx, monkeypatch, cli, kind):
    api = ctx.openapi.apps.success()
    args = (api.schema_url,)
    if kind == "env_var":
        monkeypatch.setenv("NO_COLOR", "1")
    if kind == "arg":
        args += ("--no-color",)
    result = cli.run_and_assert(*args, color=True)

    assert "\x1b[" not in result.stdout


@pytest.mark.skipif(platform.system() == "Windows", reason="ANSI colors are not properly supported in Windows tests")
def test_force_color(ctx, cli):
    api = ctx.openapi.apps.success()
    result = cli.run_and_assert(api.schema_url, "--force-color", color=False)

    assert "[1m" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--checks", "all"),
    ],
)
@pytest.mark.parametrize("endpoint", ["/graphql", "/foo"])
def test_graphql_url(ctx, cli, endpoint, args, snapshot_cli):
    api = ctx.graphql.apps.books(endpoint=endpoint)
    assert cli.run(api.schema_url, "--max-examples=5", "--mode=positive", *args) == snapshot_cli


def test_graphql_introspection_disabled(cli, app_runner, snapshot_cli):
    app = Flask(__name__)

    @app.route("/graphql", methods=["POST"])
    def graphql_endpoint():
        return jsonify(errors=[{"message": "GraphQL introspection is not allowed"}], data=None)

    assert cli.run(app_runner.openapi_url(app, path="/graphql")) == snapshot_cli


def test_graphql_auth_wfc(ctx, cli, tmp_path):
    api = ctx.graphql.apps.books()
    headers = []

    # Schema introspection and capability probes send no auth.
    @api.wsgi_app.before_request
    def capture():
        if request.method == "POST" and "__schema" not in request.get_data(as_text=True):
            headers.append(request.headers.get("X-Api-Key"))

    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"auth": [{"name": "u", "fixedHeaders": [{"name": "X-Api-Key", "value": "static"}]}]}))

    assert cli.run(api.schema_url, f"--auth-wfc={auth}", "--max-examples=2", "--phases=fuzzing").exit_code == 0
    assert headers
    assert set(headers) == {"static"}


def test_graphql_wfc_report_refused(ctx, cli, tmp_path, snapshot_cli):
    api = ctx.graphql.apps.books()

    assert cli.run(api.schema_url, "--report=wfc,har,vcr", "--max-examples=1") == snapshot_cli
    assert list(tmp_path.glob("schemathesis-report/*")) == []


def test_graphql_schema_violation(ctx, cli, snapshot_cli):
    # Every case hits the same broken field, so the run must report one finding rather than one per case.
    @strawberry.type
    class Query:
        @strawberry.field
        def author_name(self) -> str:
            return None

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))

    assert cli.run(api.schema_url, "--max-examples=5", "--mode=positive", "--continue-on-failure") == snapshot_cli


def test_graphql_data_mismatch(ctx, cli, snapshot_cli):
    # The same defect on every list item and in every case is one finding with one line.
    sdl = ctx.graphql.write_sdl("type Book { title: String! } type Query { books: [Book!]! }")
    api = ctx.graphql.apps.canned_response({"data": {"books": [{"title": None}, {"title": None}]}})

    assert (
        cli.run(str(sdl), f"--url={api.base_url}", "--max-examples=5", "--mode=positive", "--continue-on-failure")
        == snapshot_cli
    )


@pytest.mark.parametrize(
    "factory", [graphql_bookstore.generic_id_pool, graphql_bookstore.non_id_pool], ids=["id-handles", "non-id-handles"]
)
def test_graphql_stateful_unique_inputs(ctx, cli, snapshot_cli, factory):
    # Scenarios repeat inputs that already passed; those steps are skipped, not crashed on.
    api = ctx.graphql.serve(factory())
    assert (
        cli.run(
            api.schema_url,
            "--phases=stateful",
            "--max-examples=20",
            "--mode=positive",
            "--generation-unique-inputs",
            "--seed=1",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("location", ["path", "query", "header", "cookie"])
def test_missing_content_and_schema(ctx, cli, location, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {"/foo": {"get": {"parameters": [{"name": "X-Foo", "in": location, "required": True}]}}}
    )
    assert cli.run(str(schema_path), "--max-examples=1", f"--url={api.base_url}/api") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_explicit_query_token_sanitization(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {"/api/failure": {"get": {}}},
        security=[{"api_key": []}],
        components={
            "securitySchemes": {
                "api_key": {
                    "type": "apiKey",
                    "name": "token",
                    "in": "query",
                },
            }
        },
    )
    token = "secret"
    result = cli.run_and_assert(
        str(schema_path),
        f"--url={api.base_url}",
        "-c not_a_server_error",
        config={"parameters": {"token": token}},
        exit_code=ExitCode.TESTS_FAILED,
    )
    assert result == snapshot_cli
    assert token not in result.stdout


def test_skip_not_negated_tests(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # See GH-1463
    # An operation with nothing to negate is skipped.
    assert cli.run(api.schema_url, "--mode", "negative") == snapshot_cli


def test_dont_skip_when_generation_is_possible(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--mode", "all") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_explicit_example_failure_output(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {
            "/api/failure": {
                "get": {
                    "parameters": [{"name": "key", "in": "query", "example": "foo", "schema": {"type": "string"}}],
                }
            },
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}", "--output-sanitize=false", "-c not_a_server_error")
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_curl_with_non_printable_characters(ctx, cli, snapshot_cli, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/bash")
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {
            "/api/failure": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "text/plain": {
                                "schema": {"type": "string"},
                                "example": "line1\nline2\ttab\x1fcontrol",
                            }
                        },
                    },
                }
            },
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}", "--output-sanitize=false", "-c not_a_server_error")
        == snapshot_cli
    )


# Stand-ins for `curl` that print the request body they receive
CURL_ECHO = {
    ShellType.BASH: 'curl() { while [ $# -gt 0 ]; do if [ "$1" = -d ]; then printf %s "$2"; shift; fi; shift; done; }',
    ShellType.FISH: "function curl; set -l i (contains -i -- -d $argv); printf %s $argv[(math $i + 1)]; end",
}


@pytest.mark.parametrize("shell", list(CURL_ECHO), ids=lambda shell: shell.value)
@pytest.mark.parametrize(
    "body",
    [
        "7\x92Y\x83",
        "line separator paragraph\x85next",
        "mixed\x1c\x85\U0009c8e5\x01​",
    ],
    ids=["c1-controls", "unicode-line-separators", "mixed-with-ascii-controls"],
)
def test_curl_reproduces_body_with_line_separator_characters(ctx, cli, monkeypatch, body, shell):
    executable = shutil.which(shell.value)
    if executable is None:
        pytest.skip(f"{shell.value} is not installed")
    monkeypatch.setenv("SHELL", f"/bin/{shell.value}")
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {
            "/api/failure": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"text/plain": {"schema": {"type": "string"}, "example": body}},
                    },
                }
            },
        }
    )
    result = cli.run(
        str(schema_path),
        f"--url={api.base_url}",
        "--phases=examples",
        "--output-sanitize=false",
        "-c status_code_conformance",
    )
    printed = result.stdout.split("Reproduce with:\n\n", 1)[1].split("\n\n", 1)[0]
    command = "\n".join(line.removeprefix("    ") for line in printed.split("\n"))
    # Paste the printed command into a real shell
    echoed = subprocess.run([executable, "-c", f"{CURL_ECHO[shell]}\n{command}"], capture_output=True, check=False)
    assert echoed.stderr == b""
    assert echoed.stdout == body.encode("utf-8")
    # Raw control characters in the terminal can be interpreted as escape sequences.
    assert command.isprintable()


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires more complex setup")
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_curl_with_non_printable_characters_unknown_shell(ctx, cli, snapshot_cli, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/unknown")
    api = ctx.openapi.apps.failure()
    schema_path = ctx.openapi.write_schema(
        {
            "/api/failure": {
                "post": {
                    "parameters": [
                        {
                            "name": "X-Custom",
                            "in": "header",
                            "schema": {"type": "string"},
                            "example": "test\x00value",
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "text/plain": {
                                "schema": {"type": "string"},
                                "example": "data\x1f",
                            }
                        },
                    },
                }
            },
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}", "--output-sanitize=false", "-c not_a_server_error")
        == snapshot_cli
    )


def test_skipped_on_no_explicit_examples(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # See GH-1323
    assert cli.run(api.schema_url, "--phases=examples") == snapshot_cli


def test_skipped_on_no_coverage_cases(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"allOf": [{"type": "string"}, {"type": "integer"}]}),
                }
            }
        }
    )
    assert cli.run_openapi_app(app, "--phases=coverage", "--mode=positive") == snapshot_cli


@pytest.fixture
def data_generation_check(ctx):
    return ctx.write_pymodule(
        """
@schemathesis.check
def data_generation_check(ctx, response, case):
    if case.meta.generation.mode:
        note("MODE: {}".format(case.meta.generation.mode.value))
"""
    )


def test_multiple_generation_modes(ctx, cli, data_generation_check):
    api = ctx.openapi.apps.payload()
    result = cli.run(
        "-c",
        "data_generation_check",
        "-c",
        "not_a_server_error",
        api.schema_url,
        "--max-examples=25",
        "--suppress-health-check=all",
        "--mode",
        "all",
        hooks=data_generation_check,
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert "MODE: positive" in result.stdout
    assert "MODE: negative" in result.stdout


@pytest.mark.parametrize(
    ("schema_path", "make_app"),
    (
        [
            (
                "openapi.json",
                lambda: openapi_basic.success().server,
            ),
            (
                "graphql",
                lambda: graphql_bookstore.books().server,
            ),
        ]
    ),
)
def test_wait_for_schema(cli, app_runner, schema_path, make_app):
    schema_url = app_runner.openapi_url(make_app(), path=f"/{schema_path}", delay=0.1)
    cli.run_and_assert(schema_url, "--wait-for-schema=30", "--max-examples=1", "--mode=positive")


@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows")
def test_wait_for_schema_not_enough(cli, snapshot_cli):
    with refusing_url() as url:
        assert cli.run(f"{url}/openapi.json", "--wait-for-schema=1", "--max-examples=1") == snapshot_cli


def test_wait_for_schema_retries_503(cli, ctx):
    api = ctx.openapi.apps.schema_unavailable(failures=2)
    cli.run_and_assert(api.schema_url, "--wait-for-schema=5", "--max-examples=1", "--mode=positive")


def test_wait_for_schema_503_exhausted(cli, snapshot_cli):
    app = Flask(__name__)

    @app.route("/openapi.json")
    def always_503():
        return jsonify({"error": "service unavailable"}), 503

    assert cli.run_openapi_app(app, "--wait-for-schema=1") == snapshot_cli


def test_rate_limit(ctx, cli):
    api = ctx.openapi.apps.success()
    start = time.perf_counter()
    result = cli.run(
        api.schema_url,
        "--rate-limit=1/s",
        "--phases=coverage",
        config={"phases": {"coverage": {"unexpected-methods": ["PUT", "POST"]}}},
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert len(api.requests) >= 3
    assert time.perf_counter() - start >= len(api.requests) - 1


@pytest.mark.parametrize("source", ["flag", "config"])
def test_invalid_tls_verify(ctx, cli, tmp_path, snapshot_cli, source):
    api = ctx.openapi.apps.failure()
    missing = tmp_path / "missing.pem"
    args = [api.schema_url.replace("http", "https")]
    if source == "flag":
        args.append(f"--tls-verify={missing}")
        config = None
    else:
        config = {"tls-verify": str(missing)}
    assert cli.run(*args, config=config) == snapshot_cli


@pytest.mark.parametrize("version", ["3.0.2", "3.1.0"])
def test_invalid_schema_with_disabled_validation(
    ctx, cli, openapi_3_schema_with_invalid_security, version, snapshot_cli
):
    api = ctx.openapi.apps.success()
    openapi_3_schema_with_invalid_security["openapi"] = version
    schema_path = ctx.makefile(openapi_3_schema_with_invalid_security)
    # The error message comes from JSON Schema.
    assert cli.run(str(schema_path), f"--url={api.base_url}/api") == snapshot_cli


def test_unresolvable_reference(ctx, cli, open_api_3_schema_with_recoverable_errors, snapshot_cli):
    api = ctx.openapi.apps.success()
    del open_api_3_schema_with_recoverable_errors["paths"]["/bar"]["get"]
    schema_path = ctx.makefile(open_api_3_schema_with_recoverable_errors)
    # The error message comes from JSON Schema.
    assert cli.run(str(schema_path), f"--url={api.base_url}/api") == snapshot_cli


def test_optional_parameter_with_unresolvable_reference(ctx, cli, snapshot_cli):
    # The operation stays testable; the dropped parameter is reported instead
    app = ctx.openapi.make_flask_app(
        {
            "/things": {
                "get": {
                    "parameters": [
                        ctx.openapi.parameter(
                            "query", "filter", {"$ref": "#/components/schemas/Missing"}, required=False
                        )
                    ],
                }
            }
        }
    )

    @app.route("/things")
    def things():
        return jsonify([])

    assert cli.run_openapi_app(app, "--max-examples=1") == snapshot_cli


def test_unresolvable_reference_in_response_schema(ctx, cli, snapshot_cli):
    # Only the unresolvable response goes unvalidated; the operation keeps running every other check
    app = ctx.openapi.make_flask_app(
        {
            "/things": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response({"type": "object"}),
                        "404": ctx.openapi.response(
                            {"$ref": "#/components/schemas/ExceptionResponse"},
                            description="Not Found",
                            media_type="*/*",
                        ),
                    }
                }
            }
        }
    )

    @app.route("/things")
    def things():
        return jsonify({"detail": "nope"}), 404

    assert cli.run_openapi_app(app, "--max-examples=1") == snapshot_cli


def test_required_body_with_unresolvable_reference(ctx, cli, snapshot_cli):
    # With no body schema, omitting the body is the only request the operation can be checked on.
    app = ctx.openapi.make_flask_app(
        {
            "/things": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"$ref": "#/components/schemas/Missing"}),
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        }
    )

    @app.route("/things", methods=["POST"])
    def things():
        if not request.get_data():
            return jsonify({"error": "body required"}), 400
        return jsonify([])

    assert cli.run_openapi_app(app, "--max-examples=1") == snapshot_cli


@pytest.mark.parametrize("version", ["2.0", "3.0.2", "3.1.0"])
def test_array_form_items_tuple_in_request_body(ctx, cli, version):
    # Pydantic v1 writes tuples as `items: [...]` even in Open API 3.1 schemas.
    prefix = "#/definitions" if version == "2.0" else "#/components/schemas"
    definitions = {
        "Config": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        "Update": {
            "type": "object",
            "properties": {
                "callbacks": {
                    "type": "array",
                    "items": [{"type": "string"}, {"$ref": f"{prefix}/Config"}],
                    "minItems": 2,
                    "maxItems": 2,
                }
            },
            "required": ["callbacks"],
        },
    }
    body_schema = {"$ref": f"{prefix}/Update"}
    if version == "2.0":
        route = "/api/update"
        operation = {"parameters": [ctx.openapi.parameter("body", "body", body_schema)]}
        extra = {"definitions": definitions}
    else:
        route = "/update"
        operation = {"requestBody": ctx.openapi.request_body(body_schema)}
        extra = {"components": {"schemas": definitions}}
    operation["responses"] = {"200": {"description": "OK"}}
    app = ctx.openapi.make_flask_app({"/update": {"post": operation}}, version=version, **extra)
    bodies = []

    @app.route(route, methods=["POST"])
    def update():
        bodies.append(request.get_json())
        return jsonify({})

    result = cli.run_openapi_app(app, "--max-examples=10", "--mode=positive", "--phases=coverage,fuzzing")
    assert "Schema Error" not in result.stdout
    assert bodies
    for body in bodies:
        first, second = body["callbacks"]
        assert isinstance(first, str), body
        assert isinstance(second, dict), body
        assert isinstance(second["url"], str), body


def test_required_body_with_one_unresolvable_media_type(ctx, cli, snapshot_cli):
    # A sibling media type that resolves keeps the operation in every phase
    app = ctx.openapi.make_flask_app(
        {
            "/things": {
                "post": {
                    "parameters": [ctx.openapi.parameter("query", "tag", {"type": "string"}, required=None)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}},
                                    "required": ["name"],
                                }
                            },
                            "application/xml": {"schema": {"$ref": "#/components/schemas/Missing"}},
                        },
                    },
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Bad Request"}},
                }
            }
        }
    )

    @app.route("/things", methods=["POST"])
    def things_with_xml():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
            return jsonify({"error": "invalid body"}), 400
        return jsonify([])

    assert cli.run_openapi_app(app, "--max-examples=1") == snapshot_cli


@pytest.mark.parametrize("value", ["true", "false"])
def test_output_sanitization(ctx, cli, hypothesis_max_examples, value):
    api = ctx.openapi.apps.failure()
    auth = "secret-auth"
    result = cli.run_and_assert(
        api.schema_url,
        f"--max-examples={hypothesis_max_examples or 5}",
        "--seed=1",
        f"-H Authorization: {auth}",
        f"--output-sanitize={value}",
        exit_code=ExitCode.TESTS_FAILED,
    )

    if value == "false":
        expected = f"curl -X GET -H 'Authorization: {auth}'"
    else:
        expected = "curl -X GET -H 'Authorization: [Filtered]'"
    assert expected in result.stdout


@pytest.mark.parametrize("override", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
def test_output_sanitization_via_config(ctx, cli, hypothesis_max_examples, enabled, override):
    api = ctx.openapi.apps.failure()
    auth = "secret-auth"
    args = ()
    if override:
        # Should differ from the config file
        if enabled:
            args = ("--output-sanitize=false",)
        else:
            args = ("--output-sanitize=true",)
    result = cli.run_and_assert(
        api.schema_url,
        f"--max-examples={hypothesis_max_examples or 5}",
        "--seed=1",
        f"-H Authorization: {auth}",
        *args,
        config={"output": {"sanitization": {"enabled": enabled}}},
        exit_code=ExitCode.TESTS_FAILED,
    )

    if override:
        if enabled:
            # Config enables sanitization, CLI disables it
            expected = f"curl -X GET -H 'Authorization: {auth}'"
        else:
            # Config disables sanitization, CLI enables it
            expected = "curl -X GET -H 'Authorization: [Filtered]'"
    elif enabled:
        # Config enables sanitization
        expected = "curl -X GET -H 'Authorization: [Filtered]'"
    else:
        # Config disables sanitization
        expected = f"curl -X GET -H 'Authorization: {auth}'"
    assert expected in result.stdout, result.stdout


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_multiple_failures_in_single_check(ctx, app_runner, cli, snapshot_cli):
    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "get": {"responses": {"default": ctx.openapi.response({"type": "integer"}, description="text")}},
            },
        }
    )
    app = Flask(__name__)

    @app.route("/success")
    def success():
        response = Response(b"{}")
        del response.headers["Content-Type"]
        return response

    base_url = app_runner.openapi_url(app, path="")
    assert cli.run(str(schema_path), f"--url={base_url}", "--checks=all", "--mode=positive") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_binary_payload(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/binary": {
                "get": {
                    "responses": {
                        "default": ctx.openapi.response(
                            {"type": "string", "format": "binary"},
                            description="text",
                            media_type="application/octet-stream",
                        )
                    }
                },
            },
        }
    )

    @app.route("/binary", methods=["GET"])
    def binary_handler():
        return Response(
            b"\xa7\xf5=\x18H\xc7\xff'\xf0\xeep\x06M-RX",
            status=500,
            content_type="application/octet-stream",
        )

    assert (
        cli.run_openapi_app(
            app,
            "--exclude-checks=positive_data_acceptance",
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_long_payload(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/long": {
                "get": {"responses": {"default": ctx.openapi.response({"type": "array"}, description="text")}},
            },
        }
    )

    @app.route("/long", methods=["GET"])
    def long_handler():
        return Response(
            json.dumps(["A"] * MAX_PAYLOAD_SIZE),
            status=500,
            content_type="application/json",
        )

    assert (
        cli.run_openapi_app(
            app,
            "--exclude-checks=positive_data_acceptance",
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Snapshot is inaccurate on Windows")
def test_multiple_errors(ctx, cli, snapshot_cli):
    schema_path = ctx.openapi.write_schema(
        {
            "/test": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/octet-stream": {
                                "examples": {
                                    "first": {
                                        "value": "FIRST",
                                    }
                                },
                                "schema": {"format": "binary", "type": "string"},
                            },
                            "application/zip": {
                                "examples": {
                                    "second": {
                                        "value": "SECOND",
                                    }
                                },
                                "schema": {"format": "binary", "type": "string"},
                            },
                        },
                        "required": True,
                    },
                    "responses": {"204": {"description": "Success."}},
                }
            }
        }
    )
    assert cli.run(str(schema_path), "--url=http://127.0.0.1:1") == snapshot_cli


def test_group_errors(ctx, cli, snapshot_cli):
    schema_path = ctx.openapi.write_schema(
        {
            "/test": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/x-json-smile": {
                                "schema": {
                                    "properties": {
                                        "user_id": {
                                            "example": 1,
                                            "type": "integer",
                                        },
                                    },
                                    "required": ["user_id"],
                                }
                            },
                            "application/x-csv": {
                                "schema": {
                                    "properties": {
                                        "user_id": {
                                            "example": 1,
                                            "type": "integer",
                                        },
                                    },
                                    "required": ["user_id"],
                                }
                            },
                        }
                    },
                    "responses": {"204": {"description": "Success."}},
                }
            }
        }
    )
    # Unexpected-method negatives need no body, so they would reach the unreachable URL and add a network error.
    assert (
        cli.run(
            str(schema_path),
            "--url=http://127.0.0.1:1",
            config={"phases": {"coverage": {"unexpected-methods": []}}},
        )
        == snapshot_cli
    )


def test_complex_urlencoded_example(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/test": {
                "post": {
                    "requestBody": {
                        "content": {
                            "invalid": {"schema": {"example": 1}},
                            "application/x-www-form-urlencoded": {
                                "schema": {
                                    "example": [
                                        {
                                            "tag": "0",
                                            "timestamp": "2016-04-07T19:39:18Z",
                                            "url": "http://127.0.0.1:8001",
                                        },
                                        {"tag": "1", "url": "http://127.0.0.1:8002"},
                                        {
                                            "tag": "2",
                                            "timestamp": "2016-04-07T19:39:18Z",
                                            "url": "http://127.0.0.1:8003",
                                        },
                                    ],
                                    "items": {
                                        "properties": {
                                            "closest": {
                                                "enum": ["either", "after", "before"],
                                                "type": "string",
                                            },
                                            "tag": {
                                                "type": "string",
                                            },
                                            "timestamp": {
                                                "type": "string",
                                            },
                                            "url": {"type": "string"},
                                        },
                                        "required": ["url"],
                                        "type": "object",
                                    },
                                    "type": "array",
                                }
                            },
                        }
                    },
                    "responses": {"204": {"description": "Success."}},
                }
            }
        }
    )
    assert (
        cli.run(str(schema_path), f"--url={api.base_url}/api", "--phases=examples", "--checks=not_a_server_error")
        == snapshot_cli
    )


@pytest.fixture
def custom_strings(ctx):
    return ctx.write_pymodule(
        """
@schemathesis.check
def custom_strings(ctx, response, case):
    if not isinstance(case.body, str):
        return
    try:
        case.body.encode("ascii")
    except Exception as exc:
        raise AssertionError(str(exc))
    assert "\\x00" not in case.body
"""
    )


def test_custom_strings(ctx, cli, hypothesis_max_examples, custom_strings):
    api = ctx.openapi.apps.plain_text_body()
    result = cli.run(
        "-c",
        "custom_strings",
        "--generation-allow-x00=false",
        "--generation-codec=ascii",
        api.schema_url,
        f"--max-examples={hypothesis_max_examples or 100}",
        hooks=custom_strings,
    )
    assert result.exit_code == ExitCode.OK, result.stdout


@pytest.fixture
def verify_overrides(ctx):
    return ctx.write_pymodule(
        """
@schemathesis.check
def verify_overrides(ctx, response, case):
    if "key" in case.operation.path_parameters:
        assert case.path_parameters["key"] == "foo"
        assert "id" not in (case.query or {}), "`id` is present"
    if "id" in case.operation.query:
        assert case.query["id"] == "bar"
        assert "key" not in (case.path_parameters or {}), "`key` is present"
"""
    )


def test_parameter_overrides(ctx, cli, verify_overrides):
    api = ctx.openapi.apps.path_variable_and_custom_format()
    result = cli.run(
        "-c",
        "verify_overrides",
        "--phases=fuzzing",
        api.schema_url,
        hooks=verify_overrides,
        config={"parameters": {"key": "foo", "id": "bar"}},
    )
    assert result.exit_code == ExitCode.OK, result.stdout


@pytest.fixture
def verify_configured_headers(ctx):
    return ctx.write_pymodule(
        """
@schemathesis.hook
def before_call(ctx, case, kwargs):
    assert {key: case.headers.get(key) for key in ("User-Agent", "X-Key")} == {"User-Agent": "ok", "X-Key": "v"}
"""
    )


def test_configured_user_agent_in_case_headers_before_call(ctx, cli, snapshot_cli, verify_configured_headers):
    api = ctx.openapi.apps.success()
    assert (
        cli.run(
            "--phases=coverage,fuzzing",
            "--max-examples=1",
            api.schema_url,
            hooks=verify_configured_headers,
            config={"headers": {"User-Agent": "ok", "X-Key": "v"}},
        )
        == snapshot_cli
    )


def test_header_parameter_override_with_configured_headers(ctx, cli):
    api = ctx.openapi.apps.header_constraint_bug()
    cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--mode=positive",
        "--max-examples=5",
        config={"headers": {"X-Custom": "value"}, "parameters": {"X-Token": "ABCDEFGH"}},
    )
    assert {
        (request.headers.get("X-Token"), request.headers.get("X-Custom"))
        for request in api.requests
        if request.path.startswith("/api/")
    } == {("ABCDEFGH", "value")}


@pytest.mark.parametrize(
    ["location", "sent", "expected"],
    [
        ("path", lambda request: request.path, "/api/users/role,admin"),
        ("query", lambda request: request.query.get("filter"), "role,admin"),
        ("header", lambda request: request.headers.get("Filter"), "role,admin"),
    ],
    ids=["path", "query", "header"],
)
def test_object_parameter_override_serialized_by_style(ctx, cli, location, sent, expected):
    path = "/api/users/{filter}" if location == "path" else "/api/users"
    filter_schema = {"type": "object", "properties": {"role": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            path: {
                "get": {
                    "parameters": [
                        {"name": "filter", "in": location, "required": True, "explode": False, "schema": filter_schema}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    @app.route("/api/users", defaults={"value": None})
    @app.route("/api/users/<value>")
    def users(value):
        return jsonify({})

    api = ctx.openapi.serve(app)
    cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--mode=positive",
        "--max-examples=10",
        config={"parameters": {f"{location}.filter": {"role": "admin"}}},
    )
    assert {sent(request) for request in api.requests if request.path.startswith("/api/")} == {expected}


def _serve_exploded_filter(ctx):
    filter_schema = {"type": "object", "properties": {"role": {"type": "string"}, "active": {"type": "string"}}}
    app = ctx.openapi.make_flask_app(
        {
            "/api/users": {
                "get": {
                    "parameters": [{"name": "filter", "in": "query", "required": True, "schema": filter_schema}],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    @app.route("/api/users")
    def users():
        return jsonify({})

    return ctx.openapi.serve(app)


def test_exploded_object_query_parameter_override_replaces_parameter(ctx, cli):
    api = _serve_exploded_filter(ctx)
    cli.run(
        api.schema_url,
        "--phases=coverage,fuzzing",
        "--max-examples=10",
        config={"parameters": {"query.filter": {"role": "admin", "active": "true"}}},
    )
    assert {
        tuple(sorted(request.raw_query.split("&"))) for request in api.requests if request.path.startswith("/api/")
    } == {("active=true", "role=admin")}


def test_partial_exploded_object_override_sends_no_generated_properties_in_coverage(ctx, cli):
    api = _serve_exploded_filter(ctx)
    cli.run(api.schema_url, "--phases=coverage", config={"parameters": {"query.filter": {"role": "admin"}}})
    assert {request.raw_query for request in api.requests if request.path.startswith("/api/")} == {"role=admin"}


@pytest.mark.parametrize(
    ["args", "config"],
    (
        (
            ("--max-redirects=5",),
            {},
        ),
        (
            (),
            {"max-redirects": 5},
        ),
        (
            ("--max-redirects=0",),
            {},
        ),
    ),
)
def test_max_redirects(cli, app_runner, ctx, snapshot_cli, args, config):
    raw_schema = {
        "openapi": "3.0.0",
        "info": {"title": "Redirect Test", "version": "1.0.0"},
        "paths": {
            "/redirect": {
                "get": {
                    "responses": {
                        "302": {"description": "Redirect"},
                        "200": {
                            "description": "Success",
                        },
                    },
                }
            }
        },
    }

    app = ctx.openapi.make_flask_app_from_schema(raw_schema)

    @app.route("/redirect", methods=["GET"])
    def redirect_endpoint():
        # Infinite loop
        return redirect(url_for("redirect_endpoint"), code=302)

    assert (
        cli.run(
            "--phases=fuzzing",
            "--max-examples=1",
            app_runner.openapi_url(app),
            *args,
            config=config,
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_cross_host_redirect_not_followed(cli, app_runner, ctx, snapshot_cli, host):
    third_party = Flask("third_party")
    third_party_requests = []

    @third_party.route("/authorize")
    def authorize():
        third_party_requests.append(request.url)
        return jsonify({})

    third_party_port = app_runner.run_flask_app(third_party)
    app = ctx.openapi.make_flask_app(
        {"/redirect": {"get": {}}},
    )

    @app.route("/redirect")
    def redirect_endpoint():
        return Response(status=303, headers={"Location": f"http://{host}:{third_party_port}/authorize"})

    assert (
        cli.run_openapi_app(app, "--phases=fuzzing", "--max-examples=1", "--checks=status_code_conformance")
        == snapshot_cli
    )
    assert third_party_requests == []


@pytest.mark.parametrize("location", ["absolute", "relative"])
def test_same_host_redirect_followed(cli, ctx, location):
    target_requests = []
    app = ctx.openapi.make_flask_app(
        {"/redirect": {"get": {}}},
    )

    @app.route("/redirect")
    def redirect_endpoint():
        return redirect(url_for("target", _external=location == "absolute"), code=303)

    @app.route("/target")
    def target():
        target_requests.append(request.method)
        return jsonify({})

    result = cli.run_openapi_app(app, "--phases=fuzzing", "--max-examples=1", "--checks=status_code_conformance")
    assert result.exit_code == ExitCode.OK, result.stdout
    assert target_requests == ["GET"]


def test_documented_redirect_not_followed(cli, ctx):
    target_requests = []
    app = ctx.openapi.make_flask_app(
        {"/redirect": {"get": {"responses": {"302": {"description": "Found"}}}}},
    )

    @app.route("/redirect")
    def redirect_endpoint():
        return redirect(url_for("target"), code=302)

    @app.route("/target")
    def target():
        target_requests.append(request.method)
        return jsonify({}), 404

    result = cli.run_openapi_app(app, "--phases=fuzzing", "--max-examples=1", "--checks=status_code_conformance")
    assert result.exit_code == ExitCode.OK, result.stdout
    assert target_requests == []


@pytest.fixture
def no_null_bytes(ctx):
    return ctx.write_pymodule(
        r"""
@schemathesis.check
def no_null_bytes(ctx, response, case):
    assert "\x00" not in case.headers.get("X-KEY", {})
"""
    )


def test_null_byte_in_header_probe(ctx, cli, snapshot_cli, no_null_bytes):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/success": {
                "get": {
                    "parameters": [ctx.openapi.parameter("header", "X-KEY", {"type": "string"})],
                }
            }
        }
    )
    assert (
        cli.run(
            str(schema_path),
            "-c",
            "no_null_bytes",
            f"--url={api.base_url}/api",
            "--max-examples=1",
            hooks=no_null_bytes,
        )
        == snapshot_cli
    )


def test_slow_probe_response_does_not_adapt_generation(ctx, cli):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{name}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "name", {"type": "string", "enum": ["\\"]})],
                }
            }
        }
    )
    names = []
    release = threading.Event()

    @app.before_request
    def block_probes():
        if "X-Schemathesis-Probe" in request.headers:
            release.wait()

    @app.route("/items/<path:name>")
    def items(name):
        names.append(name)
        return jsonify({})

    # Only probes have to time out; the test request gets a longer timeout to stay clear of slow runners.
    try:
        lines = cli.run_openapi_app(
            app,
            "--phases=fuzzing",
            "--max-examples=1",
            config={
                "request-timeout": 0.2,
                "operations": [{"include-name": "GET /items/{name}", "request-timeout": 10}],
            },
        ).stdout.splitlines()
    finally:
        release.set()
    assert [line.strip() for line in lines if "✘" in line] == []
    assert set(names) == {"\\"}


def test_probe_waits_as_long_as_test_requests_by_default(ctx, cli):
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})

    @app.before_request
    def delay_probe():
        if "X-Schemathesis-Probe-Null" in request.headers:
            time.sleep(3)

    lines = cli.run_openapi_app(app, "--phases=examples").stdout.splitlines()
    assert [line.split() for line in lines if "NULL byte" in line] == [
        ["Supports", "NULL", "byte", "in", "headers:", "✓"]
    ]


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="Error message is different")
def test_malformed_schema(testdir, cli, snapshot_cli, ctx):
    api = ctx.openapi.apps.success()
    schema_path = testdir.makefile(
        ".json",
        schema="""
{
   "swagger": "2.0"
}
}
    """,
    )
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", "--max-examples=1") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Fails on Windows due to recursion")
def test_recursive_reference_error_message(ctx, cli, schema_with_recursive_references, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.makefile(schema_with_recursive_references)
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", "--mode=positive") == snapshot_cli


def test_nullable_reference(ctx, cli, app_runner, snapshot_cli):
    paths = {
        "/test": {
            "get": {
                "parameters": [
                    ctx.openapi.parameter(
                        "query",
                        "q",
                        {
                            "$ref": "#/components/schemas/MessageStatus",
                            "nullable": True,
                        },
                        required=None,
                    )
                ],
                "responses": {"default": {"description": "Ok"}},
            }
        }
    }
    components = {"schemas": {"MessageStatus": {}}}
    schema = ctx.openapi.build_schema(paths, components=components)
    app = ctx.openapi.make_permissive_flask_app(schema)
    base_url = app_runner.openapi_url(app, path="")
    schema_path = ctx.openapi.write_schema(paths, components=components)
    assert cli.run(str(schema_path), f"--url={base_url}/api", "--mode=positive", "--phases=fuzzing") == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_reference_in_examples(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    schema_path = ctx.openapi.write_schema(
        {
            "/test": {
                "post": {
                    "parameters": [
                        {"$ref": "#components/parameters/metadata"},
                        {"$ref": "#components/parameters/applicationId"},
                    ]
                }
            }
        },
        components={
            "parameters": {
                "applicationId": {
                    "example": 0,
                    "name": "xd",
                    "in": "header",
                    "schema": {},
                },
                "metadata": {
                    "content": {"text/plain": {"schema": {"$ref": "t"}}},
                    "name": "xa",
                    "in": "header",
                },
            }
        },
    )
    assert cli.run(str(schema_path), f"--url={api.base_url}/api", "--phases=examples") == snapshot_cli


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="Traceback is different")
def test_unknown_schema_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.payload()
    module = ctx.write_pymodule(
        r"""
import schemathesis

@schemathesis.metric
def buggy(ctx):
    raise AssertionError("Something bad happen")
"""
    )
    assert (
        cli.run(
            api.schema_url,
            "--generation-maximize=buggy",
            "-c not_a_server_error",
            hooks=module,
        )
        == snapshot_cli
    )


def test_custom_cli_option(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    module = ctx.write_pymodule(
        r"""
from schemathesis import cli, engine


group = cli.add_group("My custom group")
group.add_option("--custom-counter", type=int)

group = cli.add_group("Another group", index=-1)
group.add_option("--custom-counter-2", type=int)

def gen():
    yield "first"
    yield "second"


@cli.handler()
class EventCounter(cli.EventHandler):
    def __init__(self, *args, **params):
        self.counter = params["custom_counter"] or 0

    def handle_event(self, ctx, event) -> None:
        self.counter += 1
        if isinstance(event, cli.LoadingFinished):
            ctx.add_initialization_line("Counter initialized!")
            ctx.add_initialization_line(gen())
        elif isinstance(event, engine.events.EngineFinished):
            ctx.add_summary_line(f"Counter: {self.counter}")
            ctx.add_summary_line(gen())
"""
    )
    assert (
        cli.run(
            api.schema_url,
            "--custom-counter=42",
            "--max-examples=1",
            hooks=module,
        )
        == snapshot_cli
    )


def test_custom_handler_report_listed_and_shutdown_error_keeps_exit_code(ctx, cli):
    # A reporter failing at shutdown must not mask the run's verdict.
    @schemathesis.cli.handler()
    class BrokenShutdown(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, events.EngineFinished):
                run_ctx.add_report("Schema coverage", "coverage.html")

        def shutdown(self, run_ctx) -> None:
            raise RuntimeError("oops")

    api = ctx.openapi.apps.success()
    result = cli.run(api.schema_url, "--max-examples=1")
    assert result.exit_code == ExitCode.OK, result.stdout
    assert "CLI Handler Error" in result.stdout
    lines = result.stdout.splitlines()
    start = lines.index("Reports:")
    assert lines[start : start + 2] == ["Reports:", "  - Schema coverage: coverage.html"]


def test_custom_handler_start_error(ctx, cli, snapshot_cli):
    shutdown_exit_codes = []

    @schemathesis.cli.handler()
    class BrokenStart(schemathesis.cli.EventHandler):
        def start(self, run_ctx) -> None:
            raise ValueError("broken start")

        def shutdown(self, run_ctx) -> None:
            shutdown_exit_codes.append(run_ctx.exit_code)

    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--max-examples=1") == snapshot_cli
    assert shutdown_exit_codes == [2]


@pytest.mark.parametrize(
    "is_failing_on",
    [
        lambda event: isinstance(event, schemathesis.cli.LoadingStarted),
        lambda event: isinstance(event, events.PhaseStarted) and event.phase.name == PhaseName.SETUP,
        lambda event: isinstance(event, events.ScenarioFinished) and event.status == Status.FAILURE,
        lambda event: isinstance(event, events.EngineFinished),
    ],
    ids=["loading-started", "setup-started", "failure-found", "last-event"],
)
def test_custom_handler_error_shows_results_so_far(ctx, cli, tmp_path, snapshot_cli, is_failing_on):
    @schemathesis.cli.handler()
    class BrokenHandler(schemathesis.cli.EventHandler):
        def start(self, run_ctx) -> None:
            run_ctx.add_report("Never written", tmp_path / "missing.txt")

        def handle_event(self, run_ctx, event) -> None:
            if is_failing_on(event):
                raise RuntimeError("oops")

    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            "--phases=fuzzing,stateful",
            "--max-examples=1",
            "--checks=not_a_server_error",
            f"--report-junit-path={tmp_path / 'junit.xml'}",
            f"--report-har-path={tmp_path / 'recording.har'}",
        )
        == snapshot_cli
    )


def test_custom_handler_error_on_schema_loading_error(cli, tmp_path, snapshot_cli):
    raise_on_event(events.FatalError, RuntimeError("oops"))
    schema_path = tmp_path / "schema.json"
    schema_path.write_text("[]", encoding="utf-8")
    assert cli.run(str(schema_path), f"--report-junit-path={tmp_path / 'junit.xml'}") == snapshot_cli


@pytest.mark.snapshot(replace_traceback=True)
def test_terminal_output_error_lists_reports(ctx, cli, tmp_path, snapshot_cli):
    def broken_lines():
        yield "First line"
        raise RuntimeError("oops")

    @schemathesis.cli.handler()
    class BrokenSummary(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, events.EngineFinished):
                run_ctx.add_summary_line(broken_lines())

    api = ctx.openapi.apps.success()
    assert (
        cli.run(
            api.schema_url,
            "--phases=fuzzing",
            "--max-examples=1",
            f"--report-junit-path={tmp_path / 'junit.xml'}",
        )
        == snapshot_cli
    )


def test_custom_handler_reads_statuses_before_the_schema_is_loaded(ctx, cli):
    statuses = []

    @schemathesis.cli.handler()
    class StatusReader(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            assert isinstance(run_ctx, schemathesis.cli.ExecutionContext)
            if isinstance(event, schemathesis.cli.LoadingStarted):
                statuses.append(
                    (
                        run_ctx.classify_status(404),
                        run_ctx.status_code_for(StatusClass.NOT_FOUND),
                        run_ctx.status_name(404),
                    )
                )

    api = ctx.openapi.apps.success()
    result = cli.run(api.schema_url, "--max-examples=1")
    assert result.exit_code == ExitCode.OK, result.stdout
    assert statuses == [(StatusClass.NOT_FOUND, 404, None)]


def test_unknown_name_in_cli_module():
    with pytest.raises(AttributeError, match="module 'schemathesis.cli' has no attribute 'EventHandlers'"):
        _ = schemathesis.cli.EventHandlers


@pytest.mark.parametrize(
    ["ordering_mode", "expected"],
    [
        pytest.param("none", ["GET /users/{id}", "DELETE /users/{id}", "POST /users", "GET /users"], id="none"),
        # auto mode: Layer 0 (sorted): GET /users, POST /users -> Layer 1: GET /users/{id} -> Layer 2: DELETE /users/{id}
        pytest.param("auto", ["POST /users", "GET /users", "GET /users/{id}", "DELETE /users/{id}"], id="auto"),
    ],
)
def test_operation_ordering(ctx, cli, ordering_mode, expected):
    spec = ctx.openapi.build_schema(
        {
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {
                        "200": ctx.openapi.response({"type": "object", "properties": {"id": {"type": "integer"}}})
                    },
                },
                "delete": {
                    "operationId": "deleteUser",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"204": {"description": "No Content"}},
                },
            },
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"id": {"type": "integer"}}}
                                }
                            },
                            "links": {
                                "GetUser": {
                                    "operationId": "getUser",
                                    "parameters": {"id": "$response.body#/id"},
                                },
                                "DeleteUser": {
                                    "operationId": "deleteUser",
                                    "parameters": {"id": "$response.body#/id"},
                                },
                            },
                        }
                    },
                },
                "get": {"operationId": "listUsers"},
            },
        },
        version="3.0.0",
    )
    app = Flask("schemathesis_test")

    @app.route("/openapi.json")
    def openapi_spec():
        return app.response_class(response=json.dumps(spec, sort_keys=False), status=200, mimetype="application/json")

    @app.route("/users/<int:user_id>", methods=["GET"])
    def get_user(user_id):
        return jsonify({"id": user_id})

    @app.route("/users/<int:user_id>", methods=["DELETE"])
    def delete_user(user_id):
        return "", 204

    @app.route("/users", methods=["GET", "POST"])
    def users():
        return jsonify({"success": True}), 200 if request.method == "GET" else 201

    module = ctx.write_pymodule(
        """
from schemathesis import cli, engine

@cli.handler()
class OperationOrderTracker(cli.EventHandler):
    def __init__(self, *args, **params):
        self.operations = []

    def handle_event(self, ctx, event):
        if isinstance(event, engine.events.ScenarioFinished):
            self.operations.append(event.label)
        elif isinstance(event, engine.events.EngineFinished):
            ctx.add_summary_line(f"OPERATION_ORDER: {','.join(self.operations)}")
        """
    )

    result = cli.run_openapi_app(
        app,
        "--max-examples=1",
        "--workers=1",
        "--continue-on-failure",
        "--phases=fuzzing",
        hooks=module,
        config={"phases": {"fuzzing": {"operation-ordering": ordering_mode}}},
    )

    for line in result.stdout.split("\n"):
        if line.startswith("OPERATION_ORDER:"):
            actual_order = line.split(":", 1)[1].strip().split(",")
            break
    else:
        raise AssertionError("OPERATION_ORDER marker not found in output")

    assert actual_order == expected, (
        f"Operation order mismatch for mode={ordering_mode}\nExpected: {expected}\nActual:   {actual_order}"
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires a more complex test setup")
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_rediscover_the_same_failure_in_different_phases_and_store_junit(ctx, cli, tmp_path, snapshot_cli):
    # See GH-2814
    api = ctx.openapi.apps.users_crud()
    report_dir = tmp_path / "reports"
    module = ctx.write_pymodule(
        r"""
@schemathesis.check
def always_fails(ctx, response, case):
    if case.operation.label == "GET /users/{user_id}":
        raise AssertionError("Failed!")
"""
    )
    assert (
        cli.run(
            api.schema_url,
            "-c",
            "always_fails",
            "--max-examples=1",
            f"--report-dir={report_dir}",
            f"--report-junit-path={report_dir}/junit.xml",
            "--report=junit",
            "--mode=positive",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("report", "message"),
    [
        ("html", "Could not create directory '{path}': Not a directory"),
        ("junit", "Could not create parent directory for '{path}': Not a directory"),
    ],
)
def test_unwritable_report_dir_names_option_and_full_path(ctx, cli, tmp_path, report, message):
    api = ctx.openapi.apps.success()
    parent = tmp_path / "file"
    parent.write_text("", encoding="utf-8")

    result = cli.run(api.schema_url, f"--report={report}", f"--report-dir={parent / 'y'}")

    assert result.exit_code == 2
    path = str(parent / "y" / f"{report}-TIMESTAMP{'.xml' if report == 'junit' else ''}")
    assert re.sub(r"\d{8}T\d{6}Z", "TIMESTAMP", result.stderr) == (
        "Usage: schemathesis run [OPTIONS] LOCATION\n"
        "Try 'schemathesis run --help' for help.\n\n"
        f"Error: Invalid value for '--report-dir': {message.format(path=path)}\n"
    )


STOP_LISTENING = """
import socket


def stop_listening(server):
    # `shutdown` refuses the next connection right away. Closing instead keeps completing handshakes for up to
    # a second and resetting them, which reads as a crash rather than an outage - but macOS rejects `shutdown`
    # on a listening socket, so closing is the only option there.
    try:
        server.socket.shutdown(socket.SHUT_RDWR)
    except OSError:
        server.socket.close()
"""


CRASHING_SERVER = (
    STOP_LISTENING
    + """
import json
import os
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = os.environ["CRASH_MODE"]
# Distinct bodies that got a response before a large one may crash the server; the outage report lists each body once.
CRASH_AFTER = int(os.environ.get("CRASH_AFTER", "0"))
# The largest size that never crashes the server.
SAFE_SIZE = int(os.environ.get("SAFE_SIZE", "50000"))
ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Crashing server", "version": "1.0.0"},
    "paths": {
        "/collections": {
            "post": {
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"size": {"type": "integer", "minimum": 0, "maximum": 100000}},
                                "required": ["size"],
                                "additionalProperties": False,
                            }
                        }
                    },
                },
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
                            "GetCollection": {
                                "operationId": "getCollection",
                                "parameters": {"id": "$response.body#/id"},
                            }
                        },
                    }
                },
            }
        },
        "/collections/{id}": {
            "get": {
                "operationId": "getCollection",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "responses": {"200": {"description": "OK"}},
            }
        },
        "/health": {"get": {"responses": {"200": {"description": "OK"}}}},
        "/points": {"get": {"responses": {"200": {"description": "OK"}}}},
    },
}
KILLED = False
RESTARTED = False
RESPONDED = set()


class Handler(BaseHTTPRequestHandler):
    if MODE == "keep-alive":
        protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.reset_after_crash()
        if self.path == "/openapi.json":
            self.send_json(200, SCHEMA)
        else:
            self.send_json(200, {"id": 1})

    def do_POST(self):
        global KILLED
        # Reading the body first keeps the reset after the client's last write, so it always sees the reset.
        payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.reset_after_crash()
        try:
            body = json.loads(payload)
        except ValueError:
            body = None
        size = body.get("size") if isinstance(body, dict) else None
        if KILLED or len(RESPONDED) < CRASH_AFTER or not isinstance(size, int) or size <= SAFE_SIZE:
            RESPONDED.add(payload)
            self.send_json(201, {"id": 1})
            return
        KILLED = True
        if MODE not in ("reset", "proxy"):
            # Stop listening before responding: the next request is refused, never queued.
            stop_listening(self.server)
        self.send_json(201, {"id": 1})
        if MODE == "refuse":
            os._exit(1)
        if MODE in ("flap", "keep-alive"):
            threading.Thread(target=self.server.shutdown).start()

    def handle(self):
        if KILLED and MODE == "proxy":
            # A port proxy in front of a dead process accepts every connection, reads the request, then resets it.
            # Reading the body too keeps the reset after the client's last write, so it always sees the reset.
            length = 0
            while (line := self.rfile.readline()) not in (b"\\r\\n", b"\\n", b""):
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"content-length":
                    length = int(value)
            self.rfile.read(length)
            self.rfile.close()
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()
            return
        super().handle()

    def reset_after_crash(self):
        global RESTARTED
        # The connection outlives the listening socket, so the next request is sent on it and gets no response.
        if KILLED and MODE == "keep-alive" and not RESTARTED:
            RESTARTED = True
            self.rfile.close()
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()
        # The process dies while this connection is queued: the client sees a reset, then refusals.
        if KILLED and MODE == "reset":
            stop_listening(self.server)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            os._exit(1)

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


server = ThreadingHTTPServer(ADDRESS, Handler)
try:
    server.serve_forever()
except OSError:
    # A closed listening socket ends the loop the same way an explicit shutdown does.
    pass
# Only a flapping server gets here: it listens again shortly after a request was refused.
server.server_close()
while not os.path.exists(os.environ["REFUSAL_MARKER"]):
    time.sleep(0.01)
time.sleep(0.2)
ThreadingHTTPServer(ADDRESS, Handler).serve_forever()
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.parametrize(
    "mode",
    ["refuse", "reset", "flap", "keep-alive", "proxy"],
    ids=["refused", "reset-then-refused", "back-after-refusal", "back-after-reset", "reset-by-proxy"],
)
@pytest.mark.snapshot(replace_reproduce_with=False)
@pytest.mark.usefixtures("short_restart_timeout", "long_outage_check")
def test_server_stops_accepting_connections(ctx, request, subprocess_runner, cli, snapshot_cli, tmp_path, mode):
    if mode in ("flap", "keep-alive"):
        request.getfixturevalue("long_outage_confirmation")
    marker = tmp_path / "refused"
    module = ctx.write_pymodule(
        f"""
from pathlib import Path

@schemathesis.hook
def after_network_error(context, case, request):
    Path({str(marker)!r}).touch()
"""
    )
    port = subprocess_runner.run_app(CRASHING_SERVER, env={"CRASH_MODE": mode, "REFUSAL_MARKER": str(marker)})
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=coverage,fuzzing",
            "--checks=not_a_server_error",
            "--mode=positive",
            "--max-examples=10",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_phase_statistic=True)
@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
@pytest.mark.usefixtures("short_restart_timeout")
def test_server_stops_accepting_connections_in_generated_phases(subprocess_runner, cli, snapshot_cli, phase):
    port = subprocess_runner.run_app(CRASHING_SERVER, env={"CRASH_MODE": "refuse", "CRASH_AFTER": "5"})
    result = cli.run(
        f"http://127.0.0.1:{port}/openapi.json",
        f"--phases={phase}",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--seed=1",
    )
    assert result == snapshot_cli
    assert "🚫 server stopped responding" in result.stdout.partition("ERRORS")[0]
    # Requests the dead server never responded to say nothing about the API.
    assert "errored" not in result.stdout.partition("Test cases:\n")[2], result.stdout
    # Generated bodies differ across Python versions; the listed request must still be the one that crashed it.
    assert int(re.findall(r"""'\{"size": (\d+)\}'""", result.stdout.split("before it went away:")[1])[0]) > 50000


RESTARTING_SERVER = (
    STOP_LISTENING
    + """
import json
import os
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
RESTART_DELAY = float(os.environ.get("RESTART_DELAY", "2"))
# Responds to the crashing request before going down, so the next request is refused instead of dropped.
RESPONDS_FIRST = "RESPONDS_FIRST" in os.environ
# Adds operations whose requests run at the same time; the first one crashes the server while the others are running.
REPORTS = int(os.environ.get("REPORTS", "0"))
ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
SIZE = {
    "type": "object",
    "properties": {"size": {"type": "integer", "minimum": 0, "maximum": 100000}},
    "required": ["size"],
    "additionalProperties": False,
}
OK = {"200": {"description": "OK"}}
LINKS = {
    name: {"operationId": name, "parameters": {"id": "$response.body#/id"}}
    for name in ("resizeCollection", "getCollection")
}
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Restarting server", "version": "1.0.0"},
    "paths": {
        "/collections": {"post": {"responses": {"201": {"description": "Created", "links": LINKS}}}},
        "/collections/{id}": {
            "put": {
                "operationId": "resizeCollection",
                "parameters": [ID],
                "requestBody": {"required": True, "content": {"application/json": {"schema": SIZE}}},
                "responses": OK,
            },
            "get": {"operationId": "getCollection", "parameters": [ID], "responses": OK},
        },
        **{
            f"/reports/{index}": {
                "get": {
                    "parameters": [{"name": "page", "in": "query", "schema": {"type": "integer"}}],
                    "responses": OK,
                }
            }
            for index in range(REPORTS)
        },
    },
}
crashes = 0
reports_sent = 0
running_reports = threading.Barrier(REPORTS or 1)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        global reports_sent
        if self.path == "/openapi.json":
            self.send_json(200, SCHEMA)
        elif self.path == "/crashes":
            self.send_json(200, crashes)
        elif self.path == "/reports":
            self.send_json(200, reports_sent)
        elif self.path.startswith("/reports/"):
            reports_sent += 1
            is_crashing = False
            if not crashes:
                # Requests waiting to be accepted during a crash are reset too, so all of them have to be running.
                running_reports.wait()
                is_crashing = self.path.startswith("/reports/0") and reports_sent > 10
                if is_crashing:
                    self.crash()
                running_reports.wait()
            if not is_crashing:
                self.send_json(200, {})
        else:
            # Broken only after a restart, so finding it proves that testing went on.
            self.send_json(500 if crashes else 200, {})

    def do_HEAD(self):
        self.send_json(200, None)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_json(201, {"id": 1})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if body["size"] <= 100:
            self.send_json(200, {})
        else:
            self.crash()

    def crash(self):
        global crashes
        crashes += 1
        stop_listening(self.server)
        if RESPONDS_FIRST:
            self.send_json(200, {})
        else:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()
        threading.Thread(target=self.server.shutdown).start()

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


while True:
    server = ThreadingHTTPServer(ADDRESS, Handler)
    server.serve_forever()
    server.server_close()
    time.sleep(RESTART_DELAY)
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_phase_statistic=True)
@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
def test_run_goes_on_after_a_crashed_server_restarts(subprocess_runner, cli, snapshot_cli, phase):
    port = subprocess_runner.run_app(RESTARTING_SERVER, env={"RESTART_DELAY": "4"})
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            f"--phases={phase}",
            "--checks=not_a_server_error",
            "--mode=positive",
            "--max-examples=50",
            "--seed=1",
        )
        == snapshot_cli
    )
    assert requests.get(f"http://127.0.0.1:{port}/crashes").json() == 1


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_phase_statistic=True)
def test_run_ends_when_a_server_crashes_after_responding(subprocess_runner, cli, snapshot_cli):
    # Nothing tells which operation to stop testing, so going on would crash the server again and again.
    port = subprocess_runner.run_app(RESTARTING_SERVER, env={"RESPONDS_FIRST": "1", "RESTART_DELAY": "6"})
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=stateful",
            "--checks=not_a_server_error",
            "--mode=positive",
            "--max-examples=50",
            "--seed=1",
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_requests_refused_during_a_restart_are_sent_again(subprocess_runner, cli):
    port = subprocess_runner.run_app(RESTARTING_SERVER, env={"REPORTS": "3"})
    result = cli.run(
        f"http://127.0.0.1:{port}/openapi.json",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--max-examples=30",
        "--workers=3",
        "--include-path-regex=^/reports/",
    )
    assert "Network Error: 1" in result.stdout, result.stdout
    assert " GET /reports/0 _" in result.stdout, result.stdout
    assert requests.get(f"http://127.0.0.1:{port}/crashes").json() == 1
    # The other two operations are still tested in full.
    assert requests.get(f"http://127.0.0.1:{port}/reports").json() >= 60


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.parametrize(
    ("command", "restart_delay"),
    [
        (("run", "--phases=fuzzing", "--max-examples=50"), "0.5"),
        # The next operation starts later and has to find the server down.
        (("run", "--phases=fuzzing", "--max-examples=2"), "2.5"),
        (("run", "--phases=stateful", "--max-examples=50"), "0.5"),
        (("fuzz", "--max-time=3"), "0.5"),
    ],
    ids=["fuzzing", "fuzzing-next-operation", "stateful", "fuzz"],
)
@pytest.mark.usefixtures("long_outage_confirmation")
def test_crash_after_a_response_is_replayed(subprocess_runner, cli, command, restart_delay):
    port = subprocess_runner.run_app(RESTARTING_SERVER, env={"RESPONDS_FIRST": "1", "RESTART_DELAY": restart_delay})
    name, *options = command
    run = cli.main(
        name,
        f"http://127.0.0.1:{port}/openapi.json",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--seed=1",
        *options,
    )
    errors = run.stdout.partition("ERRORS")[2].partition("FAILURES")[0]
    # Every refused request is listed after the one that crashed the server.
    sizes = re.findall(r"""may have crashed it\n +curl -X PUT .*'\{"size": (\d+)\}'""", errors)
    case_ids = re.findall(r"^    st replay (\w+)$", errors, re.MULTILINE)
    assert (len(sizes), all(int(size) > 100 for size in sizes)) == (len(case_ids), True), run.stdout
    wait_for_port(port)
    crashes = requests.get(f"http://127.0.0.1:{port}/crashes").json()

    result = cli.main("replay", case_ids[0])

    assert "x FAILED" in result.stdout, result.stdout
    wait_for_port(port)
    assert requests.get(f"http://127.0.0.1:{port}/crashes").json() == crashes + 1


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.usefixtures("long_outage_confirmation")
def test_crash_on_a_request_that_is_refused_when_retried(subprocess_runner, cli):
    # The first attempt reached the server, so it can be the cause even though the last one was refused.
    # The retry follows a second after the crash and has to find the server down.
    port = subprocess_runner.run_app(RESTARTING_SERVER, env={"RESTART_DELAY": "4"})
    result = cli.main(
        "run",
        f"http://127.0.0.1:{port}/openapi.json",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--seed=1",
        "--max-examples=50",
        "--request-retries=1",
        "--no-shrink",
    )
    assert "Connection refused" in result.stdout, result.stdout
    assert "this or the next one may have crashed it" in result.stdout, result.stdout


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_fuzz_goes_on_after_a_crashed_server_restarts(subprocess_runner, cli):
    port = subprocess_runner.run_app(RESTARTING_SERVER)
    result = cli.main(
        "fuzz",
        f"http://127.0.0.1:{port}/openapi.json",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--max-time=30",
    )
    assert "Server error: 1" in result.stdout, result.stdout
    assert "stopped responding" not in result.stdout, result.stdout


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_phase_statistic=True)
@pytest.mark.usefixtures("short_restart_timeout")
def test_crash_found_before_the_outage_is_still_reported_per_operation(subprocess_runner, cli, snapshot_cli):
    # The reset that killed the server is this operation's finding; the refusals that follow are the run's.
    port = subprocess_runner.run_app(CRASHING_SERVER, env={"CRASH_MODE": "reset", "CRASH_AFTER": "5", "SAFE_SIZE": "0"})
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=fuzzing",
            "--checks=not_a_server_error",
            "--mode=positive",
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.parametrize(
    ("mode", "crasher_position", "errors", "cases"),
    [
        ("refuse", 0, "  🚫 Server Unavailable: 1", "N generated, N passed"),
        # The request the dying server resets is its operation's error, listed before the crasher unless they match.
        ("reset", 1, "  🚫 Network Error: 1\n  🚫 Server Unavailable: 1", "N generated, N passed, 1 errored"),
    ],
    ids=["refused", "reset-then-refused"],
)
@pytest.mark.usefixtures("short_restart_timeout")
def test_fuzz_stops_when_server_stops_accepting_connections(
    subprocess_runner, cli, mode, crasher_position, errors, cases
):
    port = subprocess_runner.run_app(CRASHING_SERVER, env={"CRASH_MODE": mode, "CRASH_AFTER": "5"})
    result = cli.main(
        "fuzz",
        f"http://127.0.0.1:{port}/openapi.json",
        "--checks=not_a_server_error",
        "--mode=positive",
        "--max-time=60",
    )
    assert "Stop reason: Server stopped responding" in result.stdout, result.stdout
    assert result.stdout.partition("Errors:\n")[2].partition("\n\n")[0] == errors, result.stdout
    summary = result.stdout.partition("Test cases:\n  ")[2].partition("\n")[0]
    assert re.sub(r"\d+ (generated|passed)", r"N \1", summary) == cases, result.stdout
    leading = result.stdout.split("before it went away:\n\n")[1].split("\n\n")[: crasher_position + 1]
    assert any(int(size) > 50000 for size in re.findall(r"""'\{"size": (\d+)\}'""", "\n".join(leading))), result.stdout


ERROR_THEN_GONE_SERVER = (
    STOP_LISTENING
    + """
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
SCHEMA = b'{"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {"/data": {"get": {"responses": {"200": {"description": "OK"}}}}}}'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/data":
            self.send(200, SCHEMA)
            return
        # Stop listening before responding: the next request is refused, never queued.
        stop_listening(self.server)
        threading.Thread(target=self.server.shutdown).start()
        self.send(500, b"{}")

    def send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


server = ThreadingHTTPServer(ADDRESS, Handler)
try:
    server.serve_forever()
except OSError:
    pass
threading.Event().wait()
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.usefixtures("short_restart_timeout")
def test_fuzz_reports_failure_received_right_before_the_server_went_away(subprocess_runner, cli):
    port = subprocess_runner.run_app(ERROR_THEN_GONE_SERVER)
    result = cli.main(
        "fuzz",
        f"http://127.0.0.1:{port}/openapi.json",
        "--checks=not_a_server_error",
        "--workers=1",
        "--max-time=20",
    )
    assert "Stop reason: Server stopped responding" in result.stdout, result.stdout
    assert "Server error" in result.stdout, result.stdout


ONE_SHOT_SERVER = (
    STOP_LISTENING
    + """
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "One shot", "version": "1.0.0"},
    "paths": {"/data": {"get": {"security": [{"bearerAuth": []}], "responses": {"200": {"description": "OK"}}}}},
    "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/openapi.json":
            self.send_json(SCHEMA)
            return
        if self.path.startswith("/data"):
            # Stop listening before responding: the next request is refused, never queued.
            stop_listening(self.server)
            threading.Thread(target=self.server.shutdown).start()
        self.send_json({"ok": True})

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


server = ThreadingHTTPServer(ADDRESS, Handler)
try:
    server.serve_forever()
except OSError:
    pass
# Stay up with nothing listening, so every further connection is refused rather than queued.
threading.Event().wait()
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_reproduce_with=False)
@pytest.mark.usefixtures("short_restart_timeout")
def test_case_with_response_survives_a_refused_check_request(subprocess_runner, cli, snapshot_cli):
    # `ignored_auth` sends its own request after the case gets a response; a refusal there must not drop the operation.
    port = subprocess_runner.run_app(ONE_SHOT_SERVER)
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=fuzzing",
            "--checks=ignored_auth",
            "--header",
            "Authorization: Bearer secret",
            "--max-examples=1",
            "--mode=positive",
        )
        == snapshot_cli
    )


DIES_AFTER_FIRST_OPERATION_SERVER = (
    STOP_LISTENING
    + """
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
PARAMETER = {"name": "q", "in": "query", "required": True, "schema": {"type": "integer"}, "example": 1}
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Dies after first operation", "version": "1.0.0"},
    "paths": {
        "/first": {"get": {"parameters": [PARAMETER], "responses": {"200": {"description": "OK"}}}},
        "/second": {"get": {"parameters": [PARAMETER], "responses": {"200": {"description": "OK"}}}},
    },
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/openapi.json":
            self.send_json(SCHEMA)
            return
        if not self.path.startswith("/first"):
            self.send_json({"ok": True})
            return
        # Stop listening before responding: the next request is refused, never queued.
        stop_listening(self.server)
        self.send_json({"ok": True})
        os._exit(1)

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


ThreadingHTTPServer(ADDRESS, Handler).serve_forever()
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.usefixtures("short_restart_timeout")
def test_operation_refused_on_its_first_request_is_skipped(subprocess_runner, cli, snapshot_cli):
    port = subprocess_runner.run_app(DIES_AFTER_FIRST_OPERATION_SERVER)
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=examples",
            "--checks=not_a_server_error",
            "--workers=1",
        )
        == snapshot_cli
    )


SLOW_AND_DYING_SERVER = (
    STOP_LISTENING
    + """
import json
import os
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
PROXY = os.environ.get("PROXY") == "1"
PARAMETER = {"name": "q", "in": "query", "required": True, "schema": {"type": "integer"}}
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Slow and dying", "version": "1.0.0"},
    "paths": {
        "/slow": {"get": {"parameters": [PARAMETER], "responses": {"200": {"description": "OK"}}}},
        "/kill": {"get": {"parameters": [PARAMETER], "responses": {"200": {"description": "OK"}}}},
    },
}
killed = threading.Event()
slow_started = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle(self):
        if PROXY and killed.is_set():
            # A port proxy in front of a dead process may also read the request and close without a response.
            while self.rfile.readline() not in (b"\\r\\n", b"\\n", b""):
                pass
            return
        super().handle()

    def reset(self):
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

    def do_GET(self):
        if self.path == "/openapi.json":
            self.send_json(SCHEMA)
            return
        if self.path.startswith("/slow"):
            # Hold this worker's request open until well past the outage and its confirmation probe.
            slow_started.set()
            killed.wait(timeout=10)
            if PROXY:
                # The proxy drops this connection too, but only once the outage is already confirmed.
                time.sleep(2)
                self.reset()
                return
            time.sleep(5)
            self.send_json({"ok": True})
            return
        if self.path.startswith("/kill") and not killed.is_set():
            # Stop listening before responding: the next request is refused, never queued. The slow request
            # is served by then, so the outage cannot reset it while it still waits to be accepted.
            slow_started.wait(timeout=10)
            if not PROXY:
                stop_listening(self.server)
                threading.Thread(target=self.server.shutdown).start()
            killed.set()
        self.send_json({"ok": True})

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


server = ThreadingHTTPServer(ADDRESS, Handler)
try:
    server.serve_forever()
except OSError:
    pass
# Stay up with nothing listening, so every further connection is refused rather than queued.
threading.Event().wait()
"""
)


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.parametrize(
    ("phase", "extra"),
    [("fuzzing", ("--mode=positive", "--max-examples=5")), ("coverage", ())],
    ids=["fuzzing", "coverage"],
)
@pytest.mark.usefixtures("short_restart_timeout")
def test_workers_share_one_outage_verdict(subprocess_runner, cli, snapshot_cli, phase, extra):
    # The worker still waiting on a response stops with the run instead of reporting its own refusal.
    port = subprocess_runner.run_app(SLOW_AND_DYING_SERVER)
    result = cli.run(
        f"http://127.0.0.1:{port}/openapi.json",
        f"--phases={phase}",
        "--checks=not_a_server_error",
        "--workers=2",
        *extra,
    )
    assert result == snapshot_cli
    # Generated queries differ across Python versions; the request still in flight must still lead the list.
    reported = result.stdout.split("before it went away:")[1]
    assert reported.index("/slow") < reported.index("/kill")


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.usefixtures("short_restart_timeout", "long_outage_check")
def test_workers_reset_after_the_outage_report_no_error_of_their_own(subprocess_runner, cli, snapshot_cli):
    port = subprocess_runner.run_app(SLOW_AND_DYING_SERVER, env={"PROXY": "1"})
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=fuzzing",
            "--checks=not_a_server_error",
            "--workers=2",
            "--mode=positive",
            "--max-examples=5",
        )
        == snapshot_cli
    )


RESETTING_SERVER = """
import json
import os
import socket
import ssl
import struct
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import urlsplit

MODE = os.environ["RESET_MODE"]
# Killed by its very first request, the server never responds to one that could prove it was up.
PATHS = ["/reset"] if MODE == "kill" else ["/ok", "/reset"]
SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "Resetting server", "version": "1.0.0"},
    "paths": {path: {"get": {"responses": {"200": {"description": "OK"}}}} for path in PATHS},
}
RESETS = 0


def reset(connection):
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        global RESETS
        # A proxy receives the absolute URL of the target.
        path = urlsplit(self.path).path
        # Twice, since a request dropped on a reused connection is sent once more.
        if path == "/reset" and RESETS < 2:
            RESETS += 1
            if MODE == "kill":
                # The process dies mid-request: this connection is reset, every later one is refused.
                self.server.socket.close()
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                os._exit(1)
            # The socket is only released once the handler's reader lets go of it.
            self.rfile.close()
            if MODE == "tls":
                # TLS reports a reset as a reset or as a closed connection depending on timing; a clean close does not.
                self.connection.close()
            else:
                reset(self.connection)
            if MODE == "busy" and RESETS == 2:
                # Single-threaded: new connections wait in the backlog, with no response, while the worker restarts.
                time.sleep(5)
            return
        body = json.dumps(SCHEMA if path == "/openapi.json" else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass


class TlsServer(ThreadingHTTPServer):
    def get_request(self):
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(os.environ["CERT_PATH"])
        while True:
            connection, address = self.socket.accept()
            # Anything but a TLS handshake is dropped without a word.
            if connection.recv(1, socket.MSG_PEEK) == b"\\x16":
                return context.wrap_socket(connection, server_side=True), address
            connection.close()


ADDRESS = ("127.0.0.1", int(os.environ["PORT"]))
if MODE == "never-started":
    # A port proxy with nothing behind it: every connection is accepted, then reset.
    listener = socket.create_server(ADDRESS)
    while True:
        connection = listener.accept()[0]
        # After the request, so the reset never lands while the connection is still being set up.
        connection.recv(65536)
        reset(connection)
server_class = {"busy": HTTPServer, "tls": TlsServer}.get(MODE, ThreadingHTTPServer)
server_class(ADDRESS, Handler).serve_forever()
"""


def run_resetting_server(subprocess_runner, mode, **env):
    port = subprocess_runner.run_app(RESETTING_SERVER, env={"RESET_MODE": mode, **env}, wait_for_server=False)
    wait_for_port(port)
    return port


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.parametrize("mode", ["alive", "busy"], ids=["still-responding", "still-holding-connections"])
def test_reset_by_a_live_server_is_not_an_outage(subprocess_runner, cli, snapshot_cli, mode):
    port = run_resetting_server(subprocess_runner, mode)
    assert cli.run(f"http://127.0.0.1:{port}/openapi.json", "--phases=examples,fuzzing") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_reset_by_a_tls_server_dropping_plaintext_is_not_an_outage(subprocess_runner, cli, snapshot_cli, tmp_path):
    cert_path = tmp_path / "server.pem"
    trustme.CA().issue_cert("127.0.0.1").private_key_and_cert_chain_pem.write_to_path(str(cert_path))
    port = run_resetting_server(subprocess_runner, "tls", CERT_PATH=str(cert_path))
    assert (
        cli.run(f"https://127.0.0.1:{port}/openapi.json", "--phases=examples,fuzzing", "--tls-verify=false")
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_reset_by_a_configured_proxy_is_not_an_outage(ctx, subprocess_runner, cli, snapshot_cli):
    # The API is reachable only through the proxy, so a direct probe cannot tell anything about it.
    port = run_resetting_server(subprocess_runner, "proxy")
    schema_path = ctx.openapi.write_schema(
        {path: {"get": {"responses": {"200": {"description": "OK"}}}} for path in ("/ok", "/reset")}
    )
    assert (
        cli.run(
            str(schema_path),
            "--url=http://api.invalid",
            f"--proxy=http://127.0.0.1:{port}",
            "--phases=examples,fuzzing",
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_app_never_started_behind_a_port_proxy_is_not_an_outage(ctx, subprocess_runner, cli, snapshot_cli):
    port = run_resetting_server(subprocess_runner, "never-started")
    schema_path = ctx.openapi.write_schema(
        {path: {"get": {"responses": {"200": {"description": "OK"}}}} for path in ("/ok", "/reset")}
    )
    assert cli.run(str(schema_path), f"--url=http://127.0.0.1:{port}", "--phases=examples,fuzzing") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.usefixtures("short_restart_timeout")
def test_server_killed_by_its_first_request_is_an_outage(subprocess_runner, cli, snapshot_cli):
    port = run_resetting_server(subprocess_runner, "kill")
    result = cli.run(f"http://127.0.0.1:{port}/openapi.json", "--phases=examples,fuzzing")
    assert result == snapshot_cli
    assert "/reset" in result.stdout.split("before it went away:")[1]


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_reproduce_with=False, replace_traceback=True)
@pytest.mark.usefixtures("short_restart_timeout")
def test_operation_keeps_its_own_error_when_the_server_goes_away(ctx, subprocess_runner, cli, snapshot_cli):
    port = subprocess_runner.run_app(ONE_SHOT_SERVER)
    module = ctx.write_pymodule(
        """
@schemathesis.check
def boom(ctx, response, case):
    raise ValueError("check blew up")
"""
    )
    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=fuzzing",
            "--checks=boom",
            "--header",
            "Authorization: Bearer secret",
            "--max-examples=2",
            "--mode=positive",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_reproduce_with=False)
def test_app_crash(subprocess_runner, cli, snapshot_cli):
    app = """
import os
from flask import Flask, jsonify

app = Flask(__name__)

raw_schema = {
    "openapi": "3.0.0",
    "info": {"title": "Crash Test", "version": "1.0.0"},
    "paths": {"/crash": {"get": {"responses": {"200": {"description": "Won't return"}}}}},
}

@app.route("/openapi.json")
def openapi():
    return jsonify(raw_schema)

@app.get("/crash")
def crash():
    os._exit(1)

if __name__ == "__main__":
    port = int(os.environ["PORT"])
    app.run(host="127.0.0.1", port=port, debug=False)
"""

    port = subprocess_runner.run_app(app)

    assert cli.run(f"http://127.0.0.1:{port}/openapi.json", "--phases=coverage", "--tls-verify=false") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_reproduce_with=False)
@pytest.mark.usefixtures("short_restart_timeout")
def test_partial_response(subprocess_runner, cli, snapshot_cli):
    app = """
import os
import sys
from flask import Flask, jsonify, Response
import time

app = Flask(__name__)

raw_schema = {
    "openapi": "3.0.0",
    "info": {"title": "Partial Response Test", "version": "1.0.0"},
    "paths": {"/crash": {"get": {"responses": {"200": {"description": "Won't return"}}}}},
}

@app.route("/openapi.json")
def openapi():
    return jsonify(raw_schema)

@app.get("/crash")
def crash():
    def generate():
        yield '{"partial":'
        sys.stdout.flush()
        # Force connection reset while client expects more data
        os._exit(1)

    return Response(generate(), mimetype='application/json')

if __name__ == "__main__":
    port = int(os.environ["PORT"])
    app.run(host="127.0.0.1", port=port, debug=False)
"""

    port = subprocess_runner.run_app(app)

    assert cli.run(f"http://127.0.0.1:{port}/openapi.json", "--tls-verify=false") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
@pytest.mark.snapshot(replace_reproduce_with=False, replace_phase_statistic=True)
@pytest.mark.usefixtures("short_restart_timeout")
def test_stateful_crash(subprocess_runner, cli, snapshot_cli):
    app = (
        STOP_LISTENING
        + """
import os
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

app = Flask(__name__)

raw_schema = {
    "openapi": "3.0.0",
    "info": {"title": "Stateful Crash Test", "version": "1.0.0"},
    "paths": {
        "/users": {
            "post": {
                "summary": "Create user",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"name": {"type": "string", "enum": ["alice"]}},
                                "required": ["name"]
                            }
                        }
                    }
                },
                "responses": {
                    "201": {
                        "description": "User created",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"id": {"type": "integer"}},
                                    "required": ["id"]
                                }
                            }
                        },
                        "links": {
                            "GetUserById": {
                                "operationId": "getUserById",
                                "parameters": {"id": "$response.body#/id"}
                            }
                        }
                    }
                }
            }
        },
        "/users/{id}": {
            "get": {
                "operationId": "getUserById",
                "summary": "Get user by ID",
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"}
                    }
                ],
                "responses": {
                    "200": {
                        "description": "User details",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "integer"},
                                        "name": {"type": "string"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@app.route("/openapi.json")
def openapi():
    return jsonify(raw_schema)

@app.route("/users", methods=["POST"])
def create_user():
    return jsonify({"id": 123}), 201

@app.route("/users/<int:user_id>", methods=["GET"])
def get_user(user_id):
    # Crash during stateful testing when following the link. A dying server could still accept the request sent again.
    stop_listening(server)
    os._exit(1)

if __name__ == "__main__":
    server = make_server("127.0.0.1", int(os.environ["PORT"]), app, threaded=True)
    server.serve_forever()
"""
    )

    port = subprocess_runner.run_app(app)

    assert (
        cli.run(
            f"http://127.0.0.1:{port}/openapi.json",
            "--phases=stateful",
            "--tls-verify=false",
            "-c not_a_server_error",
            "--max-examples=1",
            "--mode=positive",
        )
        == snapshot_cli
    )


def test_request_retries_option(cli, ctx, snapshot_cli):
    # The server drops the first 2 /users connections, so the run passes only with --request-retries=2.
    paths = {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}}
    spec_bytes = json.dumps(ctx.openapi.build_schema(paths)).encode()
    attempt = [0]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.close_connection = True
            if self.path == "/openapi.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(spec_bytes)))
                self.end_headers()
                self.wfile.write(spec_bytes)
            elif self.path.startswith("/users"):
                attempt[0] += 1
                if attempt[0] > 2:
                    body = b"[]"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                # Otherwise close without a response, which the client retries.
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert (
            cli.run(
                f"http://127.0.0.1:{port}/openapi.json",
                "--request-retries=2",
                "--max-examples=1",
                "--checks=response_schema_conformance",
            )
            == snapshot_cli
        )
    finally:
        server.shutdown()


# `GET /beta` is skipped because its phases are disabled; the examples-phase reason belongs to tested `GET /alpha`.
def test_skip_reasons_not_borrowed_from_tested_operations(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/alpha": {"get": {}},
            "/beta": {"get": {}},
        }
    )

    @app.route("/alpha")
    def alpha():
        return jsonify({})

    @app.route("/beta")
    def beta():
        return jsonify({})

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=1",
            config={
                "phases": {"coverage": {"enabled": False}, "stateful": {"enabled": False}},
                "operations": [
                    {
                        "include-name": "GET /beta",
                        "phases": {"examples": {"enabled": False}, "fuzzing": {"enabled": False}},
                    }
                ],
            },
        )
        == snapshot_cli
    )


def test_repeated_phase_keeps_its_executed_status():
    # Under `--max-time`, a later cycle with no budget must not mark a phase that already ran as never run.
    ctx = ExecutionContext(config=SchemathesisConfig().projects.get_default())
    phase = Phase(name=PhaseName.STATEFUL_TESTING, is_enabled=True, skip_reason=None)
    for status in (Status.SUCCESS, Status.SKIP):
        ctx.on_event(events.PhaseFinished(phase=phase, status=status, payload=None))

    assert ctx.phases[PhaseName.STATEFUL_TESTING][0] == Status.SUCCESS


@pytest.mark.parametrize(
    ("version", "extra", "args", "config"),
    [
        ("3.0.2", {"servers": [{"url": "/api"}]}, ["--origin={base_url}"], None),
        ("2.0", {"basePath": "/api"}, ["--origin={base_url}"], None),
        ("3.0.2", {"servers": [{"url": "/api"}]}, [], {"origin": "{base_url}"}),
        (
            "3.0.2",
            {"servers": [{"url": "/api"}]},
            ["--origin={base_url}"],
            {"base-url": "http://127.0.0.1:1/nope"},
        ),
        ("3.0.2", {"servers": [{"url": "/nope"}]}, ["--url={base_url}/api"], {"origin": "{base_url}"}),
    ],
    ids=[
        "openapi-3",
        "swagger-2",
        "origin-from-config",
        "origin-overrides-config-base-url",
        "url-overrides-config-origin",
    ],
)
def test_origin_resolution(ctx, cli, app_runner, snapshot_cli, version, extra, args, config):
    app = ctx.openapi.make_flask_app({"/success": {"get": {}}}, version=version, **extra)
    handlers.register_success(app)
    base_url = app_runner.openapi_url(app, path="")
    if config is not None:
        config = {key: value.format(base_url=base_url) for key, value in config.items()}
    assert (
        cli.run(
            f"{base_url}/openapi.json",
            *(arg.format(base_url=base_url) for arg in args),
            "--max-examples=1",
            config=config,
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    "servers",
    [
        {"url": "/"},
        ["/"],
        [{"url": 1}],
    ],
    ids=["object", "non-object-entry", "non-string-url"],
)
def test_invalid_servers(ctx, cli, snapshot_cli, servers):
    app = ctx.openapi.make_flask_app({"/success": {"get": {}}}, servers=servers)
    assert cli.run_openapi_app(app) == snapshot_cli


def test_origin_satisfies_the_base_url_requirement_for_files(ctx, cli, app_runner, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/success": {"get": {}}}, servers=[{"url": "/api"}])

    @app.route("/api/success")
    def success():
        return jsonify({"success": True})

    schema_path = ctx.openapi.write_schema({"/success": {"get": {}}}, servers=[{"url": "/api"}])
    origin = app_runner.openapi_url(app, path="")
    assert cli.run(str(schema_path), f"--origin={origin}", "--max-examples=1") == snapshot_cli


def test_origin_with_path_is_rejected(ctx, cli, app_runner, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/success": {"get": {}}})
    base_url = app_runner.openapi_url(app, path="")
    assert cli.run(f"{base_url}/openapi.json", f"--origin={base_url}/api") == snapshot_cli


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_origin_conflicts_with_url(ctx, cli, app_runner, snapshot_cli, command):
    app = ctx.openapi.make_flask_app({"/success": {"get": {}}})
    base_url = app_runner.openapi_url(app, path="")
    assert cli.main(command, f"{base_url}/openapi.json", f"--origin={base_url}", f"--url={base_url}") == snapshot_cli


def test_ctrl_c_in_custom_handler_after_probing(ctx, cli, snapshot_cli):
    raise_on_event(events.PhaseFinished, KeyboardInterrupt, condition=lambda event: event.phase.name == PhaseName.SETUP)
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, "--max-examples=1") == snapshot_cli


@pytest.mark.parametrize("payload", [b"not json", b"\xff\xfe\x00"], ids=["malformed", "binary"])
def test_link_extraction_from_invalid_json_response(ctx, cli, snapshot_cli, payload):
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
                                "GetItem": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    },
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                }
            },
        }
    )

    @app.route("/items", methods=["POST"])
    def create_item():
        return Response(payload, status=201, content_type="application/json")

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


# Only the operation that needs the body for its check is reported, and the run goes on.
def test_response_nested_too_deeply(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(
        {
            "/documented": {
                "get": {
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {"application/json": {"schema": {"type": "array"}}},
                        }
                    }
                }
            },
            "/items": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "links": {
                                "GetItem": {"operationId": "getItem", "parameters": {"id": "$response.body#/id"}}
                            },
                        }
                    }
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        }
    )

    @app.route("/documented", methods=["GET"])
    def documented():
        return Response(DEEPLY_NESTED_ARRAY, content_type="application/json")

    @app.route("/items", methods=["POST"])
    def create_item():
        return Response(DEEPLY_NESTED_ARRAY, status=201, content_type="application/json")

    @app.route("/items/<item_id>", methods=["GET"])
    def get_item(item_id):
        return jsonify({})

    assert (
        cli.run_openapi_app(app, "--max-examples=1", "--checks=response_schema_conformance", "--mode=positive")
        == snapshot_cli
    )


def test_schema_nested_too_deeply(cli, app_runner, snapshot_cli):
    app = Flask(__name__)

    @app.route("/openapi.json")
    def schema():
        return Response(f'{{"openapi": "3.0.2", "x-data": {DEEPLY_NESTED_ARRAY}}}', content_type="application/json")

    assert cli.run(app_runner.openapi_url(app)) == snapshot_cli


def test_network_error_reported_when_suite_ends_with_failure(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(linked_users())
    counter = count()
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        if next(counter) == 0:

            def broken_body():
                yield '{"id": '
                raise RuntimeError("broken body")

            return Response(broken_body())
        return "", 404

    assert (
        cli.run_openapi_app(
            app,
            "--phases=stateful",
            "--max-examples=10",
            "--seed=4",
            "--checks=status_code_conformance",
        )
        == snapshot_cli
    )


def test_stateful_flaky_replay_keeps_network_error(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(linked_users())
    counter = count()
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        if next(counter) == 0:

            def broken_body():
                yield '{"id": '
                raise RuntimeError("broken body")

            return Response(broken_body())
        return jsonify({"id": user_id}), 200

    assert cli.run_openapi_app(app, "--phases=stateful", "--seed=4", "--checks=not_a_server_error") == snapshot_cli


@pytest.mark.snapshot(replace_test_cases=False)
def test_max_time_does_not_count_unsent_stateful_case(ctx, cli, snapshot_cli, monkeypatch):
    # The hook moves the engine clock past the deadline; restore the real one afterwards
    monkeypatch.setattr(time_budget, "time", time)
    api = ctx.openapi.apps.linked_users()

    module = ctx.write_pymodule(
        """
import time

from schemathesis.core import time_budget

draws = 0


class ExpiredClock:
    @staticmethod
    def monotonic():
        return time.monotonic() + 3600


def expire_before_second_case(case):
    global draws
    draws += 1
    if draws == 2:
        time_budget.time = ExpiredClock
    return case


@schemathesis.hook
def before_generate_case(context, strategy):
    return strategy.map(expire_before_second_case)
"""
    )

    assert (
        cli.run(
            api.schema_url,
            "--max-time=60",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=stateful",
            "--checks=not_a_server_error",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_test_cases=False, replace_generated=True)
def test_stateful_step_rejected_for_unresponsive_operation_is_not_counted(ctx, cli, snapshot_cli):
    app = ctx.openapi.make_flask_app(linked_users())
    handlers.register_linked_users_create(app)

    @app.route("/users/<int:user_id>")
    def get_user(user_id):
        # Outlasts the request timeout every time, so the operation is flagged unresponsive.
        time.sleep(1)
        return jsonify({"id": user_id})

    assert (
        cli.run_openapi_app(
            app,
            "--max-examples=5",
            "--generation-deterministic",
            "--phases=stateful",
            "--checks=not_a_server_error",
            # Only the hanging operation gets a short timeout, so a slow runner never times out the responding one.
            config={"operations": [{"include-name": "GET /users/{userId}", "request-timeout": 0.2}]},
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_test_cases=False)
def test_stateful_step_skipped_as_already_passed_is_not_counted(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.linked_users()

    assert (
        cli.run(
            api.schema_url,
            "--max-examples=1",
            "--generation-deterministic",
            "--generation-unique-inputs",
            "--phases=stateful",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


# Every repeated stateful pass is merged into the single block reported at the end.
@pytest.mark.snapshot(replace_cycle_metrics=True)
def test_max_time_repeats_stateful_phase(ctx, cli, snapshot_cli, run_clock):
    api = ctx.openapi.apps.linked_users()
    run_clock.advance_on_responses(seconds=1)

    assert (
        cli.run(
            api.schema_url,
            "--max-time=60",
            "--max-examples=5",
            "--generation-database=none",
            "--phases=stateful",
            "--checks=not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
@pytest.mark.snapshot(replace_cycle_metrics=True)
def test_keyboard_interrupt_under_time_budget(ctx, cli, snapshot_cli, phase):
    api = ctx.openapi.apps.linked_users()

    module = ctx.write_pymodule(INTERRUPT_ON_SECOND_RESPONSE)
    assert (
        cli.run(
            api.schema_url,
            "--max-time=10",
            "--max-examples=5",
            f"--phases={phase}",
            "--checks=not_a_server_error",
            hooks=module,
        )
        == snapshot_cli
    )


@pytest.mark.parametrize(
    ("factory", "phase"),
    [(openapi_basic.success, "fuzzing"), (openapi_users.crud, "stateful")],
    ids=["fuzzing", "stateful"],
)
def test_custom_handler_error_under_time_budget(ctx, cli, snapshot_cli, factory, phase):
    raise_on_event(events.ScenarioFinished, AttributeError("oops"))
    api = ctx.openapi.serve(factory())
    assert cli.run(api.schema_url, "--max-time=10", f"--phases={phase}") == snapshot_cli


HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"


@pytest.mark.skipif(platform.system() == "Windows", reason="Escape codes depend on the console")
def test_keyboard_interrupt_between_passes_restores_terminal_cursor(ctx, cli):
    starts = count(1)
    raise_on_event(
        events.PhaseStarted,
        KeyboardInterrupt,
        condition=lambda event: event.phase.name == PhaseName.FUZZING and next(starts) == 2,
    )
    api = ctx.openapi.apps.success()
    result = cli.run(
        api.schema_url,
        "--max-time=10",
        "--max-examples=1",
        "--phases=fuzzing",
        env={"PYTEST_VERSION": None, "FORCE_COLOR": "1"},
    )
    assert result.exit_code == 130, result.stdout
    assert re.findall(r"\x1b\[\?25[lh]", result.stdout)[-2:] == [HIDE_CURSOR, SHOW_CURSOR]


INTERNAL_ERROR_MESSAGE = "Bearer SECRET-TOKEN, see http://user:password@example.com/x"


def _crash_setup_phase(monkeypatch):
    def crash(ctx, phase):
        raise RuntimeError(INTERNAL_ERROR_MESSAGE)

    monkeypatch.setattr(schemathesis.engine.run.setup, "execute", crash)


def _internal_error_fields(path):
    text = path.read_text(encoding="utf-8")
    volatile = ("Schemathesis", "Python", "Platform", "Command")
    return {
        key: "<VOLATILE>" if key in volatile else value
        for key, value in (line[2:].split(": ", 1) for line in text.splitlines() if line.startswith("- "))
    }


@pytest.mark.snapshot(replace_traceback=True)
def test_internal_error_report_file(ctx, cli, snapshot_cli, monkeypatch):
    _crash_setup_phase(monkeypatch)
    assert cli.run(ctx.openapi.apps.success().schema_url) == snapshot_cli


@pytest.mark.parametrize(
    ("sanitize", "message"),
    [
        ("true", "RuntimeError: Bearer SECRET-TOKEN, see http://[Filtered]@example.com/x"),
        ("false", f"RuntimeError: {INTERNAL_ERROR_MESSAGE}"),
    ],
    ids=["sanitized", "raw"],
)
def test_internal_error_report_content(ctx, cli, tmp_path, monkeypatch, sanitize, message):
    _crash_setup_phase(monkeypatch)
    cli.run(
        ctx.openapi.apps.success().schema_url,
        "--seed=42",
        f"--output-sanitize={sanitize}",
        config={"cache": {"enabled": True}},
    )
    [path] = internal_error_dir(tmp_path).glob("*.md")
    assert _internal_error_fields(path) == {
        "Schemathesis": "<VOLATILE>",
        "Python": "<VOLATILE>",
        "Platform": "<VOLATILE>",
        "Command": "<VOLATILE>",
        "Seed": "42",
        "Phase": "Setup",
    }
    assert message in path.read_text(encoding="utf-8")


def test_internal_error_report_keeps_newest_files(ctx, cli, tmp_path, monkeypatch):
    directory = internal_error_dir(tmp_path)
    directory.mkdir(parents=True)
    older = [directory / f"20000101T0000{index:02}Z.md" for index in range(20)]
    for path in older:
        path.write_text("", encoding="utf-8")
    _crash_setup_phase(monkeypatch)
    cli.run(ctx.openapi.apps.success().schema_url)
    remaining = sorted(directory.glob("*.md"))
    assert (len(remaining), older[0].exists(), older[1].exists()) == (20, False, True)


def test_internal_error_without_cache(ctx, cli, tmp_path, monkeypatch):
    _crash_setup_phase(monkeypatch)
    result = cli.run(ctx.openapi.apps.success().schema_url, config={"cache": {"enabled": False}})
    assert (
        internal_error_dir(tmp_path).exists(),
        "Please consider reporting the traceback above" in result.stdout,
    ) == (
        False,
        True,
    )


@pytest.mark.snapshot(replace_traceback=True)
def test_internal_error_in_built_in_handler(ctx, cli, tmp_path, snapshot_cli, monkeypatch):
    def crash(self, ctx, event):
        raise RuntimeError("Output failed")

    monkeypatch.setattr(OutputHandler, "_on_phase_started", crash)
    assert cli.run(ctx.openapi.apps.success().schema_url) == snapshot_cli


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("_on_loading_started", {}),
        (
            "_on_scenario_started",
            {
                "Phase": "Fuzzing",
                "Operations in progress": "GET /api/success",
            },
        ),
    ],
    ids=["before-schema-loads", "during-scenario"],
)
def test_internal_error_report_run_state(ctx, cli, tmp_path, monkeypatch, method, expected):
    def crash(self, *args):
        raise RuntimeError("Output failed")

    monkeypatch.setattr(OutputHandler, method, crash)
    cli.run(ctx.openapi.apps.success().schema_url, "--phases=fuzzing", "--seed=42")
    [path] = internal_error_dir(tmp_path).glob("*.md")
    assert _internal_error_fields(path) == {
        "Schemathesis": "<VOLATILE>",
        "Python": "<VOLATILE>",
        "Platform": "<VOLATILE>",
        "Command": "<VOLATILE>",
        "Seed": "42",
        **expected,
    }


def test_internal_error_report_not_written(ctx, cli, tmp_path, monkeypatch):
    def crash(self, ctx, event):
        raise RuntimeError("Output failed")

    monkeypatch.setattr(OutputHandler, "_on_phase_started", crash)
    occupied = tmp_path / "occupied"
    occupied.write_text("", encoding="utf-8")
    result = cli.run(ctx.openapi.apps.success().schema_url, config={"cache": {"directory": str(occupied)}})
    assert "Please consider reporting this error to our issue tracker" in result.stdout


INTERRUPT_ON_EVERY_EXAMPLES_SETUP = """
@schemathesis.hook
def before_add_examples(context, examples):
    raise KeyboardInterrupt
"""


@pytest.mark.parametrize("workers", ["1", "2"])
def test_interrupt_counts_each_operation_once(ctx, cli, workers):
    # Workers can report the same interrupt more than once.
    api = ctx.openapi.apps.success_and_failure()
    module = ctx.write_pymodule(INTERRUPT_ON_EVERY_EXAMPLES_SETUP)
    result = cli.run(api.schema_url, f"--workers={workers}", "--phases=examples", hooks=module)
    assert re.findall(r"⏭\s+(\d+) skipped", result.stdout) == ["2"]


def test_additional_operations_are_tested(ctx, cli, snapshot_cli):
    file = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    not_found = {"description": "Not found"}
    app = ctx.openapi.make_flask_app(
        {
            "/files": {
                "post": {
                    "responses": {
                        "201": {
                            "description": "Created",
                            "content": {"application/json": {"schema": file}},
                            "links": {
                                "CopyFile": {
                                    "operationRef": "#/paths/~1files~1{id}/additionalOperations/COPY",
                                    "parameters": {"id": "$response.body#/id"},
                                },
                                "PurgeFile": {"operationId": "purgeFile", "parameters": {"id": "$response.body#/id"}},
                            },
                        }
                    }
                }
            },
            "/files/{id}": {
                "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                "additionalOperations": {
                    "COPY": {"responses": {"201": {"description": "Copied"}, "404": not_found}},
                    "PURGE": {
                        "operationId": "purgeFile",
                        "responses": {"204": {"description": "Purged"}, "404": not_found},
                    },
                },
            },
        },
        version="3.2.0",
    )
    files = set()
    ids = count(1)

    @app.route("/files", methods=["POST"])
    def create_file():
        file_id = next(ids)
        files.add(file_id)
        return jsonify({"id": file_id}), 201

    @app.route("/files/<int:file_id>", methods=["COPY", "PURGE"])
    def change_file(file_id):
        if file_id not in files:
            return jsonify({}), 404
        if request.method == "COPY":
            return jsonify({}), 500
        files.discard(file_id)
        return "", 204

    assert cli.run_openapi_app(app, "--max-examples=10") == snapshot_cli


IN_PROCESS_PATHS = {"/api/success": {"get": {"responses": {"200": {"description": "OK"}}}}}
IN_PROCESS_FLASK = """
from flask import Flask, jsonify

CALLS = []
app = Flask("in_process")

@app.route("/openapi.json")
def spec():
    return jsonify({schema!r})

@app.route("/api/success")
def success():
    CALLS.append("success")
    return jsonify({{"success": True}})
"""
IN_PROCESS_FASTAPI = """
from fastapi import FastAPI

CALLS = []
app = FastAPI()

@app.get("/api/success")
def success():
    CALLS.append("success")
    return {{"success": True}}
"""


def _write_app(ctx, source, filename="in_process_app"):
    return ctx.write_pymodule(source.format(schema=ctx.openapi.build_schema(IN_PROCESS_PATHS)), filename=filename)


@pytest.mark.parametrize("source", [IN_PROCESS_FLASK, IN_PROCESS_FASTAPI], ids=["flask", "fastapi"])
def test_app_is_tested_in_process(ctx, cli, snapshot_cli, source):
    module = _write_app(ctx, source)
    assert cli.run("/openapi.json", f"--app={module}:app", "--max-examples=3") == snapshot_cli


@pytest.mark.parametrize("command", [("run", "--max-examples=3"), ("fuzz", "--max-time=30")], ids=["run", "fuzz"])
def test_app_from_config_file_receives_requests(ctx, cli, command):
    module = _write_app(ctx, IN_PROCESS_FLASK)
    cli.main(command[0], "/openapi.json", command[1], config={"app": f"{module}:app"})
    assert importlib.import_module(module).CALLS


def test_app_with_schema_from_file(ctx, cli):
    module = _write_app(ctx, IN_PROCESS_FLASK)
    schema_path = ctx.openapi.write_schema(IN_PROCESS_PATHS)
    hooks = ctx.write_pymodule(
        """
@schemathesis.hook
def after_load_schema(context, schema):
    note(f"APP {type(schema.app).__name__}")
""",
        filename="app_hooks",
    )
    result = cli.run(str(schema_path), f"--app={module}:app", "--max-examples=3", hooks=hooks)
    assert ("APP Flask" in result.stdout, bool(importlib.import_module(module).CALLS)) == (True, True), result.stdout


def test_in_app_schema_path_needs_an_app(cli, snapshot_cli):
    assert cli.run("/openapi.json") == snapshot_cli


@pytest.mark.parametrize(
    "app",
    ["missing_module:app", "in_process_app:missing", "in_process_app:CALLS", "in_process_app"],
    ids=["missing-module", "missing-attribute", "not-an-app", "no-attribute"],
)
def test_app_that_can_not_be_loaded(ctx, cli, snapshot_cli, app):
    _write_app(ctx, IN_PROCESS_FLASK)
    assert cli.run("/openapi.json", f"--app={app}") == snapshot_cli


def test_app_that_fails_on_import(ctx, cli, snapshot_cli):
    ctx.write_pymodule("import missing_dependency\napp = None", filename="broken_app")
    assert cli.run("/openapi.json", "--app=broken_app:app") == snapshot_cli


IN_PROCESS_GRAPHQL = """
from test.apps.catalog.graphql import bookstore

app = bookstore.books().server
"""


def test_graphql_app_is_tested_in_process(ctx, cli):
    module = ctx.write_pymodule(IN_PROCESS_GRAPHQL, filename="graphql_app")
    result = cli.run("/graphql", f"--app={module}:app", "--max-examples=3", "--phases=fuzzing")
    assert "Specification:    GraphQL" in result.stdout and "passed" in result.stdout, result.stdout


def test_graphql_app_with_schema_from_file(ctx, cli, snapshot_cli):
    module = ctx.write_pymodule(IN_PROCESS_GRAPHQL, filename="graphql_app")
    path = ctx.graphql.write_sdl("type Query { hello: String }")
    assert cli.run(str(path), f"--app={module}:app") == snapshot_cli


def test_app_with_grpc_location(ctx, cli, snapshot_cli):
    module = _write_app(ctx, IN_PROCESS_FLASK)
    assert cli.run("grpc://127.0.0.1:1", f"--app={module}:app") == snapshot_cli


def test_app_is_imported_from_the_working_directory(ctx, cli, testdir):
    testdir.makepyfile(cwd_app=IN_PROCESS_FLASK.format(schema=ctx.openapi.build_schema(IN_PROCESS_PATHS)))
    cli.run("/openapi.json", "--app=cwd_app:app", "--max-examples=3")
    assert importlib.import_module("cwd_app").CALLS


def test_app_factory_is_called(ctx, cli):
    module = _write_app(ctx, IN_PROCESS_FLASK + "\ndef create_app():\n    return app\n")
    cli.run("/openapi.json", f"--app={module}:create_app", "--max-examples=3")
    assert importlib.import_module(module).CALLS


@pytest.mark.parametrize(
    "factory",
    ["def create_app():\n    raise ValueError('no database')", "def create_app():\n    return 42"],
    ids=["raises", "returns-no-app"],
)
def test_app_factory_that_gives_no_app(ctx, cli, snapshot_cli, factory):
    ctx.write_pymodule(factory, filename="factory_app")
    assert cli.run("/openapi.json", "--app=factory_app:create_app") == snapshot_cli


def test_app_that_fails_to_serve_its_schema(cli, snapshot_cli):
    assert cli.run("/openapi.json", "--app=builtins:dict") == snapshot_cli


def test_app_without_a_schema_at_the_location(ctx, cli, snapshot_cli):
    module = _write_app(ctx, IN_PROCESS_FLASK)
    assert cli.run("/missing.json", f"--app={module}:app") == snapshot_cli


CRASHING_FLASK = """
from flask import Flask, jsonify

app = Flask("crashing")

@app.route("/openapi.json")
def spec():
    return jsonify({schema!r})

@app.route("/api/success")
def success():
    raise RuntimeError("boom in handler")
"""
CRASHING_FASTAPI = """
from fastapi import FastAPI

app = FastAPI()

@app.get("/api/success")
def success():
    raise RuntimeError("boom in handler")
"""
CRASHING_WSGI = """
import json

def app(environ, start_response):
    if environ["PATH_INFO"] == "/openapi.json":
        start_response("200 OK", [("Content-Type", "application/json")])
        return [json.dumps({schema!r}).encode()]
    raise RuntimeError("boom in handler")
"""
CRASHING_ASGI = """
import json

async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    if scope["path"] != "/openapi.json":
        raise RuntimeError("boom in handler")
    await send({{"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]}})
    await send({{"type": "http.response.body", "body": json.dumps({schema!r}).encode()}})
"""


@pytest.mark.parametrize(
    "source",
    [CRASHING_FLASK, CRASHING_FASTAPI, CRASHING_WSGI, CRASHING_ASGI],
    ids=["flask", "fastapi", "wsgi", "asgi"],
)
def test_app_handler_exception_is_a_server_error(ctx, cli, snapshot_cli, source):
    module = _write_app(ctx, source, filename="crashing_app")
    assert (
        cli.run(
            "/openapi.json",
            f"--app={module}:app",
            "--phases=fuzzing",
            "--max-examples=3",
            "-c",
            "not_a_server_error",
        )
        == snapshot_cli
    )


@pytest.fixture
def installed_crashing_app():
    package = pathlib.Path(sysconfig.get_path("purelib")) / "installed_crashing_app"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "main.py").write_text(CRASHING_FASTAPI)
    importlib.invalidate_caches()
    yield "installed_crashing_app.main"
    shutil.rmtree(package)
    for name in [name for name in sys.modules if name.partition(".")[0] == package.name]:
        del sys.modules[name]


def test_installed_app_handler_exception_keeps_app_frames(cli, snapshot_cli, installed_crashing_app):
    assert (
        cli.run(
            "/openapi.json",
            f"--app={installed_crashing_app}:app",
            "--phases=fuzzing",
            "--max-examples=3",
            "-c",
            "not_a_server_error",
        )
        == snapshot_cli
    )


def test_app_handler_exceptions_of_different_types_are_separate_failures(ctx, cli):
    schema = ctx.openapi.build_schema(
        {
            "/api/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "string"})],
                }
            }
        }
    )
    module = ctx.write_pymodule(
        f"""
from flask import Flask, jsonify, request

app = Flask("crashing")

@app.route("/openapi.json")
def spec():
    return jsonify({schema!r})

@app.route("/api/items")
def items():
    if len(request.args.get("q", "")) % 2:
        raise ValueError("odd")
    raise KeyError("even")
""",
        filename="two_crashes_app",
    )
    result = cli.run(
        "/openapi.json",
        f"--app={module}:app",
        "--phases=fuzzing",
        "--max-examples=20",
        "--mode=positive",
        "--continue-on-failure",
        "-c",
        "not_a_server_error",
    )
    assert "ST101 Server error: 2" in result.stdout, result.stdout


LIFESPAN_FASTAPI = """
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app):
    yield
    {shutdown}

app = FastAPI(lifespan=lifespan)

@app.get("/api/success")
def success():
    return {{"success": True}}
"""


def test_app_lifespan_ends_with_the_run(ctx, cli):
    module = ctx.write_pymodule(
        "EVENTS = []\n" + LIFESPAN_FASTAPI.format(shutdown='EVENTS.append("shutdown")'), filename="lifespan_app"
    )
    cli.run("/openapi.json", f"--app={module}:app", "--max-examples=3")
    assert importlib.import_module(module).EVENTS == ["shutdown"]


def test_app_lifespan_shutdown_error_is_reported(ctx, cli, snapshot_cli):
    module = ctx.write_pymodule(
        LIFESPAN_FASTAPI.format(shutdown='raise RuntimeError("shutdown failed")'), filename="lifespan_app"
    )
    assert cli.run("/openapi.json", f"--app={module}:app", "--max-examples=3", "--phases=fuzzing") == snapshot_cli


def test_app_handler_exception_is_a_server_error_in_fuzz(ctx, cli):
    module = _write_app(ctx, CRASHING_FLASK, filename="crashing_app")
    stdout = cli.main(
        "fuzz", "/openapi.json", f"--app={module}:app", "--max-time=30", "-c", "not_a_server_error"
    ).stdout
    assert "ST101 Server error: 1" in stdout and "Runtime Error" not in stdout, stdout


EXITING_PATHS = {"/api/exit": {"get": {}}, "/api/failure": {"get": {}}}
EXITING_FLASK = """
import sys
from flask import Flask, jsonify

app = Flask("exiting")
app.add_url_rule("/api/exit", "exit", lambda: sys.exit("license expired"))
app.add_url_rule("/api/failure", "failure", lambda: ({{}}, 500))
app.add_url_rule("/openapi.json", "spec", lambda: jsonify({schema!r}))
"""
EXITING_FASTAPI = """
import sys
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()

@app.get("/api/exit")
async def leave():
    sys.exit("license expired")

@app.get("/api/failure")
async def failure():
    return JSONResponse({}, 500)
"""


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=fuzzing", "--max-examples=3", "--workers=1"),
        ("run", "--phases=fuzzing", "--max-examples=3", "--workers=3"),
        ("fuzz", "--max-time=30", "--max-failures=5", "--continue-on-failure"),
    ],
    ids=["run", "run-workers", "fuzz"],
)
@pytest.mark.parametrize("source", [EXITING_FLASK, EXITING_FASTAPI], ids=["flask", "fastapi"])
def test_app_handler_exit_is_a_server_error(ctx, cli, source, command):
    if source is EXITING_FLASK:
        source = source.format(schema=ctx.openapi.build_schema(EXITING_PATHS))
    module = ctx.write_pymodule(source, filename="exiting_app")
    result = cli.main(command[0], "/openapi.json", f"--app={module}:app", *command[1:], "-c", "not_a_server_error")
    assert (
        result.exit_code,
        "SystemExit: license expired" in result.stdout,
        "UnexpectedExit" in result.stdout,
        "Server error: 2" in result.stdout,
        "error" in result.stdout.splitlines()[-1],
    ) == (1, True, False, True, False), result.stdout


def test_app_exit_during_startup_is_reported(ctx, cli):
    module = ctx.write_pymodule(
        """
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app):
    sys.exit("DATABASE_URL is not set")
    yield

app = FastAPI(lifespan=lifespan)
""",
        filename="exiting_app",
    )
    result = cli.run("/openapi.json", f"--app={module}:app")
    expected = "The application failed while serving its schema at `/openapi.json`: SystemExit: DATABASE_URL is not set"
    assert expected in result.output, result.output


NOISY_FLASK = """
import logging
import sys
from flask import Flask, jsonify

print("APP OUTPUT at import")
app = Flask("noisy")

@app.route("/openapi.json")
def spec():
    print("APP OUTPUT in schema")
    return jsonify({schema!r})

@app.route("/api/success")
def success():
    print("APP OUTPUT in handler")
    print("APP OUTPUT on stderr", file=sys.stderr)
    sys.stdout.writelines(["APP OUTPUT in several lines"])
    logging.getLogger("noisy").warning("APP OUTPUT in logging")
    raise RuntimeError("boom in handler")
"""
NOISY_FASTAPI = """
import logging
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI

print("APP OUTPUT at import")

@asynccontextmanager
async def lifespan(app):
    print("APP OUTPUT at startup")
    yield
    print("APP OUTPUT at shutdown")

app = FastAPI(lifespan=lifespan)

@app.get("/api/success")
def success():
    print("APP OUTPUT in handler")
    print("APP OUTPUT on stderr", file=sys.stderr)
    logging.getLogger("noisy").warning("APP OUTPUT in logging")
    raise RuntimeError("boom in handler")

@app.get("/api/async")
async def asynchronous():
    print("APP OUTPUT in async handler")
    return {{}}
"""


@pytest.mark.parametrize("source", [NOISY_FLASK, NOISY_FASTAPI], ids=["flask", "fastapi"])
@pytest.mark.parametrize("command", [("run", "--max-examples=3", "--phases=fuzzing"), ("fuzz", "--max-time=30")])
def test_app_output_is_hidden(ctx, cli, source, command):
    module = _write_app(ctx, source, filename="noisy_app")
    hooks = ctx.write_pymodule(
        """
@schemathesis.hook
def after_call(context, case, response):
    note("HOOK OUTPUT")
""",
        filename="noisy_hooks",
    )
    result = cli.main(command[0], "/openapi.json", f"--app={module}:app", *command[1:], hooks=hooks)
    output = result.output + result.stderr
    assert ("APP OUTPUT" in output, "ERROR in app" in output, "HOOK OUTPUT" in output, "ST101" in output) == (
        False,
        False,
        True,
        True,
    ), output


@pytest.mark.skipif(platform.system() == "Windows", reason="Needs POSIX signals")
def test_app_interrupted_during_startup_does_not_block_exit(ctx, testdir):
    module = ctx.write_pymodule(
        """
import asyncio
import signal
import threading
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app):
    signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
    await asyncio.Event().wait()
    yield

app = FastAPI(lifespan=lifespan)
""",
        filename="starting_app",
    )
    result = subprocess.run(
        [sys.executable, "-m", "schemathesis.cli", "run", "/openapi.json", f"--app={module}:app"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(testdir.tmpdir),
        timeout=60,
    )
    assert (result.returncode, "Loading interrupted after" in result.stdout) == (130, True), result.stdout
