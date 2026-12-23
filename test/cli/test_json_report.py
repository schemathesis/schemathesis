import json

import click
import pytest
from _pytest.main import ExitCode
from flask import jsonify, request

import schemathesis
from schemathesis.cli.commands.fuzz.handlers.output import FuzzOutputHandler
from schemathesis.cli.events import LoadingFinished
from schemathesis.cli.executor import is_built_in_handler
from schemathesis.cli.json_report import JsonReportHandler
from schemathesis.engine.events import FuzzScenarioStarted, PhaseStarted, ScenarioFinished, ScenarioStarted
from schemathesis.engine.run import PhaseName


@pytest.fixture
def json_path(tmp_path):
    return tmp_path / "report.json"


def load_report(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_report_shape(ctx, cli, json_path):
    api = ctx.openapi.apps.success()
    result = cli.run_and_assert(
        api.schema_url,
        f"--report-json-path={json_path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--seed=42",
    )
    assert f"- JSON: {json_path}" in result.stdout
    report = load_report(json_path)
    # Wall-clock and generated-case counts are not stable across runs; everything else is.
    generated = report["test_cases"].pop("generated")
    assert generated >= 1
    assert isinstance(report.pop("running_time"), float)
    assert report.pop("started_at").endswith("+00:00")
    # In-process runs have no `st` argv; the real formatting is covered by the subprocess test in test_ndjson.py.
    assert isinstance(report.pop("command"), str)
    assert report.pop("schemathesis_version")

    assert report == {
        "seed": 42,
        "stop_reason": "completed",
        "complete": True,
        "exit_code": 0,
        "exit_reasons": [],
        "operations": {
            "total": 1,
            "selected": 1,
            "tested": 1,
            "errored": 0,
            "skipped": 0,
            "skip_reasons": [],
        },
        "phases": {
            "examples": {"status": "skip", "skip_reason": "disabled"},
            "coverage": {"status": "skip", "skip_reason": "disabled"},
            "fuzzing": {"status": "success", "skip_reason": None},
            "stateful": {"status": "skip", "skip_reason": "disabled"},
        },
        "test_cases": {"with_failures": 0, "unique_failures": 0, "without_checks": 0, "errored": 0},
        "failures": [],
        "errors": [],
        "warnings": {
            "missing_auth": [],
            "base_url_mismatch": [],
            "missing_test_data": [],
            "validation_mismatch": [],
            "missing_deserializer": [],
            "unused_openapi_auth": [],
            "unsupported_regex": [],
            "method_not_allowed": [],
            "constants_extraction": [],
            "unmatched_filter": [],
            "unresolvable_reference": [],
            "unsupported_field": [],
            "low_valid_rate": [],
            "rate_limited": [],
            "not_served": [],
            "dictionary_mismatch": [],
        },
        "valid_rates": {
            "GET /api/success": {"fuzzing": {"accepted": 1, "unreachable": 0, "conflicts": 0, "rejected": 0}}
        },
        "baseline": None,
        "filtered": 0,
        "auth": {"reauth_count": 0, "reauth_broke": False},
    }


def test_report_records_failures(ctx, cli, json_path):
    api = ctx.openapi.apps.failure()
    cli.run_and_assert(
        api.schema_url,
        f"--report-json-path={json_path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        exit_code=ExitCode.TESTS_FAILED,
    )
    report = load_report(json_path)
    assert report["exit_code"] == 1
    assert report["failures"] == [
        {
            "type": "ServerError",
            "code": "ST101",
            "title": "Server error",
            "severity": "critical",
            "count": 1,
            "operations": ["GET /api/failure"],
        }
    ]


def test_valid_rates_count_held_back_oversized_strings_with_other_coverage_cases(ctx, cli, json_path):
    app = ctx.openapi.make_flask_app(
        {
            "/notes": {
                "post": {
                    "requestBody": ctx.openapi.request_body(
                        {
                            "type": "object",
                            "properties": {"note": {"type": "string"}},
                            "required": ["note"],
                            "additionalProperties": False,
                        }
                    ),
                    "responses": {"201": {"description": "Stored"}, "400": {"description": "Too long"}},
                }
            }
        }
    )

    @app.route("/notes", methods=["POST"])
    def notes():
        if len(request.get_data()) > 1000:
            return jsonify({"detail": "Too long"}), 400
        return jsonify({}), 201

    cli.run_openapi_app(
        app,
        f"--report-json-path={json_path}",
        "--phases=coverage",
        "--mode=positive",
        "--exclude-checks=positive_data_acceptance",
    )

    assert load_report(json_path)["valid_rates"] == {
        "POST /notes": {"coverage": {"accepted": 1, "unreachable": 0, "conflicts": 0, "rejected": 1}}
    }


def test_missing_parent_directory(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    target = tmp_path / "missing" / "report.json"
    cli.run_and_assert(
        api.schema_url,
        f"--report-json-path={target}",
        "--max-examples=1",
        "--phases=fuzzing",
    )
    assert load_report(target)["operations"]["tested"] == 1


def test_fuzz_report(ctx, cli, json_path):
    api = ctx.openapi.apps.success()
    cli.main("fuzz", api.schema_url, f"--report-json-path={json_path}", "--max-time=1")
    report = load_report(json_path)
    # `st fuzz` has no phase concept, so the key is present but empty.
    assert report["phases"] is None
    assert report["complete"] is True
    assert report["operations"]["selected"] == 1
    assert report["warnings"]["missing_auth"] == []


def test_report_for_filters_matching_nothing(ctx, cli, json_path):
    api = ctx.openapi.apps.success()
    cli.run_and_assert(
        api.schema_url,
        f"--report-json-path={json_path}",
        "--include-path=/does-not-exist",
        exit_code=2,
    )
    report = load_report(json_path)
    assert (report["exit_code"], report["complete"], report["operations"]) == (
        2,
        True,
        {"total": 1, "selected": 0, "tested": 0, "errored": 0, "skipped": 0, "skip_reasons": []},
    )


LOADING_ERRORS = [{"title": "Schema Loading Error", "count": 1}]


@pytest.fixture
def schema_files(ctx, tmp_path):
    malformed = tmp_path / "broken.json"
    malformed.write_text('{"openapi": "3.0.0", "info": {', encoding="utf-8")
    valid = ctx.openapi.write_schema({"/users": {"get": {}}})
    return {"malformed": str(malformed), "valid": str(valid)}


@pytest.mark.parametrize("command", ["run", "fuzz"])
@pytest.mark.parametrize(
    ("args", "errors"),
    [
        pytest.param(("{malformed}", "--url=http://127.0.0.1:1"), LOADING_ERRORS, id="malformed-schema"),
        pytest.param(("http://127.0.0.1:1/openapi.json",), LOADING_ERRORS, id="unreachable-schema"),
        # A usage error, not a run error: the terminal prints it without an error title.
        pytest.param(("{valid}",), [], id="missing-base-url"),
    ],
)
def test_fatal_error_records_process_exit_code(cli, json_path, schema_files, command, args, errors):
    args = [arg.format(**schema_files) for arg in args]
    result = cli.main(command, *args, f"--report-json-path={json_path}")
    report = load_report(json_path)
    assert (result.exit_code, report["exit_code"], report["stop_reason"], report["errors"]) == (
        2,
        2,
        "error",
        errors,
    ), result.stdout
    # Schema loading fails, so there is no engine timing to report - not a zero-length run.
    assert (report["started_at"], report["running_time"], report["complete"], report["operations"]) == (
        None,
        None,
        False,
        None,
    )


@pytest.mark.parametrize("command", [("run", "--max-examples=1"), ("fuzz", "--max-time=1")], ids=["run", "fuzz"])
def test_handler_error_records_process_exit_code(ctx, cli, json_path, command):
    @schemathesis.cli.handler()
    class Broken(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, LoadingFinished):
                raise RuntimeError("oops")

    api = ctx.openapi.apps.success()
    result = cli.main(command[0], api.schema_url, command[1], f"--report-json-path={json_path}")
    assert "CLI Handler Error" in result.stdout
    report = load_report(json_path)
    assert (result.exit_code, report["exit_code"], report["stop_reason"]) == (2, 2, "error")


def test_handler_error_mid_run_records_running_time(ctx, cli, json_path):
    @schemathesis.cli.handler()
    class BrokenOnScenario(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, ScenarioFinished):
                raise RuntimeError("oops")

    api = ctx.openapi.apps.success()
    result = cli.run(api.schema_url, "--max-examples=1", f"--report-json-path={json_path}")
    report = load_report(json_path)
    assert (
        result.exit_code,
        report["exit_code"],
        report["stop_reason"],
        isinstance(report["running_time"], float),
    ) == (
        2,
        2,
        "error",
        True,
    ), result.stdout


DISABLED_PHASE = {"status": "skip", "skip_reason": "disabled"}
NOT_STARTED_PHASE = {"status": "skip", "skip_reason": None}
CUT_PHASE = {"status": "interrupted", "skip_reason": None}


@pytest.mark.parametrize(
    ("event_type", "phase", "enabled", "tested", "skip_reasons", "phases"),
    [
        pytest.param(
            ScenarioFinished,
            PhaseName.COVERAGE,
            "coverage,fuzzing",
            1,
            ["Stopped by an error"],
            {"examples": DISABLED_PHASE, "coverage": CUT_PHASE, "fuzzing": NOT_STARTED_PHASE},
            id="first-phase",
        ),
        pytest.param(
            ScenarioFinished,
            PhaseName.FUZZING,
            "coverage,fuzzing",
            2,
            [],
            {
                "examples": DISABLED_PHASE,
                "coverage": {"status": "success", "skip_reason": None},
                "fuzzing": CUT_PHASE,
            },
            id="second-phase",
        ),
        pytest.param(
            PhaseStarted,
            PhaseName.COVERAGE,
            "fuzzing",
            0,
            ["Stopped by an error"],
            {"examples": DISABLED_PHASE, "coverage": DISABLED_PHASE, "fuzzing": NOT_STARTED_PHASE},
            id="disabled-phase",
        ),
    ],
)
def test_handler_error_during_phase(
    ctx, cli, app_runner, json_path, event_type, phase, enabled, tested, skip_reasons, phases
):
    @schemathesis.cli.handler()
    class BrokenInPhase(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, event_type) and run_ctx.current_phase is phase:
                raise RuntimeError("oops")

    app = ctx.openapi.make_flask_app({"/first": {"get": {}}, "/second": {"get": {}}})
    result = cli.run(
        app_runner.openapi_url(app),
        f"--phases={enabled}",
        "--checks=not_a_server_error",
        "--max-examples=1",
        f"--report-json-path={json_path}",
    )
    report = load_report(json_path)
    assert (report["operations"], report["phases"]) == (
        {
            "total": 2,
            "selected": 2,
            "tested": tested,
            "errored": 0,
            "skipped": 2 - tested,
            "skip_reasons": skip_reasons,
        },
        {**phases, "stateful": NOT_STARTED_PHASE},
    ), result.stdout


@pytest.mark.parametrize(
    ("command", "event_type", "phases"),
    [
        pytest.param(
            ("run", "--phases=fuzzing"),
            ScenarioStarted,
            {
                "examples": DISABLED_PHASE,
                "coverage": DISABLED_PHASE,
                "fuzzing": CUT_PHASE,
                "stateful": NOT_STARTED_PHASE,
            },
            id="run",
        ),
        pytest.param(("fuzz", "--max-time=2"), FuzzScenarioStarted, None, id="fuzz"),
    ],
)
@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        pytest.param(RuntimeError, (2, "error", ["Stopped by an error"]), id="error"),
        pytest.param(KeyboardInterrupt, (130, "interrupted", ["Interrupted"]), id="ctrl-c"),
    ],
)
def test_run_cut_short_before_any_case(ctx, cli, json_path, command, event_type, phases, exception, expected):
    @schemathesis.cli.handler()
    class CutShort(schemathesis.cli.EventHandler):
        def handle_event(self, run_ctx, event) -> None:
            if isinstance(event, event_type):
                raise exception

    api = ctx.openapi.apps.success()
    result = cli.main(command[0], api.schema_url, command[1], f"--report-json-path={json_path}")
    report = load_report(json_path)
    assert (report["exit_code"], report["stop_reason"], report["operations"]["skip_reasons"], report["phases"]) == (
        *expected,
        phases,
    ), result.stdout


