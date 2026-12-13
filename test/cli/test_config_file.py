import os
import platform
import re
import textwrap

import pytest
from _pytest.main import ExitCode
from flask import jsonify, request


@pytest.mark.parametrize(
    "config_content",
    [
        pytest.param(
            "color true\nsuppress-health-check = [data_too_large,]",
            id="syntactic_error",
        ),
        pytest.param(
            textwrap.dedent(
                """
                unknown_key = true
                color = false
                """
            ),
            id="unknown_property",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                # Empty operation table: no include or exclude property provided.
                """
            ),
            id="operation_missing_includes",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                include-name = "GET /users/"
                exclude-name = "GET /users/"
                """
            ),
            id="operation_duplicate_filter",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                include-by = "incorrect"
                """
            ),
            id="operation_invalid_expression",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                include-name-regex = "[0-"
                """
            ),
            id="operation_invalid_regex",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [reports]
                har.path = "\x00"
                """
            ),
            id="null_byte",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [generation]
                mode = true
                """
            ),
            id="enum_non_string_value",
        ),
        pytest.param("warnings = 42", id="warnings_wrong_type"),
        pytest.param(
            textwrap.dedent(
                """
                [auth.openapi.ApiKeyAuth]
                api_key = 42
                """
            ),
            id="auth_openapi_wrong_value_type",
        ),
        pytest.param('base-url = "not-a-url"', id="invalid_base_url"),
        pytest.param('origin = "http://127.0.0.1/api"', id="origin_with_path"),
        pytest.param('base-url = "http://[::1"', id="base_url_unparsable"),
        pytest.param('origin = "http://[::1"', id="origin_unparsable"),
        pytest.param('base-url = "http://127.0.0.1:abc"', id="base_url_invalid_port"),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                include-path = "/users"
                rate-limit = "fast"
                """
            ),
            id="operation_invalid_rate_limit",
        ),
        pytest.param('rate-limit = "0/s"', id="zero_rate_limit"),
        pytest.param(
            textwrap.dedent(
                """
                [[operations]]
                include-path = "/users"
                rate-limit = "-1/m"
                """
            ),
            id="operation_negative_rate_limit",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [auth.basic]
                username = "пользователь"
                password = "secret"
                """
            ),
            id="basic_auth_username_not_latin1",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [auth.openapi.ApiKeyAuth]
                api_key = "secret"

                [auth.wfc]
                path = "auth.yaml"
                """
            ),
            id="openapi_and_wfc_auth",
        ),
        pytest.param(
            textwrap.dedent(
                """
                [auth.openapi.ApiKeyAuth]
                api_key = "secret"
                bearer = "token"
                """
            ),
            id="openapi_auth_mixed_schemes",
        ),
        pytest.param('suppress-health-check = ["all", "all"]', id="duplicate_health_checks"),
        pytest.param("[generation]\nmax-examples = true", id="max_examples_boolean"),
        pytest.param('[generation]\nmax-examples = "ten"', id="max_examples_string"),
        pytest.param("[generation]\nmax-examples = 1979-05-27", id="max_examples_date"),
        pytest.param("[generation]\nmax-examples = 1979-05-27T07:32:00Z", id="max_examples_offset_datetime"),
        pytest.param("[generation]\nmax-examples = 1979-05-27T07:32:00", id="max_examples_local_datetime"),
        pytest.param("[generation]\nmax-examples = 07:32:00", id="max_examples_time"),
        pytest.param("base-url = 1979-05-27", id="base_url_date"),
        pytest.param("[auth.openapi.ApiKeyAuth]\napi_key = 1979-05-27", id="auth_openapi_date"),
        pytest.param("[parameters]\nid = 1979-05-27", id="parameters_date"),
        pytest.param(
            '[parameters]\n"path.userId" = { dictionry = "users" }', id="parameters_misspelled_dictionary_key"
        ),
    ],
)
def test_incorrect_config(cli, snapshot_cli, tmp_path, config_content):
    config_file = tmp_path / "config.toml"
    config_file.write_text(textwrap.dedent(config_content), encoding="utf-8")
    result = cli.main(f"--config-file={config_file}", "run", "http://127.0.0.1")
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result == snapshot_cli


def test_non_existing_file(cli, snapshot_cli):
    assert cli.main("--config-file=unknown-file.toml", "run", "http://127.0.0.1") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="Has different error message on Windows")
def test_with_null_byte(cli, snapshot_cli):
    assert cli.run("http://127.0.0.1", config={"reports": {"junit": {"enabled": True, "path": "\x00"}}}) == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_report_path_parent_dir_not_writable(cli, tmp_path, snapshot_cli):
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    os.chmod(readonly, 0o000)
    try:
        path = readonly / "missing" / "report.xml"
        assert (
            cli.run("http://127.0.0.1", config={"reports": {"junit": {"enabled": True, "path": str(path)}}})
            == snapshot_cli
        )
    finally:
        os.chmod(readonly, 0o755)


def test_report_paths_sharing_one_file(cli, tmp_path, snapshot_cli):
    output = tmp_path / "report.xml"
    output.write_text("existing report", encoding="utf-8")
    assert (
        cli.run(
            "http://127.0.0.1",
            f"--report-json-path={output}",
            config={"reports": {"junit": {"path": "./report.xml"}}},
        )
        == snapshot_cli
    )
    assert output.read_text(encoding="utf-8") == "existing report"


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_report_path_file_not_writable(cli, tmp_path, snapshot_cli):
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    os.chmod(readonly, 0o555)
    try:
        path = readonly / "report.xml"
        assert (
            cli.run("http://127.0.0.1", config={"reports": {"junit": {"enabled": True, "path": str(path)}}})
            == snapshot_cli
        )
    finally:
        os.chmod(readonly, 0o755)


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_permission_denied(cli, tmp_path, snapshot_cli):
    config_file = tmp_path / "config.toml"
    config_file.write_text("color = true")
    os.chmod(config_file, 0o000)
    try:
        assert cli.main(f"--config-file={config_file}", "run", "http://127.0.0.1") == snapshot_cli
    finally:
        os.chmod(config_file, 0o644)


@pytest.mark.skipif(platform.system() == "Windows", reason="Opening a directory raises a permission error on Windows")
def test_config_file_is_directory(cli, tmp_path, snapshot_cli):
    directory = tmp_path / "config.toml"
    directory.mkdir()
    assert cli.main(f"--config-file={directory}", "run", "http://127.0.0.1") == snapshot_cli


def test_config_file_not_utf8(cli, tmp_path, snapshot_cli):
    config_file = tmp_path / "config.toml"
    config_file.write_bytes(b"color = true\n# \xff\n")
    assert cli.main(f"--config-file={config_file}", "run", "http://127.0.0.1") == snapshot_cli


@pytest.mark.parametrize(
    ("args", "prog_name"),
    [
        (("run", "--config-file", "config.toml", "http://127.0.0.1", "--max-examples=1"), "schemathesis"),
        (("run", "http://127.0.0.1", "--config-file=config.toml"), "schemathesis"),
        (("fuzz", "http://127.0.0.1", "--config-file", "config.toml"), "schemathesis"),
        (("run", "http://127.0.0.1", "--config-file"), "schemathesis"),
        (("run", "--version"), "schemathesis"),
        (("run", "--config-file", "config.toml", "http://127.0.0.1"), "python -m schemathesis.cli"),
    ],
    ids=["run", "run-equals-sign", "fuzz", "no-value", "flag", "python-module"],
)
def test_root_option_after_command(cli, snapshot_cli, args, prog_name):
    assert cli.main(*args, prog_name=prog_name) == snapshot_cli


@pytest.mark.parametrize("selection", ["response_schema_conformance", "all"])
def test_cli_check_selection_re_enables_check_disabled_in_config(
    ctx, cli, app_runner, tmp_path, monkeypatch, selection
):
    app = ctx.openapi.make_flask_app(
        {
            "/api/data": {
                "get": {
                    "responses": {
                        "200": ctx.openapi.response(
                            {
                                "type": "object",
                                "required": ["id"],
                                "properties": {"id": {"type": "integer"}},
                            }
                        )
                    }
                }
            }
        }
    )

    @app.route("/api/data")
    def data():
        return jsonify({})

    (tmp_path / "schemathesis.toml").write_text("[checks.response_schema_conformance]\nenabled = false\n")
    monkeypatch.chdir(tmp_path)
    url = app_runner.openapi_url(app)

    cli.run_and_assert(url, "--max-examples=1", "--phases=fuzzing", exit_code=ExitCode.OK)
    cli.run_and_assert(
        url,
        f"--checks={selection}",
        "--max-examples=1",
        "--phases=fuzzing",
        exit_code=ExitCode.TESTS_FAILED,
    )


def test_cli_phases_re_enable_phase_disabled_in_config(ctx, cli, tmp_path, monkeypatch):
    api = ctx.openapi.apps.failure()
    (tmp_path / "schemathesis.toml").write_text("[phases]\nenabled = false\n")
    monkeypatch.chdir(tmp_path)

    cli.run_and_assert(api.schema_url, "--max-examples=1", exit_code=ExitCode.INTERRUPTED)
    cli.run_and_assert(api.schema_url, "--max-examples=1", "--phases=fuzzing", exit_code=ExitCode.TESTS_FAILED)


def test_continue_on_failure_from_config(cli, ctx):
    api = ctx.openapi.apps.multiple_failures()

    result = cli.run(
        api.schema_url, "--phases=fuzzing", "--max-examples=20", "--seed=1", config={"continue-on-failure": True}
    )

    assert "  20 generated," in result.stdout, result.stdout


@pytest.mark.parametrize(
    ("args", "sent_integers"),
    [((), {True}), (("--mode=all",), {True, False})],
    ids=["mode-from-config", "mode-flag-overrides-config"],
)
def test_generation_mode_from_config(cli, ctx, snapshot_cli, args, sent_integers):
    api = ctx.openapi.apps.identical_query_parameters()

    result = cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--max-examples=10",
        "--seed=1",
        *args,
        config={"generation": {"mode": "positive"}},
    )

    assert {re.fullmatch("-?[0-9]+", request.query.get("q", "")) is not None for request in api.requests} == (
        sent_integers
    )
    assert result == snapshot_cli


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_disable_all_and_enable_one(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            "--checks=not_a_server_error",
            config={
                "phases": {"enabled": False, "fuzzing": {"enabled": True}},
            },
        )
        == snapshot_cli
    )


@pytest.mark.parametrize("phase", ["coverage", "fuzzing"])
def test_phase_level_check_disabled(ctx, cli, phase):
    api = ctx.openapi.apps.failure()
    result = cli.run(
        api.schema_url,
        f"--phases={phase}",
        "--max-examples=1",
        config={"phases": {phase: {"checks": {"not_a_server_error": {"enabled": False}}}}},
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert [request.path for request in api.requests if request.path.startswith("/api/")]


def test_phase_level_generation_mode(ctx, cli, app_runner):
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

    result = cli.run_openapi_app(
        app,
        "--phases=coverage",
        config={"phases": {"coverage": {"generation": {"mode": "positive"}}}},
    )
    assert result.exit_code == ExitCode.OK, result.stdout
    assert received
    assert [value for value in received if value is None or not value.lstrip("-").isdigit()] == []


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_disable_phases(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            "--checks=not_a_server_error",
            config={
                "project": [
                    {
                        "title": "Test",
                        "operations": [
                            {
                                "include-name": "GET /api/success",
                                "phases": {
                                    "fuzzing": {"enabled": False},
                                },
                            },
                        ],
                    }
                ],
                "operations": [
                    {
                        "include-name": "GET /api/failure",
                        "phases": {
                            "coverage": {"enabled": False},
                        },
                    },
                ],
            },
        )
        == snapshot_cli
    )


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_disable_operations(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success_and_failure()
    assert (
        cli.run(
            api.schema_url,
            "--checks=not_a_server_error",
            config={
                "project": [
                    {
                        "title": "Test",
                        "operations": [
                            {"include-name": "GET /api/success", "enabled": False},
                        ],
                    }
                ],
            },
        )
        == snapshot_cli
    )


def test_request_timeout_from_config(cli, ctx):
    api = ctx.openapi.apps.slow()

    result = cli.run(
        api.schema_url, "--phases=fuzzing", "--max-examples=1", "--seed=1", config={"request-timeout": 0.01}
    )

    assert "Read timed out after 0.01 seconds" in result.stdout, result.stdout


def test_request_timeout_from_cli_overrides_config(cli, ctx):
    api = ctx.openapi.apps.slow()

    result = cli.run(
        api.schema_url,
        "--phases=fuzzing",
        "--max-examples=1",
        "--seed=1",
        "--request-timeout=0.01",
        config={"request-timeout": 10},
    )

    assert "Read timed out after 0.01 seconds" in result.stdout, result.stdout


@pytest.fixture
def pets_app(ctx):
    example = {"name": "q", "in": "query", "schema": {"type": "string"}, "example": "known"}
    ok = {"200": {"description": "OK"}}
    app = ctx.openapi.make_flask_app(
        {
            "/cats": {
                "get": {
                    "parameters": [example],
                    "responses": {"200": {"description": "OK", "links": {"dogs": {"operationId": "listDogs"}}}},
                }
            },
            "/dogs": {"get": {"operationId": "listDogs", "parameters": [example], "responses": ok}},
        }
    )
    app.add_url_rule("/cats", "cats", lambda: jsonify([]))
    app.add_url_rule("/dogs", "dogs", lambda: jsonify([]))
    return app


def max_examples(value, phase=None):
    generation = {"generation": {"max-examples": value}}
    return generation if phase is None else {"phases": {phase: generation}}


@pytest.mark.parametrize("value", [0, -5, 25])
@pytest.mark.parametrize(
    "scope",
    [
        lambda value: max_examples(value, "examples"),
        max_examples,
        lambda value: max_examples(value, "fuzzing"),
        lambda value: {"operations": [{"include-path": "/cats", **max_examples(value)}]},
        lambda value: {"operations": [{"include-path": "/cats", **max_examples(value, "examples")}]},
    ],
    ids=["examples", "generation", "disabled-phase", "operation", "operation-examples"],
)
def test_examples_phase_ignores_max_examples(cli, pets_app, scope, value):
    result = cli.run_openapi_app(pets_app, "--phases=examples", "--mode=positive", config=scope(value))
    assert result.exit_code == 0, result.stdout
    assert "2 generated, 2 passed" in result.stdout


@pytest.mark.parametrize("phase", ["fuzzing", "stateful"])
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_max_examples_is_a_configuration_error(cli, pets_app, phase, value):
    result = cli.run_openapi_app(pets_app, f"--phases={phase}", config=max_examples(value))
    assert result.exit_code == 1, result.stdout
    assert "Configuration Error" in result.stdout
    assert f"'max-examples' -> Must be at least 1, but got {value}." in result.stdout
    assert "No test cases were generated" in result.stdout
    assert "Traceback" not in result.stdout


def test_non_positive_max_examples_in_fuzz_command(cli, pets_app, app_runner):
    result = cli.main("fuzz", app_runner.openapi_url(pets_app), "--max-time=1", config=max_examples(0))
    assert result.exit_code == 2, result.stdout
    assert "'max-examples' -> Must be at least 1, but got 0." in result.stdout
    assert "Traceback" not in result.stdout


def test_non_positive_max_examples_keeps_phases_that_ignore_it(cli, pets_app):
    result = cli.run_openapi_app(pets_app, "--phases=examples,fuzzing", "--mode=positive", config=max_examples(0))
    assert result.exit_code == 1, result.stdout
    assert "2 generated, 2 passed" in result.stdout
    assert "'max-examples' -> Must be at least 1, but got 0." in result.stdout
    assert "Traceback" not in result.stdout


def test_non_positive_max_examples_affects_only_its_operation(cli, pets_app):
    config = {**max_examples(2), "operations": [{"include-path": "/cats", **max_examples(0)}]}
    result = cli.run_openapi_app(pets_app, "--phases=fuzzing", "--mode=positive", config=config)
    assert result.exit_code == 1, result.stdout
    assert "1 passed" in result.stdout
    assert "Configuration Error: 1" in result.stdout


@pytest.mark.parametrize(
    "config",
    [
        {**max_examples(0), **max_examples(2, "fuzzing")},
        {**max_examples(0), "operations": [{"include-path-regex": "cats|dogs", **max_examples(2)}]},
        {**max_examples(2), **max_examples(0, "examples")},
    ],
    ids=["phase", "operation", "examples"],
)
def test_effective_positive_max_examples_in_fuzzing(cli, pets_app, config):
    result = cli.run_openapi_app(pets_app, "--phases=fuzzing", "--mode=positive", config=config)
    assert result.exit_code == 0, result.stdout
    assert "4 generated, 4 passed" in result.stdout


def test_zero_request_timeout_in_config(cli, pets_app):
    result = cli.run_openapi_app(pets_app, config={"request-timeout": 0})
    assert result.exit_code == 2
    assert "The loaded configuration is incorrect" in result.stdout
    assert "'request-timeout' -> Must be greater than 0, but got 0." in result.stdout


@pytest.mark.parametrize("option", ["--max-examples", "--request-timeout"])
def test_non_positive_limits_from_cli(cli, pets_app, option):
    result = cli.run_openapi_app(pets_app, f"{option}=0")
    assert result.exit_code == 2
    assert f"Invalid value for '{option}'" in result.stderr
