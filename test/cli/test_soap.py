import json
import subprocess
import sys

import pytest
from flask import request

from test.apps.catalog.soap import orders, tickets

RUN = ("--max-examples=10", "--phases=fuzzing", "--seed=1")
BLOCK_MODULE_AND_RUN = """
import sys
sys.modules["xmlschema"] = None
from schemathesis.cli import schemathesis
schemathesis(sys.argv[1:])
"""


def test_soap_run_finds_failure_in_linked_operations(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.tickets())
    assert cli.run(server.wsdl_url, "--phases=stateful", "--seed=1") == snapshot_cli


def test_soap_fuzz_finds_failure_in_linked_operations(ctx, cli):
    server = ctx.soap.serve(tickets.tickets())
    # The run ends at the first failure; the time limit only stops a regression from hanging the test.
    result = cli.main("fuzz", server.wsdl_url, "--max-time=60")
    assert result.exit_code == 1, result.stdout
    assert "Tickets.GetReceipt" in result.stdout
    assert "SOAP fault `Server`: No GetReceipt" in result.stdout


@pytest.mark.parametrize(
    ("filename", "encoding"),
    [("calculator.wsdl", "utf-8"), ("calculator.xml", "utf-8-sig"), ("calculator", "iso-8859-1")],
    ids=["wsdl-extension", "byte-order-mark", "single-byte-encoding"],
)
def test_soap_run_from_file(ctx, cli, snapshot_cli, tmp_path, filename, encoding):
    server = ctx.soap.serve(orders.calculator())
    path = tmp_path / filename
    document = orders.calculator_wsdl("http://production.example/soap").replace(
        'encoding="utf-8"?>', f'encoding="{encoding.removesuffix("-sig")}"?><!-- \xe9 -->'
    )
    path.write_bytes(document.encode(encoding))
    assert cli.run(str(path), f"--url={server.base_url}/soap", *RUN) == snapshot_cli


def test_soap_file_without_url(cli, snapshot_cli, tmp_path):
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.calculator_wsdl("http://production.example/soap"))
    assert cli.run(str(path), *RUN) == snapshot_cli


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


def test_soap_unsupported_messages_are_reported(ctx, cli, snapshot_cli, tmp_path):
    server = ctx.soap.serve(tickets.tickets())
    path = tmp_path / "tickets.wsdl"
    since = (
        '<xs:element name="since" minOccurs="0"><xs:simpleType><xs:restriction base="xs:date">'
        '<xs:minInclusive value="2020-01-01"/></xs:restriction></xs:simpleType></xs:element>'
    )
    request_elements, response_elements = tickets.OPERATIONS["OpenTicket"]
    operations = {
        "OpenTicket": (request_elements + since, response_elements),
        "ImportTickets": ('<xs:any namespace="##other"/>', response_elements),
    }
    path.write_text(tickets.tickets_wsdl(operations=operations))
    assert cli.run(str(path), f"--url={server.base_url}/soap", *RUN) == snapshot_cli


@pytest.mark.parametrize("location", ["url", "file"])
def test_soap_run_in_process_app(ctx, cli, snapshot_cli, tmp_path, location):
    module = ctx.write_pymodule(
        """
from test.apps.catalog.soap import orders

app = orders.calculator().server
"""
    )
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.calculator_wsdl("http://localhost/soap"))
    assert cli.run("/soap?wsdl" if location == "url" else str(path), f"--app={module}:app", *RUN) == snapshot_cli


def test_soap_invalid_wsdl(cli, snapshot_cli, tmp_path):
    path = tmp_path / "calculator.wsdl"
    path.write_text("<definitions")
    assert cli.run(str(path), "--url=http://127.0.0.1:1/soap") == snapshot_cli


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_missing_soap_extra(tmp_path, command):
    (tmp_path / "calculator.wsdl").write_text(orders.calculator_wsdl("http://127.0.0.1:1/soap"))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            BLOCK_MODULE_AND_RUN,
            command,
            "calculator.wsdl",
            "--url=http://127.0.0.1:1/soap",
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


def test_soap_operations_are_separate_findings_in_gitlab_report(ctx, cli, tmp_path):
    server = ctx.soap.serve(tickets.failing_tickets())
    path = tmp_path / "gitlab.json"
    cli.run(server.wsdl_url, *RUN, f"--report-gitlab-path={path}")
    findings = json.loads(path.read_text(encoding="utf-8"))["vulnerabilities"]
    assert sorted(finding["location"]["param"] for finding in findings) == [
        "Tickets.CloseTicket",
        "Tickets.GetReceipt",
        "Tickets.OpenTicket",
    ]
