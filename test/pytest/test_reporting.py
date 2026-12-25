import pathlib
import re
from xml.etree import ElementTree

import pytest
from flask import request

from schemathesis.core.failures import AuthScenario, IgnoredAuth
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.pytest.xdist import deserialize_recorder, serialize_recorder
from test.pytest.utils import allure_outcomes, make_pytest_outcome_test
from test.utils import allure_results, load_json_or_fail, load_yaml_or_fail


def _make_xdist_test(ctx, testdir, content, base_url, paths=None):
    if paths is None:
        paths = {"/users": {"get": {"responses": {"200": {"description": "OK"}}}}}
    schema_dict = ctx.openapi.build_schema(paths)
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings

schema = schemathesis.openapi.from_dict({schema_dict!r})
schema.config.update(base_url="{base_url}")

{content}
"""
    )


def _junit_outcomes(report_path):
    outcomes = {}
    for test_case in ElementTree.parse(report_path).findall(".//testcase"):
        if len(test_case) == 0:
            kind = "passed"
            message = ""
        else:
            kind = test_case[0].tag
            raw_message = test_case[0].attrib.get("message", "")
            message = raw_message.splitlines()[0] if raw_message else ""
            if message.startswith("ConnectionError: "):
                message = "ConnectionError"
        outcomes[test_case.attrib["name"]] = (kind, message)
    return outcomes


@pytest.mark.parametrize(
    ("outcome", "junit", "allure", "xdist"),
    [
        ("check_failure", ("failure", "ST101"), ("failed", ""), False),
        ("assertion", ("failure", "boom"), ("failed", "boom"), False),
        ("runtime_error", ("error", "RuntimeError: bug"), ("broken", "RuntimeError: bug"), False),
        (
            "unsatisfiable",
            ("error", "Unsatisfiable: Cannot generate test data for request body (application/json)"),
            ("broken", "Unsatisfiable: Cannot generate test data for request body (application/json)"),
            False,
        ),
        ("network_error", ("error", "ConnectionError"), ("broken", "ConnectionError"), False),
        (
            "schema_error",
            ("error", "InvalidSchema: Unresolvable reference in the schema"),
            ("broken", "InvalidSchema: Unresolvable reference in the schema"),
            False,
        ),
        ("skip", ("skipped", "why"), ("skipped", "why"), False),
        ("mark_skip", ("skipped", "why"), ("skipped", "why"), False),
        # Workers forward the outcome as a status name and message, the same for every outcome.
        ("runtime_error", ("error", "RuntimeError: bug"), ("broken", "RuntimeError: bug"), True),
        ("skip", ("skipped", "why"), ("skipped", "why"), True),
    ],
    ids=[
        "check_failure",
        "assertion",
        "runtime_error",
        "unsatisfiable",
        "network_error",
        "schema_error",
        "skip",
        "mark_skip",
        "runtime_error-xdist",
        "skip-xdist",
    ],
)
def test_reports_use_pytest_outcome(testdir, tmp_path, ctx, outcome, junit, allure, xdist):
    junit_path = tmp_path / "report.xml"
    allure_dir = tmp_path / "allure-results"
    label = make_pytest_outcome_test(
        testdir,
        ctx,
        outcome,
        f'schema.config.reports.update(junit_path=r"{junit_path}", allure_path=r"{allure_dir}")',
    )
    args = ("-n", "2") if xdist else ()

    testdir.runpytest(*args)

    assert (_junit_outcomes(junit_path), allure_outcomes(allure_dir)) == ({label: junit}, {label: allure})


def test_reports_written_via_config(testdir, ctx):
    api = ctx.openapi.apps.success()
    # Each report goes into its own directory that does not exist yet.
    cassette_path = str(testdir.tmpdir.join("vcr", "cassette.yaml"))
    har_path = str(testdir.tmpdir.join("har", "cassette.har"))
    report_path = str(testdir.tmpdir.join("junit", "report.xml"))
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(vcr_path=r"{cassette_path}", har_path=r"{har_path}", junit_path=r"{report_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
""",
    )
    result = testdir.runpytest("-s")
    result.assert_outcomes(passed=1)

    assert load_yaml_or_fail(cassette_path)["http_interactions"]
    assert load_json_or_fail(har_path)["log"]["entries"]
    test_cases = ElementTree.parse(report_path).findall(".//testcase")
    assert test_cases
    assert all(tc.find("failure") is None for tc in test_cases)


def test_reports_record_check_failures(testdir, tmp_path, ctx):
    api = ctx.openapi.apps.failure()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    report_path = str(testdir.tmpdir.join("report.xml"))
    allure_dir = tmp_path / "allure-results"
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(vcr_path=r"{cassette_path}", junit_path=r"{report_path}", allure_path=r"{allure_dir}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate()
""",
        schema_name="simple_openapi.yaml",
        paths={"/failure": {"get": {"responses": {"500": {"description": "Internal Server Error"}}}}},
    )
    result = testdir.runpytest("-s")
    result.assert_outcomes(failed=1)

    cassette = load_yaml_or_fail(cassette_path)
    all_checks = [c for i in cassette["http_interactions"] for c in i["checks"]]
    assert any(c["status"] == "FAILURE" for c in all_checks)
    assert ElementTree.parse(report_path).findall(".//testcase/failure")
    failed = next(r for r in allure_results(allure_dir) if r["status"] == "failed")
    assert any("curl" in step["statusDetails"]["message"].lower() for step in failed.get("steps", []))


def test_vcr_report_hand_built_case_has_null_metadata(testdir, ctx):
    api = ctx.openapi.apps.success()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(vcr_path=r"{cassette_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.operation.Case().call()
""",
        paths={"/success": {"get": {}}},
    )
    testdir.runpytest().assert_outcomes(passed=1)

    cassette = load_yaml_or_fail(cassette_path)
    assert cassette["http_interactions"]
    assert {(interaction["status"], interaction["metadata"]) for interaction in cassette["http_interactions"]} == {
        ("SKIP", None)
    }


