import json
import platform
import re

import pytest
import strawberry
from flask import jsonify, redirect

from schemathesis.cli.constants import ExitCode
from test.utils import load_json_or_fail

PEERS_AUTH = {
    "auth": [
        {"name": "alice", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey alice"}]},
        {"name": "bob", "fixedHeaders": [{"name": "Authorization", "value": "ApiKey bob"}]},
    ]
}


VOLATILE_HEADERS = {"x-schemathesis-testcaseid", "date", "user-agent", "server", "accept-encoding"}


def normalize(report):
    text = json.dumps(report, sort_keys=True)
    text = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:PORT", text)
    text = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", "TIMESTAMP", text)
    data = json.loads(text)
    for tool in ("analyzer", "scanner"):
        data["scan"][tool]["version"] = "VERSION"
    for vulnerability in data["vulnerabilities"]:
        vulnerability["id"] = "ID"
        for message in ("request", "response"):
            for header in vulnerability["evidence"].get(message, {}).get("headers", []):
                if header["name"].lower() in VOLATILE_HEADERS:
                    header["value"] = "VOLATILE"
    return data


def test_server_error_report(ctx, cli, tmp_path, snapshot, monkeypatch):
    monkeypatch.delenv("CI_JOB_URL", raising=False)
    monkeypatch.delenv("CI_PROJECT_DIR", raising=False)
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report.json"

    cli.run_and_assert(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        exit_code=ExitCode.FAILURES,
    )

    assert normalize(load_json_or_fail(path)) == snapshot


def test_report_without_failures(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    path = tmp_path / "report.json"

    cli.run_and_assert(api.schema_url, f"--report-gitlab-path={path}", "--max-examples=1", "--phases=fuzzing")

    report = normalize(load_json_or_fail(path))
    assert (report["scan"]["status"], report["vulnerabilities"], report["scan"]["scanned_resources"]) == (
        "success",
        [],
        [{"method": "GET", "type": "url", "url": "http://127.0.0.1:PORT/api/success"}],
    )


def test_report_when_schema_never_loads(cli, tmp_path):
    schema = tmp_path / "schema.yaml"
    schema.write_text("{{{ not yaml", encoding="utf-8")
    path = tmp_path / "report.json"

    cli.run_and_assert(str(schema), f"--report-gitlab-path={path}", exit_code=ExitCode.ERROR)

    report = normalize(load_json_or_fail(path))
    assert (
        report["version"],
        report["scan"]["type"],
        report["scan"]["status"],
        report["vulnerabilities"],
    ) == ("15.0.7", "api_fuzzing", "failure", [])


HANDLER_CRASH = """
from schemathesis import cli
from schemathesis.engine import events


@cli.handler()
class BrokenHandler(cli.EventHandler):
    def handle_event(self, ctx, event):
        if isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)):
            raise RuntimeError("broken handler")
"""
INTERRUPT_IN_HANDLER = HANDLER_CRASH.replace('RuntimeError("broken handler")', "KeyboardInterrupt")
INTERRUPT_IN_ENGINE = """
@schemathesis.hook
def before_call(ctx, case, **kwargs):
    raise KeyboardInterrupt
"""


@pytest.mark.parametrize(
    ("command", "hooks", "exit_code"),
    [
        (("run", "--phases=fuzzing", "--max-examples=1"), HANDLER_CRASH, ExitCode.ERROR),
        (("fuzz", "--max-time=2"), HANDLER_CRASH, ExitCode.ERROR),
        (("run", "--phases=fuzzing", "--max-examples=1"), INTERRUPT_IN_HANDLER, ExitCode.INTERRUPTED),
        (("run", "--phases=fuzzing", "--max-examples=1"), INTERRUPT_IN_ENGINE, ExitCode.INTERRUPTED),
        (("fuzz", "--max-time=2"), INTERRUPT_IN_ENGINE, ExitCode.INTERRUPTED),
        # The engine finishes normally here, but there was nothing to scan.
        (("run", "--include-path=/unknown"), None, ExitCode.ERROR),
    ],
    ids=[
        "run-handler-crash",
        "fuzz-handler-crash",
        "interrupt-in-handler",
        "interrupt-in-engine",
        "fuzz-interrupt-in-engine",
        "nothing-tested",
    ],
)
def test_aborted_run_is_a_failed_scan(ctx, cli, tmp_path, command, hooks, exit_code):
    api = ctx.openapi.apps.success()
    path = tmp_path / "report.json"

    result = cli.main(
        command[0],
        api.schema_url,
        *command[1:],
        f"--report-gitlab-path={path}",
        hooks=ctx.write_pymodule(hooks) if hooks is not None else None,
    )

    assert (result.exit_code, load_json_or_fail(path)["scan"]["status"]) == (exit_code, "failure"), result.stdout


@pytest.mark.parametrize(
    ("limit", "stop_reason"),
    [("--max-failures=1", "failure_limit"), ("--max-time=1", "max_time")],
    ids=["max-failures", "max-time"],
)
def test_run_stopped_by_a_limit_is_a_successful_scan(ctx, cli, tmp_path, limit, stop_reason):
    api = ctx.openapi.apps.success_and_failure()
    path = tmp_path / "report.json"
    json_path = tmp_path / "summary.json"

    cli.run_and_assert(
        api.schema_url,
        limit,
        f"--report-gitlab-path={path}",
        f"--report-json-path={json_path}",
        "--phases=fuzzing",
        "--max-examples=1",
        "--checks=not_a_server_error",
        exit_code=ExitCode.FAILURES,
    )

    assert (load_json_or_fail(json_path)["stop_reason"], load_json_or_fail(path)["scan"]["status"]) == (
        stop_reason,
        "success",
    )


DYING_SERVER = """
import os

from flask import Flask, jsonify

app = Flask(__name__)


@app.route("/openapi.json")
def schema():
    paths = {"/data": {"get": {"responses": {"200": {"description": "OK"}}}}}
    return jsonify({"openapi": "3.0.2", "info": {"title": "Test", "version": "1"}, "paths": paths})


@app.route("/data")
def data():
    os._exit(1)


app.run(port=int(os.environ["PORT"]))
"""


@pytest.mark.skipif(platform.system() == "Windows", reason="Requires extra setup on Windows")
def test_run_stopped_by_an_unavailable_server_is_a_failed_scan(cli, subprocess_runner, tmp_path):
    port = subprocess_runner.run_app(DYING_SERVER)
    path = tmp_path / "report.json"

    result = cli.run(
        f"http://127.0.0.1:{port}/openapi.json",
        f"--report-gitlab-path={path}",
        "--phases=fuzzing",
        "--max-examples=1",
    )

    assert "server stopped responding" in result.stdout, result.stdout
    assert (result.exit_code, load_json_or_fail(path)["scan"]["status"]) == (ExitCode.FAILURES, "failure")


def test_report_format_uses_default_path(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()

    cli.run_and_assert(
        api.schema_url, "--report=gitlab", f"--report-dir={tmp_path}", "--max-examples=1", "--phases=fuzzing"
    )

    [report] = tmp_path.glob("gitlab-*.json")
    assert load_json_or_fail(report)["version"] == "15.0.7"


def test_location_includes_base_path_and_keeps_path_template(ctx, cli, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items/{id}": {
                "get": {
                    "parameters": [ctx.openapi.parameter("path", "id", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        servers=[{"url": "/api/v1"}],
    )

    @app.route("/api/v1/items/<int:item_id>")
    def item(item_id):
        return jsonify({}), 500

    path = tmp_path / "report.json"
    cli.run_openapi_app(
        app, f"--report-gitlab-path={path}", "--max-examples=5", "--phases=fuzzing", "--checks=not_a_server_error"
    )

    assert [
        (v["location"]["method"], v["location"]["path"], v["location"]["param"])
        for v in load_json_or_fail(path)["vulnerabilities"]
    ] == [("GET", "/api/v1/items/{id}", "")]


def test_undeclared_method_is_located_at_the_probed_method(ctx, cli, tmp_path):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/items", methods=["GET", "TRACE"])
    def items():
        return jsonify({}), 200

    path = tmp_path / "report.json"
    cli.run_openapi_app(
        app, f"--report-gitlab-path={path}", "--phases=coverage", "--checks=unsupported_method", "--max-examples=1"
    )

    assert [(v["location"]["method"], v["location"]["path"]) for v in load_json_or_fail(path)["vulnerabilities"]] == [
        ("TRACE", "/items")
    ]


def test_redirected_request_is_located_at_the_operation_method(ctx, cli, tmp_path):
    app = ctx.openapi.make_flask_app({"/items": {"post": {"responses": {"201": {"description": "Created"}}}}})

    @app.route("/items", methods=["POST"])
    def create_item():
        return redirect("/landing", code=303)

    @app.route("/landing")
    def landing():
        return jsonify({}), 500

    path = tmp_path / "report.json"
    cli.run_openapi_app(
        app, f"--report-gitlab-path={path}", "--max-examples=1", "--phases=fuzzing", "--checks=not_a_server_error"
    )

    report = load_json_or_fail(path)
    assert (
        [(v["location"]["method"], v["location"]["path"]) for v in report["vulnerabilities"]],
        [resource["method"] for resource in report["scan"]["scanned_resources"]],
    ) == ([("POST", "/items")], ["POST"])


def test_graphql_operations_are_separate_vulnerabilities(ctx, cli, tmp_path):
    @strawberry.type
    class Query:
        @strawberry.field
        def first_field(self) -> str:
            raise RuntimeError("boom")

        @strawberry.field
        def second_field(self) -> str:
            raise RuntimeError("boom")

    api = ctx.graphql.apps.from_schema(strawberry.Schema(Query))
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=5",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        "--continue-on-failure",
    )

    assert sorted(v["location"]["param"] for v in load_json_or_fail(path)["vulnerabilities"]) == [
        "Query.firstField",
        "Query.secondField",
    ]


def test_stateful_failure_is_located_at_failing_operation(ctx, cli, tmp_path):
    api = ctx.openapi.apps.linked_get_server_error()
    path = tmp_path / "report.json"
    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--phases=stateful",
        "--checks=not_a_server_error",
        "--max-examples=10",
    )

    assert {(v["location"]["method"], v["location"]["path"]) for v in load_json_or_fail(path)["vulnerabilities"]} == {
        ("GET", "/api/items/{item_id}")
    }


@pytest.mark.parametrize(
    ("anonymous_status", "identifiers", "severity"),
    [
        (204, [("cwe", "306"), ("owasp", "API2:2023")], "Critical"),
        (401, [("cwe", "1390"), ("owasp", "API2:2023")], "Critical"),
        (400, [], "Unknown"),
    ],
    ids=["missing-credentials", "invalid-credentials", "unexpected-rejection"],
)
def test_ignored_auth_cwe(ctx, cli, tmp_path, anonymous_status, identifiers, severity):
    api = ctx.openapi.apps.bearer_auth_ignored(anonymous_status=anonymous_status)
    path = tmp_path / "report.json"
    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "-H",
        "Authorization: Bearer valid",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=ignored_auth",
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert (
        [(i["type"], i["value"]) for i in vulnerability["identifiers"][1:]],
        vulnerability["severity"],
    ) == (identifiers, severity)


UNLISTED_WEAKNESSES_CHECK = """
import schemathesis
from schemathesis.core.failures import Failure


@schemathesis.check
def mass_assignment(ctx, response, case):
    raise Failure(
        operation=case.operation.label,
        title="Mass assignment",
        message="",
        weaknesses=(("owasp", "API3:2023"), ("capec", "1")),
    )
"""


def test_unlisted_weaknesses_keep_their_identifiers(ctx, cli, tmp_path):
    api = ctx.openapi.apps.success()
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=mass_assignment",
        hooks=ctx.write_pymodule(UNLISTED_WEAKNESSES_CHECK),
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert vulnerability["identifiers"][1:] == [
        {"type": "owasp", "name": "API3:2023", "value": "API3:2023"},
        {"type": "capec", "name": "1", "value": "1"},
    ]


def test_object_level_authorization_cwe(ctx, cli, tmp_path):
    api = ctx.openapi.apps.wfc_owned_orders("vulnerable")
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps(PEERS_AUTH))
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=10",
        "--phases=fuzzing",
        "--checks=object_level_authorization",
        config={"auth": {"wfc": {"path": str(auth), "peers": ["alice", "bob"]}}},
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert vulnerability["identifiers"] == [
        {"type": "schemathesis_check", "name": "object_level_authorization", "value": "object_level_authorization"},
        {"type": "cwe", "name": "CWE-639", "value": "639", "url": "https://cwe.mitre.org/data/definitions/639.html"},
        {
            "type": "owasp",
            "name": "API1:2023 Broken Object Level Authorization",
            "value": "API1:2023",
            "url": "https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/",
        },
    ]


def test_vulnerability_has_reproduction_command_and_har(ctx, cli, tmp_path, monkeypatch):
    monkeypatch.setenv("CI_JOB_URL", "https://gitlab.example.com/group/project/-/jobs/42")
    monkeypatch.setenv("CI_PROJECT_DIR", str(tmp_path))
    api = ctx.openapi.apps.failure()
    path = tmp_path / "gl-api-fuzzing-report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        config={"reports": {"preserve-bytes": True}},
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    har_path = tmp_path / "gl-api-fuzzing-report" / f"{vulnerability['id']}.har"
    entries = load_json_or_fail(har_path)["log"]["entries"]
    assert (
        re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:PORT", vulnerability["details"]["reproduce"]["value"]),
        vulnerability["assets"],
        [
            (entry["request"]["method"], entry["response"]["status"], entry["response"]["content"].get("encoding"))
            for entry in entries
        ],
    ) == (
        "curl -X GET http://127.0.0.1:PORT/api/failure",
        [
            {
                "type": "http_session",
                "name": "HTTP session (HAR)",
                "url": f"https://gitlab.example.com/group/project/-/jobs/42/artifacts/file/gl-api-fuzzing-report/{vulnerability['id']}.har",
            }
        ],
        [("GET", 500, "base64")],
    )


def test_asset_url_is_percent_encoded(ctx, cli, tmp_path, monkeypatch):
    monkeypatch.setenv("CI_JOB_URL", "https://gitlab.example.com/group/project/-/jobs/42")
    monkeypatch.setenv("CI_PROJECT_DIR", str(tmp_path))
    api = ctx.openapi.apps.failure()
    path = tmp_path / "security reports" / "gl report.json"
    path.parent.mkdir()

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert [asset["url"] for asset in vulnerability["assets"]] == [
        "https://gitlab.example.com/group/project/-/jobs/42/artifacts/file/"
        f"security%20reports/gl%20report/{vulnerability['id']}.har"
    ]


def test_asset_url_needs_report_inside_project(ctx, cli, tmp_path, monkeypatch):
    monkeypatch.setenv("CI_JOB_URL", "https://gitlab.example.com/group/project/-/jobs/42")
    monkeypatch.setenv("CI_PROJECT_DIR", str(tmp_path / "project"))
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert "assets" not in vulnerability


def test_evidence_is_sanitized(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "-H",
        "Authorization: Bearer secret-token",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    har_text = next((tmp_path / "report").glob("*.har")).read_text(encoding="utf-8")
    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    [har_entry] = json.loads(har_text)["log"]["entries"]
    assert (
        [h for h in vulnerability["evidence"]["request"]["headers"] if h["name"] == "Authorization"],
        [h for h in har_entry["request"]["headers"] if h["name"] == "Authorization"],
        "secret-token" in path.read_text(encoding="utf-8"),
        "secret-token" in har_text,
    ) == (
        [{"name": "Authorization", "value": "[Filtered]"}],
        [{"name": "Authorization", "value": "[Filtered]"}],
        False,
        False,
    )


@pytest.mark.parametrize(
    ("body", "content_type", "recorded_size", "expected"),
    [
        (b"x" * 10_000, "text/plain", None, "x" * 8188 + " ..."),
        ("café".encode("latin-1"), "text/plain; charset=latin-1", None, "café"),
        (b"\xff\xfe" * 100, "application/octet-stream", None, "<BINARY>"),
        # The recorded prefix ends inside the sixth character.
        ("é".encode() * 100, "text/plain; charset=utf-8", 11, "ééééé"),
    ],
    ids=["long", "latin-1", "binary", "truncated-inside-character"],
)
def test_evidence_response_body(ctx, cli, tmp_path, body, content_type, recorded_size, expected):
    app = ctx.openapi.make_flask_app({"/blob": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/blob")
    def blob():
        return body, 500, {"Content-Type": content_type}

    path = tmp_path / "report.json"

    cli.run_openapi_app(
        app,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
        config=(
            {"output": {"truncation": {"max-recorded-payload-size": recorded_size}}}
            if recorded_size is not None
            else None
        ),
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert vulnerability["evidence"]["response"]["body"] == expected


def test_report_path_without_suffix(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert [p.name for p in (tmp_path / "report.assets").iterdir()] == [f"{vulnerability['id']}.har"]


def test_hostname_has_no_credentials(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report.json"
    host = api.base_url.removeprefix("http://")

    cli.run(
        api.schema_url,
        f"--url=http://user:pw@{host}",
        f"--report-gitlab-path={path}",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    report = load_json_or_fail(path)
    [vulnerability] = report["vulnerabilities"]
    assert (
        vulnerability["location"]["hostname"],
        [resource["url"] for resource in report["scan"]["scanned_resources"]],
    ) == (f"http://{host}", [f"http://{host}/api/failure"])


def test_evidence_without_sanitization(ctx, cli, tmp_path):
    api = ctx.openapi.apps.failure()
    path = tmp_path / "report.json"

    cli.run(
        api.schema_url,
        f"--report-gitlab-path={path}",
        "-H",
        "Authorization: Bearer secret-token",
        "--output-sanitize=false",
        "--max-examples=1",
        "--phases=fuzzing",
        "--checks=not_a_server_error",
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert [h for h in vulnerability["evidence"]["request"]["headers"] if h["name"] == "Authorization"] == [
        {"name": "Authorization", "value": "Bearer secret-token"}
    ]


LONG_FAILURES_CHECK = """
import schemathesis
from schemathesis.core.failures import Failure


@schemathesis.check
def long_failure(ctx, response, case):
    raise Failure(operation=case.operation.label, title="Long failure", message=case.id + "x" * 9000)
"""


def test_description_stops_at_gitlab_limit(ctx, cli, tmp_path):
    app = ctx.openapi.make_flask_app(
        {
            "/items": {
                "get": {
                    "parameters": [ctx.openapi.parameter("query", "q", {"type": "integer"})],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )

    @app.route("/items")
    def items():
        return jsonify({})

    path = tmp_path / "report.json"
    cli.run_openapi_app(
        app,
        f"--report-gitlab-path={path}",
        "--max-examples=10",
        "--phases=fuzzing",
        "--checks=long_failure",
        "--continue-on-failure",
        hooks=ctx.write_pymodule(LONG_FAILURES_CHECK),
    )

    [vulnerability] = load_json_or_fail(path)["vulnerabilities"]
    assert len(vulnerability["description"]) == 15000
