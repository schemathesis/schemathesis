import subprocess
import sys
from xml.etree import ElementTree

import pytest
from _pytest.main import ExitCode
from flask import jsonify, request

from test.utils import allure_results


def test_allure_result_files_written(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success_and_failure()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(
        api.schema_url,
        f"--report-allure-path={allure_dir}",
        "--checks=not_a_server_error",
        exit_code=ExitCode.TESTS_FAILED,
    )
    for data in allure_results(allure_dir):
        assert "name" in data
        assert data["status"] in ("passed", "failed", "broken", "skipped")
        assert data["testCaseId"] == data["historyId"]
        assert any(lbl["name"] == "framework" and lbl["value"] == "schemathesis" for lbl in data["labels"])


def test_allure_report_via_config(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success_and_failure()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(
        api.schema_url,
        exit_code=ExitCode.TESTS_FAILED,
        config={"reports": {"allure": {"path": str(allure_dir)}}},
    )
    assert any(allure_dir.glob("*-result.json"))


def test_allure_failure_has_reproduce_attachment(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(
        api.schema_url,
        f"--report-allure-path={allure_dir}",
        "--checks=not_a_server_error",
        exit_code=ExitCode.TESTS_FAILED,
    )
    results = allure_results(allure_dir)
    failed = [r for r in results if r["status"] == "failed"]
    assert failed, "Expected at least one failed result"
    step_messages = [s["statusDetails"]["message"] for r in failed for s in r.get("steps", [])]
    assert step_messages
    assert any("curl" in m.lower() for m in step_messages)


def test_coverage_unspecified_method_in_reports(ctx, cli, tmp_path):
    # See GH-3699
    allure_dir = tmp_path / "allure-results"
    xml_path = tmp_path / "junit.xml"
    app = ctx.openapi.make_flask_app({"/users": {"get": {}}})

    @app.route("/users", methods=["GET", "DELETE", "POST", "PUT", "PATCH", "HEAD"])
    def users():
        return jsonify([])

    assert (
        cli.run_openapi_app(
            app,
            "--phases=coverage",
            f"--report-allure-path={allure_dir}",
            f"--report-junit-path={xml_path}",
            "--checks=unsupported_method",
        ).exit_code
        == ExitCode.TESTS_FAILED
    )

    titles = [
        step["statusDetails"]["message"].splitlines()[0]
        for result in allure_results(allure_dir)
        for step in result.get("steps", [])
    ]
    assert titles == ["- ST204 Wrong response to undeclared method"]
    assert ElementTree.parse(xml_path).getroot().attrib["failures"] == "1"


def test_allure_no_report_without_flag(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    cli.run_and_assert(api.schema_url)
    assert not list(tmp_path.glob("**/*-result.json"))


def test_allure_broken_status_on_non_fatal_error(ctx, cli, tmp_path):
    api = ctx.openapi.apps.invalid()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(api.schema_url, f"--report-allure-path={allure_dir}", exit_code=ExitCode.TESTS_FAILED)
    results = allure_results(allure_dir)
    broken = [r for r in results if r["status"] == "broken"]
    assert broken
    assert broken[0]["statusDetails"]["message"]


def test_allure_results_in_timestamped_dir_when_no_explicit_path(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    cli.run_and_assert(api.schema_url, "--report=allure", f"--report-dir={tmp_path}")
    allure_dirs = [d for d in tmp_path.iterdir() if d.is_dir() and d.name.startswith("allure-")]
    assert len(allure_dirs) == 1
    assert list(allure_dirs[0].glob("*-result.json"))


def test_allure_stateful_phase_produces_result(ctx, cli, tmp_path):
    api = ctx.openapi.apps.users_crud()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(
        api.schema_url,
        f"--report-allure-path={allure_dir}",
        # This one won't fail
        "--checks=use_after_free",
        "--phases=stateful",
        "--max-examples=5",
    )
    for data in allure_results(allure_dir):
        assert data["status"] in ("passed", "failed", "broken", "skipped")
        assert not any(lbl["name"] == "feature" for lbl in data["labels"])


def test_examples_phase_skip_cleared_when_coverage_runs(ctx, cli, tmp_path):
    # `success` has no inline examples, so the Examples phase skips it while the Coverage phase runs.
    api = ctx.openapi.apps.success()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(
        api.schema_url,
        f"--report-allure-path={allure_dir}",
        "--phases=examples,coverage",
        "--checks=all",
    )
    for data in allure_results(allure_dir):
        assert data["status"] != "skipped"
        assert data.get("statusDetails", {}).get("message") != "No examples in schema"


def test_allure_layer_label(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    allure_dir = tmp_path / "allure-results"
    cli.run_and_assert(api.schema_url, f"--report-allure-path={allure_dir}")
    data = allure_results(allure_dir)[0]
    assert any(lbl["name"] == "layer" and lbl["value"] == "API" for lbl in data["labels"])


def test_allure_path_with_null_byte_reports_clean_error(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert cli.run(api.schema_url, config={"reports": {"allure": {"path": "d\x00"}}}) == snapshot_cli


BLOCK_ALLURE_AND_RUN = """
import sys
sys.modules["allure_commons"] = None
from schemathesis.cli import schemathesis
schemathesis(sys.argv[1:])
"""


@pytest.mark.parametrize(
    ("args", "config"),
    [
        (["run", "--report=allure,junit"], ""),
        (["fuzz", "--report=allure,junit"], ""),
        (["run"], "[reports.allure]\nenabled = true\n[reports.junit]\nenabled = true\n"),
    ],
    ids=["run", "fuzz", "config-file"],
)
def test_missing_allure_extra(tmp_path, args, config):
    config_path = tmp_path / "schemathesis.toml"
    config_path.write_text(config)
    result = subprocess.run(
        [sys.executable, "-c", BLOCK_ALLURE_AND_RUN, *args, "http://127.0.0.1:1/openapi.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert (result.returncode, result.stderr.splitlines()[-1]) == (
        1,
        "Error: Allure reports require the `allure` extra: `pip install 'schemathesis[allure]'`",
    )
    assert list(tmp_path.iterdir()) == [config_path]


def test_allure_path_displayed(ctx, cli, tmp_path, snapshot_cli):
    api = ctx.openapi.apps.success()
    assert (
        cli.run(
            api.schema_url,
            f"--report-allure-path={tmp_path / 'allure-results'}",
            f"--report-junit-path={tmp_path / 'junit.xml'}",
            "--max-examples=1",
        )
        == snapshot_cli
    )


# The example value causes a server error; the coverage phase adds a milder failure.
def test_allure_labels_include_api_title_and_highest_severity(ctx, cli, tmp_path):
    parameter = ctx.openapi.parameter("query", "id", {"type": "integer", "example": 1}, required=False)
    app = ctx.openapi.make_flask_app(
        {"/items": {"get": {"parameters": [parameter], "responses": {"200": {"description": "OK"}}}}}
    )

    @app.route("/items")
    def items():
        if request.args.get("id") == "1":
            return jsonify({}), 500
        return jsonify([])

    allure_dir = tmp_path / "allure-results"
    result = cli.run_openapi_app(
        app,
        f"--report-allure-path={allure_dir}",
        "--checks=not_a_server_error,negative_data_rejection",
        "--phases=examples,coverage",
        "--continue-on-failure",
    )
    assert result.exit_code == ExitCode.TESTS_FAILED, result.stdout
    (data,) = allure_results(allure_dir)
    assert [step["statusDetails"]["message"].splitlines()[0] for step in data["steps"]] == [
        "- ST101 Server error",
        "- ST201 Schema-violating request accepted",
    ]
    assert {(lbl["name"], lbl["value"]) for lbl in data["labels"]} == {
        ("story", "GET /items"),
        ("framework", "schemathesis"),
        ("layer", "API"),
        ("epic", "Test"),
        ("severity", "blocker"),
    }