def test_vcr_report_no_interactions_when_call_raises(testdir, ctx):
    api = ctx.openapi.apps.success()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(vcr_path=r"{cassette_path}")

@schemathesis.hook
def before_call(context, case, kwargs):
    raise ConnectionError("simulated network failure")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
""",
    )
    result = testdir.runpytest("-s")
    result.assert_outcomes(failed=1)

    cassette = load_yaml_or_fail(cassette_path)
    assert cassette["http_interactions"] is None


def test_vcr_report_leaves_out_network_errors_outside_api_tests(testdir, tmp_path, app_runner):
    cassette_path = tmp_path / "cassette.yaml"
    testdir.make_test(
        f"""
import requests

schema.config.update(base_url="http://127.0.0.1:{app_runner.run_resetting_server()}")
schema.config.reports.update(vcr_path=r"{cassette_path}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    with pytest.raises(requests.ConnectionError):
        case.call()

def test_server_is_down():
    with pytest.raises(requests.ConnectionError):
        schema["/users"]["GET"].Case().call()
""",
    )
    testdir.runpytest("-p", "no:randomly").assert_outcomes(passed=2)

    assert len(load_yaml_or_fail(cassette_path)["http_interactions"]) == 1


def test_reports_written_via_xdist(testdir, ctx):
    api = ctx.openapi.apps.success()
    # Does not exist before the run.
    report_dir = testdir.tmpdir.join("reports")
    har_path = str(testdir.tmpdir.join("cassette.har"))
    junit_path = str(testdir.tmpdir.join("report.xml"))
    ok = {"responses": {"200": {"description": "OK"}}}
    _make_xdist_test(
        ctx,
        testdir,
        f"""
from pathlib import Path
from schemathesis.config import ReportFormat

schema.config.reports.update(
    formats=[ReportFormat.VCR], directory=Path(r"{report_dir}"), har_path=r"{har_path}", junit_path=r"{junit_path}"
)

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
""",
        base_url=f"{api.base_url}/api",
        paths={
            "/users": {
                "get": ok,
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"first_name": {"type": "string"}},
                                    "required": ["first_name"],
                                },
                                "example": {"first_name": "John"},
                            }
                        },
                        "required": True,
                    },
                    **ok,
                },
            },
            "/health": {"get": ok},
        },
    )
    testdir.runpytest("-n", "2").assert_outcomes(passed=3)

    interactions = load_yaml_or_fail(str(report_dir.join("vcr.yaml")))["http_interactions"]
    # The coverage phase also records probes with undeclared methods.
    assert {(i["request"]["method"], i["request"]["uri"]) for i in interactions} >= {
        ("GET", f"{api.base_url}/api/users"),
        ("POST", f"{api.base_url}/api/users"),
        ("GET", f"{api.base_url}/api/health"),
    }
    assert all("generation" in i and "phase" in i for i in interactions)
    examples = [i for i in interactions if i["phase"]["name"] == "examples"]
    assert examples
    assert all(i["request"]["body"] is not None for i in examples)
    assert len(load_json_or_fail(har_path)["log"]["entries"]) == len(interactions)
    assert _junit_outcomes(junit_path) == {
        "GET /users": ("passed", ""),
        "POST /users": ("passed", ""),
        "GET /health": ("passed", ""),
    }


def test_xdist_worker_records_each_case_once(testdir, ctx):
    api = ctx.openapi.apps.success()
    junit_path = str(testdir.tmpdir.join("report.xml"))
    ok = {"get": {"responses": {"200": {"description": "OK"}}}}
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(junit_path=r"{junit_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    assert len(schema.hooks.get_all_by_name("after_call")) == 1
    case.call()
""",
        base_url=f"{api.base_url}/api",
        paths={f"/success{index}": ok for index in range(6)},
    )
    testdir.runpytest("-n", "2").assert_outcomes(passed=6)

    assert _junit_outcomes(junit_path) == {f"GET /success{index}": ("passed", "") for index in range(6)}


def test_lazy_vcr_report_via_xdist_skips_tests_without_calls(testdir, ctx):
    api = ctx.openapi.apps.success_and_failure()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    testdir.makepyfile(
        f"""
import pytest
import schemathesis
from hypothesis import Phase, settings

@pytest.fixture
def api_schema():
    schema = schemathesis.openapi.from_url("{api.schema_url}")
    schema.config.reports.update(vcr_path=r"{cassette_path}")
    return schema

lazy_schema = schemathesis.pytest.from_fixture("api_schema")

@lazy_schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    assert case.path != "/api/failure"
    case.call()
"""
    )
    result = testdir.runpytest("-n", "2")
    result.assert_outcomes(failed=1, passed=1)

    cassette = load_yaml_or_fail(cassette_path)
    assert [interaction["request"]["uri"] for interaction in cassette["http_interactions"]] == [
        f"{api.base_url}/api/success"
    ]


