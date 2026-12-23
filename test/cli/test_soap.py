import json
import platform
import re
import subprocess
import sys

import pytest
from flask import Flask, Response, request

from test.apps.catalog.soap import orders

BLOCK_MODULE_AND_RUN = """
import sys
sys.modules[sys.argv[1]] = None
from schemathesis.cli import schemathesis
schemathesis(sys.argv[2:])
"""
RUN = ("--max-examples=10", "--phases=fuzzing", "--seed=1")


@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_soap_run_passes_on_a_correct_service(ctx, cli, snapshot_cli, version):
    server = ctx.soap.serve(orders.orders(version=version))
    assert cli.run(server.wsdl_url, *RUN) == snapshot_cli


def test_soap_run_finds_server_fault(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders("crash_on_nil"))
    assert cli.run(server.wsdl_url, *RUN, "--include-name=Orders.GetOrder") == snapshot_cli


def test_soap_run_finds_response_missing_required_element(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders("missing_element"))
    assert cli.run(server.wsdl_url, *RUN, "--include-name=Orders.GetCustomer") == snapshot_cli


def test_soap_run_finds_undeclared_fault(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders("undeclared_fault"))
    assert cli.run(server.wsdl_url, *RUN, "--include-name=Orders.CancelOrder") == snapshot_cli


def test_soap_run_finds_server_fault_sent_with_a_success_status(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders("fault_in_200"))
    assert cli.run(server.wsdl_url, *RUN, "--include-name=Orders.CancelOrder") == snapshot_cli


def test_soap_run_reports_all_defects_separately(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders("crash_on_nil", "missing_element", "undeclared_fault", "fault_in_200"))
    assert cli.run(server.wsdl_url, *RUN) == snapshot_cli


def test_soap_run_rpc_literal(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.calculator())
    assert cli.run(server.wsdl_url, *RUN) == snapshot_cli


def test_soap_run_from_file(ctx, cli, snapshot_cli, tmp_path):
    server = ctx.soap.serve(orders.orders())
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl("http://production.example/soap"))
    assert cli.run(str(path), f"--url={server.base_url}/soap", *RUN) == snapshot_cli


def test_soap_file_without_url(cli, snapshot_cli, tmp_path):
    path = tmp_path / "service.xml"
    path.write_text(orders.orders_wsdl("http://production.example/soap"))
    assert cli.run(str(path), *RUN) == snapshot_cli


def test_soap_unsupported_messages_are_operation_errors(cli, snapshot_cli, tmp_path, ctx):
    server = ctx.soap.serve(orders.orders())
    path = tmp_path / "orders.wsdl"
    path.write_text(
        orders.orders_wsdl("http://production.example/soap").replace(
            '<xs:element name="reason">', '<xs:any namespace="##other"/><xs:element name="reason">'
        )
    )
    assert cli.run(str(path), f"--url={server.base_url}/soap", *RUN) == snapshot_cli


def test_soap_run_in_process_app(ctx, cli, snapshot_cli):
    module = ctx.write_pymodule(
        """
from test.apps.catalog.soap import orders

app = orders.orders("missing_element").server
"""
    )
    assert cli.run("/soap?wsdl", f"--app={module}:app", *RUN, "--include-name=Orders.GetCustomer") == snapshot_cli


def test_soap_run_in_process_app_with_wsdl_file(ctx, cli, snapshot_cli, tmp_path):
    module = ctx.write_pymodule(
        """
from test.apps.catalog.soap import orders

app = orders.orders().server
"""
    )
    path = tmp_path / "orders.wsdl"
    path.write_text(orders.orders_wsdl("http://localhost/soap"))
    assert cli.run(str(path), f"--app={module}:app", *RUN) == snapshot_cli


def test_json_file_mentioning_wsdl_is_not_loaded_as_wsdl(cli, snapshot_cli, tmp_path):
    path = tmp_path / "schema.json"
    path.write_text('{"description": "Replaces http://schemas.xmlsoap.org/wsdl/"}')
    assert cli.run(str(path), "--url=http://127.0.0.1:1") == snapshot_cli


def test_graphql_file_mentioning_wsdl_is_not_loaded_as_wsdl(cli, tmp_path):
    path = tmp_path / "schema.graphql"
    path.write_text('"Replaces http://schemas.xmlsoap.org/wsdl/"\ntype Query { a: Int }')
    result = cli.run(str(path), "--url=http://127.0.0.1:1/graphql", "--max-examples=1")
    assert "Specification:    GraphQL" in result.stdout, result.stdout


def test_soap_invalid_wsdl(cli, snapshot_cli, tmp_path):
    path = tmp_path / "orders.wsdl"
    path.write_text("<definitions")
    assert cli.run(str(path), "--url=http://127.0.0.1:1/soap") == snapshot_cli


def test_help_does_not_load_the_xml_schema_library():
    code = "import sys, schemathesis.cli; print('xmlschema' in sys.modules, 'elementpath' in sys.modules)"
    output = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert output.split() == ["False", "False"]