@pytest.mark.parametrize("command", [("run", "--max-examples=1"), ("fuzz", "--max-time=1")], ids=["run", "fuzz"])
def test_handler_abort_on_start_records_process_exit_code(ctx, cli, json_path, command):
    @schemathesis.cli.handler()
    class AbortOnStart(schemathesis.cli.EventHandler):
        def start(self, run_ctx) -> None:
            raise click.Abort

    api = ctx.openapi.apps.success()
    result = cli.main(command[0], api.schema_url, command[1], f"--report-json-path={json_path}")
    report = load_report(json_path)
    assert (result.exit_code, report["exit_code"], report["stop_reason"], result.stdout) == (2, 2, "error", "")


def test_hook_error_records_process_exit_code(ctx, cli, json_path):
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def after_load_schema(context, schema):
    raise ZeroDivisionError("oops")
"""
    )
    api = ctx.openapi.apps.success()
    result = cli.run(api.schema_url, f"--report-json-path={json_path}", hooks=module)
    report = load_report(json_path)
    assert (result.exit_code, report["exit_code"], report["stop_reason"], report["errors"]) == (
        2,
        2,
        "error",
        [{"title": "Hook Error", "count": 1}],
    ), result.stdout


def test_json_and_fuzz_output_handlers_are_built_in(json_path):
    assert (is_built_in_handler(JsonReportHandler(json_path)), is_built_in_handler(FuzzOutputHandler())) == (True, True)


def test_valid_rates_include_skipped_duplicates_across_phases(ctx, cli, json_path):
    calls = []
    app = ctx.openapi.make_flask_app({"/items": {"get": {}}})

    @app.route("/items")
    def items():
        calls.append(request.path)
        return {"ok": True}

    cli.run_openapi_app(
        app,
        "--phases=coverage,fuzzing",
        "--mode=positive",
        "--generation-unique-inputs",
        "--max-examples=5",
        "--seed=1",
        f"--report-json-path={json_path}",
    )
    assert (calls, load_report(json_path)["valid_rates"]) == (
        ["/items"],
        {
            "GET /items": {
                "coverage": {"accepted": 1, "unreachable": 0, "conflicts": 0, "rejected": 0},
                "fuzzing": {"accepted": 1, "unreachable": 0, "conflicts": 0, "rejected": 0},
            }
        },
    )