def test_reports_record_check_failures_via_xdist(testdir, ctx):
    api = ctx.openapi.apps.failure()
    report_path = str(testdir.tmpdir.join("report.xml"))
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(junit_path=r"{report_path}", vcr_path=r"{cassette_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate()
""",
        base_url=f"{api.base_url}/api",
        paths={"/failure": {"get": {"responses": {"500": {"description": "Internal Server Error"}}}}},
    )
    testdir.runpytest("-n", "2").assert_outcomes(failed=1)

    assert ElementTree.parse(report_path).findall(".//testcase/failure")
    checks = [check for i in load_yaml_or_fail(cassette_path)["http_interactions"] for check in i["checks"]]
    assert any(check["status"] == "FAILURE" for check in checks)


def test_xdist_no_report_configured(testdir, ctx):
    # Workers send data even with no reports configured; the controller skips it when no writers are open.
    api = ctx.openapi.apps.success()
    _make_xdist_test(
        ctx,
        testdir,
        """
@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
""",
        base_url=f"{api.base_url}/api",
    )
    result = testdir.runpytest("-n", "2")
    result.assert_outcomes(passed=1)


def test_xdist_worker_crash_keeps_finished_results(testdir, ctx):
    api = ctx.openapi.apps.success()
    junit_path = str(testdir.tmpdir.join("report.xml"))
    ok = {"get": {"responses": {"200": {"description": "OK"}}}}
    _make_xdist_test(
        ctx,
        testdir,
        f"""
import os

schema.config.reports.update(junit_path=r"{junit_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    if case.path == "/crash":
        os._exit(1)
    case.call()
""",
        base_url=f"{api.base_url}/api",
        paths={"/success": ok, "/crash": ok},
    )
    result = testdir.runpytest("-n", "1")
    assert "INTERNALERROR" not in "\n".join(result.outlines + result.errlines)
    assert _junit_outcomes(junit_path) == {"GET /success": ("passed", "")}


@pytest.mark.parametrize("explicit_seed", [None, 42])
def test_xdist_workers_share_reported_seed(testdir, ctx, explicit_seed):
    api = ctx.openapi.apps.success()
    cassette_path = testdir.tmpdir.join("cassette.yaml")
    seeds_dir = testdir.mkdir("seeds")
    schema_dict = ctx.openapi.build_schema({"/success": {"get": {}}})
    seed_setup = "" if explicit_seed is None else f"schema.config.seed = {explicit_seed}"
    content = f"""
import os
import pathlib

import schemathesis
from hypothesis import settings

schema = schemathesis.openapi.from_dict({schema_dict!r})
schema.config.update(base_url="{api.base_url}/api")
{seed_setup}
schema.config.reports.update(vcr_path=r"{cassette_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
    worker = os.environ["PYTEST_XDIST_WORKER"]
    pathlib.Path(r"{seeds_dir}", worker).write_text(str(schema.config.seed))
"""
    # `loadfile` sends one file to each worker
    testdir.makepyfile(test_first=content, test_second=content)

    result = testdir.runpytest("-n", "2", "--dist=loadfile")
    result.assert_outcomes(passed=2)

    reported_seed = load_yaml_or_fail(str(cassette_path))["seed"]
    worker_seeds = {path.basename: int(path.read_text("utf-8")) for path in seeds_dir.listdir()}
    assert worker_seeds == {"gw0": reported_seed, "gw1": reported_seed}
    if explicit_seed is not None:
        assert reported_seed == explicit_seed


def test_vcr_report_network_error_via_xdist(testdir, ctx, app_runner):
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
import requests

schema.config.reports.update(vcr_path=r"{cassette_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    try:
        case.call()
    except requests.ConnectionError:
        pass
""",
        base_url=f"http://127.0.0.1:{app_runner.run_resetting_server()}",
    )
    result = testdir.runpytest("-n", "2")
    result.assert_outcomes(passed=1)

    cassette = load_yaml_or_fail(cassette_path)
    interactions = cassette["http_interactions"]
    assert len(interactions) >= 1
    assert all(i["response"] is None for i in interactions)
    assert all(i["status"] == "ERROR" for i in interactions)


def test_two_schemas_same_vcr_path_via_xdist(testdir, ctx):
    # Two schemas with VCR and no explicit path share a default filename; a schema-id suffix keeps them apart.
    api = ctx.openapi.apps.success()
    report_dir = str(testdir.tmpdir.mkdir("reports"))
    schema_a = ctx.openapi.build_schema(
        {"/users": {"get": {}}},
        info={"title": "A", "description": "", "version": "0.1.0"},
    )
    schema_b = ctx.openapi.build_schema(
        {"/health": {"get": {}}},
        info={"title": "B", "description": "", "version": "0.1.0"},
    )
    testdir.makepyfile(
        f"""
import schemathesis
from schemathesis.config import ReportFormat
from pathlib import Path
from hypothesis import settings

schema_a = schemathesis.openapi.from_dict({schema_a!r})
schema_a.config.update(base_url="{api.base_url}/api")
schema_a.config.reports.update(formats=[ReportFormat.VCR], directory=Path(r"{report_dir}"))

schema_b = schemathesis.openapi.from_dict({schema_b!r})
schema_b.config.update(base_url="{api.base_url}/api")
schema_b.config.reports.update(formats=[ReportFormat.VCR], directory=Path(r"{report_dir}"))

@schema_a.parametrize()
@settings(max_examples=1)
def test_schema_a(case):
    case.call()

@schema_b.parametrize()
@settings(max_examples=1)
def test_schema_b(case):
    case.call()
"""
    )
    result = testdir.runpytest("-n", "2")
    result.assert_outcomes(passed=2)

    suffixed = sorted(pathlib.Path(report_dir).glob("vcr-*.yaml"))
    assert len(suffixed) == 2
    for f in suffixed:
        cassette = load_yaml_or_fail(f)
        assert "http_interactions" in cassette
        assert len(cassette["http_interactions"]) >= 1


def test_xdist_writer_open_failure(testdir, ctx):
    # HAR fails to open after VCR (its path is a directory), so the VCR writer must close before re-raising.
    api = ctx.openapi.apps.success()
    vcr_path = str(testdir.tmpdir.join("cassette.yaml"))
    har_path = str(testdir.tmpdir.join("cassette.har"))
    testdir.tmpdir.mkdir("cassette.har")
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(vcr_path=r"{vcr_path}", har_path=r"{har_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call()
""",
        base_url=f"{api.base_url}/api",
    )
    result = testdir.runpytest("-n", "2")
    # The writer open failure surfaces as a session error.
    assert result.ret != 0
    # The VCR writer opened before HAR failed, so its file has the cassette header.
    with open(vcr_path) as f:
        content = f.read()
    assert "recorded_with" in content


def test_reports_written_for_stateful_test(ctx, testdir, tmp_path):
    api = ctx.openapi.apps.users_crud()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    har_path = str(testdir.tmpdir.join("cassette.har"))
    report_path = str(testdir.tmpdir.join("report.xml"))
    allure_dir = tmp_path / "allure-results"
    testdir.make_test(
        f"""
schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")
schema.config.reports.update(
    vcr_path=r"{cassette_path}", har_path=r"{har_path}", junit_path=r"{report_path}", allure_path=r"{allure_dir}"
)
TestCase = schema.as_state_machine().TestCase
""",
    )
    result = testdir.runpytest("-s")
    result.assert_outcomes(failed=1)

    interactions = load_yaml_or_fail(cassette_path)["http_interactions"]
    assert "request" in interactions[0]
    assert "response" in interactions[0]
    entries = load_json_or_fail(har_path)["log"]["entries"]
    assert "request" in entries[0]
    assert "response" in entries[0]
    tree = ElementTree.parse(report_path)
    assert tree.findall(".//testcase")
    assert tree.findall(".//failure")
    assert allure_outcomes(allure_dir) == {"Stateful tests": ("failed", "")}


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_missing_allure_extra_keeps_other_test_results(ctx, testdir, xdist):
    api = ctx.openapi.apps.success()
    testdir.makeconftest('import sys\n\nsys.modules["allure_commons"] = None')
    testdir.makepyfile(
        f"""
import schemathesis

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.reports.update(allure_path="reports/allure", junit_path="reports/junit.xml")
APIWorkflow = schema.as_state_machine().TestCase

@schema.parametrize()
def test_api(case):
    case.call_and_validate()

def test_unrelated():
    assert 1 == 2
"""
    )
    result = testdir.runpytest_subprocess("-p", "no:allure_pytest", *(("-n", "1") if xdist else ()))

    result.assert_outcomes(errors=2, failed=1)
    result.stdout.fnmatch_lines(
        [
            "*UsageError: Allure reports require the `allure` extra: `pip install 'schemathesis[[]allure]'`",
            "*assert 1 == 2",
        ]
    )
    assert not testdir.tmpdir.join("reports").exists()


def test_vcr_report_written_for_stateful_test_via_xdist(ctx, testdir):
    api = ctx.openapi.apps.users_crud()
    cassette_path = str(testdir.tmpdir.join("cassette.yaml"))
    testdir.makepyfile(
        f"""
import schemathesis

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")
schema.config.reports.update(vcr_path=r"{cassette_path}")

TestCase = schema.as_state_machine().TestCase
"""
    )
    result = testdir.runpytest("-n", "2", "--dist=load")
    result.assert_outcomes(failed=1)

    assert pathlib.Path(cassette_path).exists()
    cassette = load_yaml_or_fail(cassette_path)
    interactions = cassette["http_interactions"]
    assert len(interactions) >= 1
    assert "request" in interactions[0]
    assert "response" in interactions[0]


def test_junit_report_for_lazy_schema_without_calls(testdir):
    report_path = str(testdir.tmpdir.join("report.xml"))
    testdir.make_test(
        f"""
schema.config.reports.update(junit_path=r"{report_path}")
lazy_schema = schemathesis.pytest.from_fixture("simple_schema")

@lazy_schema.parametrize()
def test_api(case):
    pass
""",
    )
    testdir.runpytest().assert_outcomes(passed=1)

    assert _junit_outcomes(report_path) == {}


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_junit_reports_for_schemas_with_identical_content(testdir, ctx, xdist):
    first_report_path = str(testdir.tmpdir.join("first.xml"))
    second_report_path = str(testdir.tmpdir.join("second.xml"))
    api = ctx.openapi.apps.success()
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(junit_path=r"{first_report_path}")
other = schemathesis.openapi.from_dict(raw_schema)
other.config.update(base_url="{api.base_url}/api")
other.config.reports.update(junit_path=r"{second_report_path}")
unreported = schemathesis.openapi.from_dict(raw_schema)

@schema.include(path="/success").parametrize()
@settings(max_examples=1)
def test_first_report(case):
    case.call()

@other.include(path="/users").parametrize()
@settings(max_examples=1)
def test_second_report(case):
    case.call()

@unreported.parametrize()
def test_without_report(case):
    raise AssertionError("not reported")
""",
        paths={
            "/success": {"get": {}},
            "/users": {"get": {}},
        },
    )
    args = ("-n", "1") if xdist else ()
    testdir.runpytest("-p", "no:randomly", *args).assert_outcomes(passed=2, failed=2)

    assert _junit_outcomes(first_report_path) == {"GET /success": ("passed", "")}
    assert _junit_outcomes(second_report_path) == {"GET /users": ("passed", "")}


def test_stateful_test_via_xdist_without_reports(ctx, testdir):
    api = ctx.openapi.apps.users_crud()
    testdir.makepyfile(
        f"""
import schemathesis

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")

TestCase = schema.as_state_machine().TestCase
"""
    )
    result = testdir.runpytest("-n", "1")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Undocumented status code*"])


def test_html_report_failed(testdir, ctx, snapshot_html):
    api = ctx.openapi.apps.failure()
    report_dir = testdir.tmpdir.join("report")
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.seed = 42
schema.config.reports.update(html_path=r"{report_dir}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    case.call_and_validate()
""",
        schema=ctx.openapi.build_schema(
            {"/failure": {"get": {"responses": {"500": {"description": "Internal Server Error"}}}}}
        ),
    )
    testdir.runpytest().assert_outcomes(failed=1)

    assert report_dir.join("index.html").read_text("utf-8") == snapshot_html
    assert report_dir.listdir() == [report_dir.join("index.html")]


def test_html_report_passed(testdir, ctx, snapshot_html):
    api = ctx.openapi.apps.success()
    report_dir = testdir.tmpdir.join("report")
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.seed = 42
schema.config.reports.update(html_path=r"{report_dir}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    case.call_and_validate()
""",
        schema=ctx.openapi.build_schema({"/success": {"get": {}}}),
    )
    testdir.runpytest().assert_outcomes(passed=1)

    assert report_dir.join("index.html").read_text("utf-8") == snapshot_html


@pytest.mark.parametrize("outcome", ["assertion", "runtime_error", "skip"])
def test_html_report_uses_pytest_outcome(testdir, ctx, outcome, snapshot_html):
    report_dir = testdir.tmpdir.join("report")
    make_pytest_outcome_test(
        testdir, ctx, outcome, f'schema.config.seed = 42\nschema.config.reports.update(html_path=r"{report_dir}")'
    )

    testdir.runpytest()

    assert report_dir.join("index.html").read_text("utf-8") == snapshot_html


def test_html_report_repeated_check_failure_across_items(testdir, ctx):
    api = ctx.openapi.apps.failure()
    report_dir = testdir.tmpdir.join("report")
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(html_path=r"{report_dir}")

@pytest.mark.parametrize("user", ["alice", "bob"])
@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case, user):
    case.call_and_validate(headers={{"X-User": user}})
""",
        schema=ctx.openapi.build_schema({"/failure": {"get": {}}}),
    )
    testdir.runpytest().assert_outcomes(failed=2)

    assert re.findall(r'class="tf-name"[^>]* title="([^"]+)"', report_dir.join("index.html").read_text("utf-8")) == [
        "Server error",
        "Undocumented status code",
    ]


def test_html_report_operation_tested_and_errored(testdir, ctx):
    api = ctx.openapi.apps.success()
    report_dir = testdir.tmpdir.join("report")
    testdir.make_test(
        f"""
schema.config.update(base_url="{api.base_url}/api")
schema.config.reports.update(html_path=r"{report_dir}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_ok(case):
    case.call_and_validate()

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_err(case):
    raise RuntimeError("boom")
""",
        schema=ctx.openapi.build_schema({"/success": {"get": {}}}),
    )
    testdir.runpytest().assert_outcomes(passed=1, failed=1)

    html = report_dir.join("index.html").read_text("utf-8")
    groups = re.findall(r'<span class="group-title">(\w+)</span><span class="group-count">(\d+)</span>', html)
    assert groups == [("Passed", "1")]


def test_html_report_merged_via_xdist(testdir, ctx, snapshot_html):
    api = ctx.openapi.apps.success_and_failure()
    testdir.makefile(".toml", schemathesis='seed = 42\n\n[reports.html]\npath = "report"\n')
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings, Phase

schema = schemathesis.openapi.from_url("{api.schema_url}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    case.call_and_validate()
"""
    )
    testdir.runpytest("-n", "2").assert_outcomes(passed=1, failed=1)

    assert testdir.tmpdir.join("report", "index.html").read_text("utf-8") == snapshot_html


def reports_section(lines):
    start = next((index for index, line in enumerate(lines) if "Schemathesis reports" in line), len(lines))
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("=")), len(lines))
    return lines[start:end]