def test_soap_stateful_passes_on_a_correct_service(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets())
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_optional_elements_left_out_of_requests_are_reported(ctx, cli, snapshot_cli, tmp_path):
    server = ctx.soap.serve(orders.orders())
    path = tmp_path / "orders.wsdl"
    path.write_text(
        orders.orders_wsdl(f"{server.base_url}/soap").replace(
            '<xs:enumeration value="fraud"/></xs:restriction>\n    </xs:simpleType></xs:element>',
            '<xs:enumeration value="fraud"/></xs:restriction>\n    </xs:simpleType></xs:element>'
            '<xs:element name="since" minOccurs="0"><xs:simpleType><xs:restriction base="xs:date">'
            '<xs:minInclusive value="2020-01-01"/></xs:restriction></xs:simpleType></xs:element>',
        )
    )
    assert cli.run(str(path), f"--url={server.base_url}/soap", "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_operations_that_refuse_every_request_are_reported(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets(query=True))
    # Without the query string the service refuses every request.
    url = f"--url={server.base_url}/soap"
    assert cli.run(server.wsdl_url, url, "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_refused_requests_are_not_a_schema_mismatch(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets(query=True))
    url = f"--url={server.base_url}/soap"
    assert (
        cli.run(server.wsdl_url, url, "--max-examples=10", "--seed=1", "--warnings=validation_mismatch") == snapshot_cli
    )


def test_soap_operation_that_refuses_most_requests_is_reported(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders())
    module = ctx.write_pymodule(
        """
import itertools

calls = itertools.count()

@schemathesis.hook
def map_body(context, body):
    return {**body, "id": 501 if next(calls) % 10 else 1}
        """
    )
    assert (
        cli.run(
            server.wsdl_url,
            "--include-name=Orders.CancelOrder",
            "--warnings=low_valid_rate",
            *RUN,
            hooks=module,
        )
        == snapshot_cli
    )


def test_soap_stateful_finds_failure_on_a_returned_identifier(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets(crash_on_close=True))
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_stateful_finds_failure_on_an_identifier_nested_in_a_response(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets(crash_on_close=True, nested=True))
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_stateful_finds_failure_after_two_links(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.rpc_tickets())
    assert (
        cli.run(server.wsdl_url, "--max-examples=10", "--seed=1", "--phases=stateful", "--checks=not_a_server_error")
        == snapshot_cli
    )


def test_soap_web_fuzzing_commons_auth(ctx, cli, tmp_path):
    service = orders.orders()
    tokens = []

    @service.server.before_request
    def record():
        if request.method == "POST":
            tokens.append(request.headers.get("X-Token"))

    server = ctx.soap.serve(service)
    auth = tmp_path / "auth.json"
    auth.write_text('{"auth": [{"name": "user", "fixedHeaders": [{"name": "X-Token", "value": "secret"}]}]}')
    cli.run(server.wsdl_url, "--max-examples=1", "--phases=fuzzing", f"--auth-wfc={auth}")
    assert set(tokens) == {"secret"}


def test_soap_invalid_web_fuzzing_commons_auth(ctx, cli, tmp_path, snapshot_cli):
    server = ctx.soap.serve(orders.orders())
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    assert cli.run(server.wsdl_url, f"--auth-wfc={auth}") == snapshot_cli


def test_soap_exclude_deprecated(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.calculator())
    assert cli.run(server.wsdl_url, "--max-examples=1", "--exclude-deprecated", "--phases=fuzzing") == snapshot_cli


def test_replay_soap_failure(ctx, cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = ctx.soap.serve(orders.tickets(crash_on_close=True))
    cli.run(server.wsdl_url, "--max-examples=10", "--seed=1")
    result = cli.main("replay")
    assert result.exit_code == 1, result.stdout
    # The service generates identifiers, so a replayed request takes the one from the replayed response.
    assert re.search(r'ticket = "T-\w{12}" \(was "T-\w{12}", from step 1\)', result.stdout)
    assert "SOAP fault `Server`: KeyError: 'assignee'" in result.stdout


@pytest.mark.parametrize("url_source", ["run", "replay"])
def test_replay_with_another_address_than_the_wsdl_declares(ctx, cli, tmp_path, monkeypatch, app_runner, url_source):
    monkeypatch.chdir(tmp_path)
    service = orders.tickets(crash_on_close=True)
    paths = []

    @service.server.before_request
    def record():
        if request.method == "POST":
            paths.append(request.path)

    server = ctx.soap.serve(service)
    documents = Flask("documents")

    @documents.route("/service")
    def wsdl():
        return Response(orders.tickets_wsdl("http://production/v1"), content_type="text/xml")

    url = app_runner.openapi_url(documents, path="/service?wsdl")
    cli.run(url, f"--url={server.base_url}/soap", "--max-examples=10", "--seed=1")
    paths.clear()
    extra = [f"--url={server.base_url}/other"] if url_source == "replay" else []
    result = cli.main("replay", *extra)
    assert set(paths) == {"/other" if url_source == "replay" else "/soap"}
    assert "FIXED" not in result.stdout
    assert ("SOAP fault `Server`: KeyError" in result.stdout) is (url_source == "run")
    assert list(tmp_path.glob(".schemathesis/**/crashes/*/*.json"))


@pytest.mark.parametrize("second", ["http://production/soap", "http://production/second"], ids=["one", "several"])
def test_soap_url_without_a_path(ctx, cli, snapshot_cli, tmp_path, second):
    server = ctx.soap.serve(orders.calculator())
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.two_port_calculator_wsdl("http://production/soap", second))
    assert cli.run(str(path), f"--url={server.base_url}", "--max-examples=5", "--phases=fuzzing") == snapshot_cli


def test_soap_operations_are_separate_findings_in_gitlab_report(ctx, cli, tmp_path):
    server = ctx.soap.serve(orders.failing_orders())
    path = tmp_path / "gitlab.json"
    cli.run(server.wsdl_url, *RUN, "--report=gitlab", f"--report-gitlab-path={path}")
    findings = json.loads(path.read_text(encoding="utf-8"))["vulnerabilities"]
    assert sorted(finding["location"]["param"] for finding in findings) == [
        "Orders.CancelOrder",
        "Orders.CreateOrder",
        "Orders.GetCustomer",
        "Orders.GetOrder",
    ]


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_soap_file_in_a_single_byte_encoding(cli, tmp_path):
    path = tmp_path / "service.wsdl"
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace("Calculator", "Calculator\xe9")
    path.write_bytes(b'<?xml version="1.0" encoding="iso-8859-1"?>' + document.partition("?>")[2].encode("iso-8859-1"))
    result = cli.run(str(path), "--url=http://127.0.0.1:1/soap", "--max-examples=1", "--phases=fuzzing")
    assert "Calculator\xe9.Add" in result.stdout


def test_open_api_document_at_a_url_with_a_wsdl_parameter(ctx, cli, app_runner, snapshot_cli):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/items")
    def items():
        return {}

    url = app_runner.openapi_url(app, path="/openapi.json?wsdl=no")
    assert cli.run(url, "--max-examples=1", "--phases=fuzzing") == snapshot_cli


@pytest.mark.skipif(platform.system() == "Windows", reason="chmod doesn't work the same way on Windows")
def test_unreadable_file_without_an_extension(cli, snapshot_cli, tmp_path):
    path = tmp_path / "service"
    path.write_text("{}")
    path.chmod(0)
    assert cli.run(str(path), "--url=http://127.0.0.1:1") == snapshot_cli


def test_soap_negative_mode(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders())
    assert cli.run(server.wsdl_url, "--max-examples=1", "--mode=negative", "--phases=fuzzing") == snapshot_cli


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_missing_soap_extra(tmp_path, command):
    (tmp_path / "orders.wsdl").write_text(orders.orders_wsdl("http://127.0.0.1:1/soap"))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            BLOCK_MODULE_AND_RUN,
            "xmlschema",
            command,
            "orders.wsdl",
            "--url=http://127.0.0.1:1/",
            "--report=junit",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        "",
        "Error: Loading WSDL documents requires the `soap` extra: `pip install 'schemathesis[soap]'`\n",
    )
    assert not (tmp_path / "schemathesis-report").exists()


@pytest.mark.parametrize(
    ("path", "exit_code", "message"),
    [
        ("/openapi.json?wsdl=no", 0, "Specification:    Open API"),
        ("/soap?wsdl", 1, "Loading WSDL documents requires the `soap` extra"),
    ],
    ids=["open-api", "wsdl"],
)
def test_url_with_a_wsdl_parameter_without_the_soap_extra(ctx, app_runner, tmp_path, path, exit_code, message):
    app = ctx.openapi.make_flask_app({"/items": {"get": {"responses": {"200": {"description": "OK"}}}}})

    @app.route("/items")
    def items():
        return {}

    @app.route("/soap")
    def wsdl():
        return Response(orders.calculator_wsdl(request.base_url), content_type="text/xml")

    url = app_runner.openapi_url(app, path=path)
    result = subprocess.run(
        [sys.executable, "-c", BLOCK_MODULE_AND_RUN, "xmlschema", "run", url, "--max-examples=1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert message in result.stdout + result.stderr


# One endpoint can publish several services and tell them apart by the query string.
def test_soap_address_with_query_string(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.tickets(crash_on_close=True, query=True))
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1") == snapshot_cli


def test_soap_origin_keeps_the_path_and_query_of_every_address(ctx, cli, tmp_path):
    service = orders.calculator()
    urls = set()

    @service.server.before_request
    def record():
        if request.method == "POST":
            urls.add(request.full_path.removesuffix("?"))

    server = ctx.soap.serve(service)
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.two_port_calculator_wsdl("http://production/first", "http://production/second?v=2"))
    cli.run(str(path), f"--origin={server.base_url}", "--max-examples=1", "--phases=fuzzing")
    assert urls == {"/first", "/second?v=2"}


def test_soap_file_with_several_addresses_without_url(cli, snapshot_cli, tmp_path):
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.two_port_calculator_wsdl("http://production/first", "http://production/second"))
    assert cli.run(str(path)) == snapshot_cli


def test_soap_stateful_without_links(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.calculator())
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1", "--phases=stateful") == snapshot_cli