@pytest.mark.parametrize("args", [(), ("-n", "2")], ids=["single-process", "xdist"])
def test_report_paths_in_terminal_summary(testdir, ctx, args):
    api = ctx.openapi.apps.success()
    testdir.makefile(
        ".toml",
        schemathesis='[reports.junit]\npath = "junit.xml"\n\n[reports.html]\nenabled = true\npath = "report"\n',
    )
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings, Phase

schema = schemathesis.openapi.from_url("{api.schema_url}")

@schema.parametrize()
@settings(max_examples=1, phases=[Phase.generate])
def test_api(case):
    case.call()
"""
    )
    result = testdir.runpytest(*args)
    result.assert_outcomes(passed=1)

    header, *entries = reports_section(result.outlines)
    # The separator width follows the terminal, which is one column narrower on Windows
    assert header.strip("= ") == "Schemathesis reports"
    # Paths are printed with native separators, as in the CLI's Reports section
    assert entries == [
        "  - JUnit: junit.xml",
        f"  - HTML: {pathlib.Path('report', 'index.html')}",
    ]


@pytest.mark.parametrize("xdist", [False, True], ids=["single-process", "xdist"])
def test_junit_failure_names_failure_code(testdir, ctx, xdist):
    api = ctx.openapi.apps.failure()
    junit_path = str(testdir.tmpdir.join("report.xml"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(junit_path=r"{junit_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate()
""",
        base_url=f"{api.base_url}/api",
        paths={"/failure": {"get": {"responses": {"200": {"description": "OK"}}}}},
    )
    testdir.runpytest(*(("-n", "2") if xdist else ())).assert_outcomes(failed=1)
    assert _junit_outcomes(junit_path) == {"GET /failure": ("failure", "ST101, ST103")}


# Tests using an async client send requests themselves and only validate the responses.
@pytest.mark.parametrize("xdist", [False, True], ids=["single-process", "xdist"])
def test_reports_record_responses_from_own_client(testdir, ctx, xdist):
    api = ctx.openapi.apps.failure()
    junit_path = str(testdir.tmpdir.join("report.xml"))
    har_path = str(testdir.tmpdir.join("report.har"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
import requests

schema.config.reports.update(junit_path=r"{junit_path}", har_path=r"{har_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.validate_response(requests.request(**case.as_transport_kwargs()))
""",
        base_url=f"{api.base_url}/api",
        paths={"/failure": {"get": {"responses": {"200": {"description": "OK"}}}}},
    )
    testdir.runpytest(*(("-n", "2") if xdist else ())).assert_outcomes(failed=1)

    assert (
        _junit_outcomes(junit_path),
        {entry["request"]["url"] for entry in load_json_or_fail(har_path)["log"]["entries"]},
    ) == ({"GET /failure": ("failure", "ST101, ST103")}, {f"{api.base_url}/api/failure"})


@pytest.mark.parametrize(
    ("scenario", "weaknesses"),
    [
        (AuthScenario.NO_AUTH, (("cwe", "306"), ("owasp", "API2:2023"))),
        (AuthScenario.INVALID_AUTH, (("cwe", "1390"), ("owasp", "API2:2023"))),
    ],
    ids=["no-auth", "invalid-auth"],
)
def test_failure_weaknesses_survive_xdist_transport(case_factory, scenario, weaknesses):
    recorder = ScenarioRecorder(label="GET /users")
    case = case_factory()
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    failure = IgnoredAuth(operation="GET /users", message="", scenario=scenario, case_id=case.id)
    recorder.record_check_failure(name="ignored_auth", case_id=case.id, code_sample="curl", failure=failure)

    restored, _ = deserialize_recorder(serialize_recorder(recorder, 0.0))

    [check] = restored.checks[case.id]
    assert check.failure_info.failure.weaknesses == weaknesses


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
@pytest.mark.parametrize(
    ("checks", "titles"),
    [
        ("not_a_server_error", ["- ST101 Server error", "- ST101 Server error"]),
        (
            "first_check, second_check",
            ["- ST901 Custom check failed: `first_check`", "- ST901 Custom check failed: `second_check`"],
        ),
    ],
    ids=["status-codes", "custom-checks"],
)
def test_reports_show_different_failures_of_one_test(testdir, tmp_path, ctx, checks, titles, xdist):
    examples = {"first": {"value": 500}, "second": {"value": 503}}
    status = {"name": "status", "in": "query", "schema": {"type": "integer"}, "examples": examples}
    paths = {"/users": {"get": {"parameters": [status], "responses": {"200": {"description": "OK"}}}}}
    app = ctx.openapi.make_flask_app(paths)

    @app.route("/users")
    def users():
        return "", int(request.args["status"])

    api = ctx.openapi.serve(app)
    junit_path = tmp_path / "junit.xml"
    allure_dir = tmp_path / "allure-results"
    _make_xdist_test(
        ctx,
        testdir,
        f"""
from hypothesis import Phase
from schemathesis.checks import not_a_server_error

schema.config.reports.update(junit_path=r"{junit_path}", allure_path=r"{allure_dir}")

@schemathesis.check
def first_check(ctx, response, case):
    assert response.status_code != 500

@schemathesis.check
def second_check(ctx, response, case):
    assert response.status_code != 503

@schema.parametrize()
@settings(phases=[Phase.explicit])
def test_api(case):
    case.call_and_validate(checks=[{checks}])
""",
        base_url=api.base_url,
        paths=paths,
    )

    testdir.runpytest(*(("-n", "2") if xdist else ())).assert_outcomes(failed=1)

    (result,) = allure_results(allure_dir)
    reports = [
        "\n".join(step["statusDetails"]["message"] for step in result["steps"]),
        "\n".join(failure.text for failure in ElementTree.parse(junit_path).iter("failure")),
    ]
    assert [sorted(line for line in text.splitlines() if line.startswith("- ")) for text in reports] == [titles, titles]


# The test sends requests with its own client, as tests using an async client do.
@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_gitlab_report_written_via_config(testdir, ctx, xdist):
    api = ctx.openapi.apps.failure()
    report_path = str(testdir.tmpdir.join("report.json"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
import requests

schema.config.reports.update(gitlab_path=r"{report_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    response = requests.request(**case.as_transport_kwargs(), data=b"\\xff\\xfe")
    case.validate_response(schemathesis.Response.from_any(response))
""",
        base_url=api.base_url,
        paths=api.spec["paths"],
    )
    args = ("-n", "2") if xdist else ()
    testdir.runpytest(*args)

    report = load_json_or_fail(report_path)
    assert [
        (
            v["identifiers"][0]["value"],
            v["location"]["method"],
            v["location"]["path"],
            v["location"]["param"],
            v["evidence"]["request"]["body"],
        )
        for v in report["vulnerabilities"]
    ] == [("not_a_server_error", "GET", "/api/failure", "", "<BINARY>")]


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_gitlab_report_ignored_auth_identifiers_match_across_modes(ctx, testdir, xdist):
    api = ctx.openapi.apps.bearer_auth_ignored()
    report_path = str(testdir.tmpdir.join("report.json"))
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings
from schemathesis.specs.openapi.checks import ignored_auth

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")
schema.config.reports.update(gitlab_path=r"{report_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate(headers={{"Authorization": "Bearer valid"}}, checks=[ignored_auth])
"""
    )
    args = ("-n", "2") if xdist else ()
    testdir.runpytest(*args)

    [vulnerability] = load_json_or_fail(report_path)["vulnerabilities"]
    assert (
        [(i["type"], i["value"]) for i in vulnerability["identifiers"]],
        vulnerability["severity"],
    ) == (
        [("schemathesis_check", "ignored_auth"), ("cwe", "306"), ("owasp", "API2:2023")],
        "Critical",
    )


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_gitlab_report_written_for_stateful_test(ctx, testdir, xdist):
    api = ctx.openapi.apps.linked_get_server_error()
    report_path = str(testdir.tmpdir.join("report.json"))
    testdir.makepyfile(
        f"""
import requests
import schemathesis

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")
schema.config.reports.update(gitlab_path=r"{report_path}")

class Workflow(schema.as_state_machine()):
    def call(self, case, **kwargs):
        return schemathesis.Response.from_any(requests.request(**case.as_transport_kwargs()))

TestCase = Workflow.TestCase
"""
    )
    args = ("-n", "2", "--dist=load") if xdist else ()
    testdir.runpytest(*args)

    assert {
        (v["location"]["method"], v["location"]["path"]) for v in load_json_or_fail(report_path)["vulnerabilities"]
    } == {("GET", "/api/items/{item_id}")}


MIXED_SUITE = """
schema.config.reports.update({report})

@schema.include(path="/api/failure").parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate()

TestCase = schema.include(path_regex="^/api/items").as_state_machine().TestCase
"""


def test_junit_report_keeps_parametrized_and_stateful_results(ctx, testdir):
    api = ctx.openapi.apps.failure_and_linked_get_server_error()
    report_path = str(testdir.tmpdir.join("report.xml"))
    _make_xdist_test(
        ctx,
        testdir,
        MIXED_SUITE.format(report=f'junit_path=r"{report_path}"'),
        base_url=api.base_url,
        paths=api.spec["paths"],
    )
    testdir.runpytest().assert_outcomes(failed=2)

    assert _junit_outcomes(report_path) == {
        "GET /api/failure": ("failure", "ST101"),
        "Stateful tests": ("failure", "ST101, ST103"),
    }


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_junit_report_attributes_calls_to_the_test_that_made_them(ctx, testdir, xdist):
    api = ctx.openapi.apps.success_and_failure()
    report_path = str(testdir.tmpdir.join("report.xml"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
import pytest
from schemathesis.core.failures import FailureGroup

schema.config.reports.update(junit_path=r"{report_path}")

@schema.include(path="/api/success").parametrize()
@settings(max_examples=1)
def test_success(case):
    case.call_and_validate()
    with pytest.raises(FailureGroup):
        schema["/api/failure"]["GET"].Case().call_and_validate()

@schema.include(path="/api/failure").parametrize()
@settings(max_examples=1)
def test_failure(case):
    pass
""",
        base_url=api.base_url,
        paths=api.spec["paths"],
    )
    testdir.runpytest(*(("-n", "1") if xdist else ())).assert_outcomes(passed=2)

    assert _junit_outcomes(report_path) == {"GET /api/success": ("failure", "ST101")}


def test_reports_without_allure_extra(ctx, testdir):
    api = ctx.openapi.apps.failure()
    report_path = str(testdir.tmpdir.join("report.xml"))
    testdir.makepyfile(
        f"""
import sys

sys.modules["allure_commons"] = None

import schemathesis
from hypothesis import settings

schema = schemathesis.openapi.from_url("{api.schema_url}")
schema.config.update(base_url="{api.base_url}")
schema.config.reports.update(junit_path=r"{report_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate()
"""
    )
    testdir.runpytest_subprocess("-p", "no:allure_pytest").assert_outcomes(failed=1)

    assert _junit_outcomes(report_path) == {"GET /api/failure": ("failure", "ST101")}


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
def test_gitlab_report_keeps_parametrized_and_stateful_findings(ctx, testdir, xdist):
    api = ctx.openapi.apps.failure_and_linked_get_server_error()
    report_path = str(testdir.tmpdir.join("report.json"))
    _make_xdist_test(
        ctx,
        testdir,
        MIXED_SUITE.format(report=f'gitlab_path=r"{report_path}"'),
        base_url=api.base_url,
        paths=api.spec["paths"],
    )
    args = ("-n", "2", "--dist=load") if xdist else ()
    testdir.runpytest(*args).assert_outcomes(failed=2)

    assert sorted(
        (v["location"]["method"], v["location"]["path"], v["identifiers"][0]["value"])
        for v in load_json_or_fail(report_path)["vulnerabilities"]
    ) == [
        ("GET", "/api/failure", "not_a_server_error"),
        ("GET", "/api/items/{item_id}", "not_a_server_error"),
        ("GET", "/api/items/{item_id}", "status_code_conformance"),
    ]


def _gitlab_status_and_findings(ctx, testdir, conftest, args, **modules):
    api = ctx.openapi.apps.success_and_failure()
    report_path = str(testdir.tmpdir.join("report.json"))
    operation = {"get": {"responses": {"200": {"description": "OK"}}}}
    testdir.makeconftest(conftest)
    for name, source in modules.items():
        testdir.makepyfile(**{name: source})
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(gitlab_path=r"{report_path}")

@schema.parametrize()
@settings(max_examples=1)
def test_api(case):
    case.call_and_validate(checks=[schemathesis.checks.not_a_server_error])
""",
        base_url=api.base_url,
        paths={"/api/failure": operation, "/api/success": operation},
    )
    result = testdir.runpytest(*args, no_reraise_ctrlc=True)
    if not pathlib.Path(report_path).exists():
        return result.ret, None, []
    report = load_json_or_fail(report_path)
    return result.ret, report["scan"]["status"], [v["location"]["path"] for v in report["vulnerabilities"]]


# Runs before the second test, after the first one reported its failure.
BEFORE_SECOND_TEST = """
import os

def pytest_runtest_protocol(item):
    if "success" in item.nodeid:
        {action}
"""


@pytest.mark.parametrize("xdist", [False, True], ids=["in-process", "xdist"])
@pytest.mark.parametrize(
    ("action", "args", "status", "findings"),
    [
        ("raise KeyboardInterrupt", (), "failure", ["/api/failure"]),
        ("raise RuntimeError('broken plugin')", (), "failure", ["/api/failure"]),
        ("pass", ("-x",), "success", ["/api/failure"]),
        ("pass", ("-k", "success"), "success", []),
    ],
    ids=["interrupted", "internal-error", "failure-limit", "all-passed"],
)
def test_gitlab_report_scan_status(ctx, testdir, xdist, action, args, status, findings):
    args = (*args, "-n", "1") if xdist else args
    _, *report = _gitlab_status_and_findings(ctx, testdir, BEFORE_SECOND_TEST.format(action=action), args)
    assert report == [status, findings]


INTERRUPT_CONTROLLER = """
def pytest_runtest_logreport(report):
    if "success" in report.nodeid and hasattr(report, "node"):
        raise KeyboardInterrupt
"""
FAIL_SECOND_TEST = """
def pytest_runtest_setup(item):
    if "success" in item.nodeid:
        raise RuntimeError("broken setup")
"""


@pytest.mark.parametrize(
    ("conftest", "args", "exit_code", "status"),
    [
        (INTERRUPT_CONTROLLER, (), pytest.ExitCode.INTERRUPTED, "failure"),
        # The interrupted test counts towards the limit.
        (
            BEFORE_SECOND_TEST.format(action="raise KeyboardInterrupt"),
            ("--maxfail=2",),
            pytest.ExitCode.INTERRUPTED,
            "failure",
        ),
        (
            BEFORE_SECOND_TEST.format(action="item.session.shouldfail = 'time limit'"),
            (),
            pytest.ExitCode.INTERRUPTED,
            "success",
        ),
        # Each worker has a single failure.
        (FAIL_SECOND_TEST, ("-n", "2", "--maxfail=2"), pytest.ExitCode.INTERRUPTED, "success"),
        (BEFORE_SECOND_TEST.format(action="os._exit(1)"), (), pytest.ExitCode.TESTS_FAILED, "success"),
        (
            BEFORE_SECOND_TEST.format(action="os._exit(1)"),
            ("--max-worker-restart=0",),
            pytest.ExitCode.TESTS_FAILED,
            "failure",
        ),
    ],
    ids=[
        "controller-interrupted",
        "worker-interrupted-at-failure-limit",
        "worker-reached-limit",
        "failure-limit-across-workers",
        "crashed-worker-replaced",
        "crashed-worker-not-replaced",
    ],
)
def test_gitlab_report_scan_status_via_xdist(ctx, testdir, conftest, args, exit_code, status):
    assert _gitlab_status_and_findings(ctx, testdir, conftest, ("-n", "1", *args)) == (
        exit_code,
        status,
        ["/api/failure"],
    )


BROKEN_MODULE = {"test_broken": "import missing_module"}
PASSING_MODULE = {"test_a_other": "def test_other(): pass"}
FAILING_MODULE = {"test_a_other": "def test_other(): assert False"}
INTERRUPTING_MODULE = {"test_a_other": "def test_other(): raise KeyboardInterrupt"}
INTERRUPT_COLLECTION = """
import pytest

@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems():
    raise KeyboardInterrupt
"""
CRASH_DURING_TEST = """
import os

def pytest_pyfunc_call():
    os._exit(1)
"""
INTERRUPT_SECOND_TEST = BEFORE_SECOND_TEST.format(action="raise KeyboardInterrupt")


@pytest.mark.parametrize(
    ("modules", "conftest", "args", "status"),
    [
        (BROKEN_MODULE, "", (), "failure"),
        (BROKEN_MODULE | PASSING_MODULE, "", ("-k", "other"), None),
        (BROKEN_MODULE, "", ("--collect-only",), None),
        (PASSING_MODULE, INTERRUPT_COLLECTION, ("-k", "other"), None),
        ({}, INTERRUPT_SECOND_TEST, ("-k", "success"), "failure"),
        ({}, INTERRUPT_SECOND_TEST, ("-k", "success", "-n", "1"), "failure"),
        ({}, CRASH_DURING_TEST, ("-n", "1", "--max-worker-restart=0"), "failure"),
        (INTERRUPTING_MODULE, "", ("-k", "other"), None),
        (INTERRUPTING_MODULE, "", ("-k", "other", "-n", "1"), None),
        (FAILING_MODULE, "", ("-x",), None),
        (FAILING_MODULE, "", ("-x", "-n", "1"), None),
    ],
    ids=[
        "collection-error",
        "collection-error-not-selected",
        "collection-error-collect-only",
        "interrupted-before-selection",
        "interrupted",
        "interrupted-xdist",
        "crashed-worker",
        "interrupted-not-selected",
        "interrupted-not-selected-xdist",
        "failure-limit",
        "failure-limit-xdist",
    ],
)
def test_gitlab_report_when_session_ends_early(ctx, testdir, modules, conftest, args, status):
    _, *report = _gitlab_status_and_findings(ctx, testdir, conftest, args, **modules)
    assert report == [status, []]


@pytest.mark.parametrize(
    ("report", "modules", "conftest", "args", "expected"),
    [
        ("har_path", BROKEN_MODULE, "", (), "*No module named 'missing_module'"),
        ("gitlab_path", BROKEN_MODULE, "", (), "*No module named 'missing_module'"),
        ("har_path", {}, INTERRUPT_SECOND_TEST, ("-k", "success", "-n", "1"), "*received keyboard-interrupt*"),
    ],
    ids=["har", "gitlab", "har-xdist"],
)
def test_unusable_report_path_does_not_hide_why_session_ended(ctx, testdir, report, modules, conftest, args, expected):
    testdir.makeconftest(conftest)
    for name, source in modules.items():
        testdir.makepyfile(**{name: source})
    operation = {"get": {"responses": {"200": {"description": "OK"}}}}
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update({report}={str(testdir.tmpdir)!r})

@schema.parametrize()
def test_api(case):
    pass
""",
        "http://127.0.0.1:1",
        paths={"/api/failure": operation, "/api/success": operation},
    )
    result = testdir.runpytest(*args, no_reraise_ctrlc=True)
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines([expected])
    assert "IsADirectoryError" not in result.stdout.str() + result.stderr.str()


@pytest.mark.parametrize("args", [(), ("-n", "1")], ids=["in-process", "xdist"])
def test_gitlab_report_keeps_findings_when_schema_with_same_report_is_not_reached(ctx, testdir, args):
    schema = ctx.openapi.build_schema({"/last": {"get": {"responses": {"200": {"description": "OK"}}}}})
    last_module = f"""
import schemathesis

schema = schemathesis.openapi.from_dict({schema!r})
schema.config.reports.update(gitlab_path="report.json")

@schema.parametrize()
def test_last(case):
    pass
"""
    _, *report = _gitlab_status_and_findings(ctx, testdir, INTERRUPT_SECOND_TEST, args, test_z_last=last_module)
    assert report == ["failure", ["/api/failure"]]


def test_har_report_keeps_stateful_calls_out_of_later_parametrized_tests(ctx, testdir):
    api = ctx.openapi.apps.linked_get_server_error()
    har_path = str(testdir.tmpdir.join("report.har"))
    _make_xdist_test(
        ctx,
        testdir,
        f"""
schema.config.reports.update(har_path=r"{har_path}")

TestCase = schema.as_state_machine().TestCase

@schema.include(method="GET").parametrize()
@settings(max_examples=1)
def test_api(case):
    pass
""",
        base_url=api.base_url,
        paths=api.spec["paths"],
    )
    testdir.runpytest().assert_outcomes(passed=1, failed=1)

    assert [
        (entry["request"]["method"], entry["request"]["url"].removeprefix(api.base_url))
        for entry in load_json_or_fail(har_path)["log"]["entries"]
    ] == [("POST", "/api/items"), ("GET", "/api/items/1")]
