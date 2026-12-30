import itertools
import json
import re
import socket
import subprocess
import sys
from functools import partial
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import pytest
from flask import Flask, Response, request

from test.apps.catalog.openapi import basic as openapi_basic
from test.apps.catalog.soap import orders, tickets
from test.apps.runtime import SoapApp
from test.utils import crash_cache_dir

RUN = ("--max-examples=10", "--phases=fuzzing", "--seed=1")
BLOCK_MODULE_AND_RUN = """
import sys
sys.modules["xmlschema"] = None
from schemathesis.cli import schemathesis
schemathesis(sys.argv[1:])
"""


def test_soap_run_finds_failure_in_linked_operations(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.tickets())
    assert cli.run(server.wsdl_url, "--mode=positive", "--phases=stateful", "--seed=1") == snapshot_cli


def test_soap_run_finds_accepted_invalid_requests_in_linked_operations(ctx, cli):
    server = ctx.soap.serve(tickets.tickets())
    result = cli.run(server.wsdl_url, "--phases=stateful", "--seed=1", "--checks=all")
    # The service closes a ticket only by the values from the response that opened it.
    assert re.search(
        r"The service accepted a request that does not match the WSDL:\n\n    - /CloseTicket: ", result.stdout
    ), result.stdout
    assert "SOAP fault `Server`: No GetReceipt" in result.stdout


# Text of a message in one of the forms that few messages have.
OTHER_FORMS = r"<!\[CDATA\[|<!-- -->|>(&#\d+;)+<"
CANCELLED = '<CancelOrderResponse xmlns="urn:orders"><cancelled>true</cancelled></CancelOrderResponse>'


def soap_fault(code):
    return f"<soap:Fault><faultcode>soap:{code}</faultcode><faultstring>Failed</faultstring></soap:Fault>", 500


ACCEPTED = "Schema-violating request accepted"
REPORT_ACCEPTED = {"negative_data_rejection": {"enabled": True}}


@pytest.mark.parametrize(
    ("response", "options", "config", "expected"),
    [
        ((CANCELLED, 200), [], None, set()),
        ((CANCELLED, 200), ["--exclude-checks=not_a_server_error"], None, set()),
        ((CANCELLED, 200), ["--checks=negative_data_rejection"], None, {ACCEPTED}),
        ((CANCELLED, 200), ["--checks=negative_data_rejection", "--mode=positive"], None, set()),
        ((CANCELLED, 200), ["--checks=all"], None, {ACCEPTED}),
        ((CANCELLED, 200), [], {"checks": REPORT_ACCEPTED}, {ACCEPTED}),
        ((CANCELLED, 200), [], {"phases": {"fuzzing": {"checks": REPORT_ACCEPTED}}}, {ACCEPTED}),
        (
            (CANCELLED, 200),
            [],
            {"operations": [{"include-name": "Orders.CancelOrder", "checks": REPORT_ACCEPTED}]},
            {ACCEPTED},
        ),
        ((CANCELLED, 200), ["--exclude-checks=negative_data_rejection"], {"checks": REPORT_ACCEPTED}, set()),
        (soap_fault("Client"), ["--checks=all", "--mode=negative"], None, set()),
        (soap_fault("Server"), ["--mode=negative"], None, {"Server error"}),
    ],
    ids=[
        "accepted",
        "accepted-another-check-excluded",
        "accepted-check-selected",
        "accepted-valid-only",
        "accepted-all-checks",
        "accepted-check-in-config",
        "accepted-check-in-phase-config",
        "accepted-check-in-operation-config",
        "accepted-check-in-config-but-excluded",
        "client-fault",
        "server-fault",
    ],
)
def test_soap_invalid_requests(ctx, cli, response, options, config, expected):
    server = ctx.soap.serve(orders.orders_with_response(lambda: response))
    result = cli.run(server.wsdl_url, *RUN, "--include-name=Orders.CancelOrder", *options, config=config)
    assert set(re.findall(r"^- ST\d+ (.+)$", result.stdout, re.MULTILINE)) == expected, result.stdout


def test_soap_server_error_that_repeats_a_request_value_is_one_failure(ctx, cli, snapshot_cli):
    def respond():
        note = ElementTree.fromstring(request.get_data()).findtext(".//{urn:orders}note") or ""
        text = f"Cannot read note {escape(note)}"
        return f"<soap:Fault><faultcode>soap:Server</faultcode><faultstring>{text}</faultstring></soap:Fault>", 500

    server = ctx.soap.serve(orders.orders_with_response(respond))
    result = cli.run(
        server.wsdl_url, "--include-name=Orders.GetOrder", "--max-examples=10", "--seed=1", "--continue-on-failure"
    )
    assert result == snapshot_cli


def test_soap_operation_that_fails_and_accepts_nothing_warns_about_missing_test_data(ctx, cli, snapshot_cli):
    app = Flask("tickets")
    codes = itertools.chain(["Server"], itertools.repeat("Client"))

    @app.route("/soap", methods=["GET", "POST"])
    def soap():
        if request.method == "GET":
            return Response(tickets.tickets_wsdl(request.base_url), content_type="text/xml")
        fault = (
            f"<soap:Fault><faultcode>soap:{next(codes)}</faultcode><faultstring>No ticket</faultstring></soap:Fault>"
        )
        envelope = (
            f'<soap:Envelope xmlns:soap="{orders.ENVELOPES["1.1"]}"><soap:Body>{fault}</soap:Body></soap:Envelope>'
        )
        return Response(envelope, status=500, content_type="text/xml")

    server = ctx.soap.serve(SoapApp(server=app))
    result = cli.run(server.wsdl_url, *RUN, "--include-name=Tickets.CloseTicket", "--continue-on-failure")
    assert result == snapshot_cli


@pytest.mark.parametrize(
    ("service", "operation"),
    [(tickets.tickets, "GetReceipt"), (partial(tickets.encoded_tickets, fails=True), "CloseTicket")],
    ids=["literal", "encoded"],
)
def test_soap_fuzz_finds_failure_in_linked_operations(ctx, cli, service, operation):
    server = ctx.soap.serve(service())
    # The run ends at the first failure; the time limit only stops a regression from hanging the test.
    result = cli.main("fuzz", server.wsdl_url, "--max-time=60")
    assert result.exit_code == 1, result.stdout
    assert f"Tickets.{operation}" in result.stdout
    assert f"SOAP fault `Server`: No {operation}" in result.stdout


def test_soap_run_with_encoded_messages(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.encoded_tickets())
    assert cli.run(server.wsdl_url, "--max-examples=10", "--seed=1") == snapshot_cli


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
    assert cli.run(str(path), f"--url={server.base_url}/soap", "--mode=positive", *RUN) == snapshot_cli


def test_soap_file_without_url(cli, snapshot_cli, tmp_path):
    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.calculator_wsdl("http://production.example/soap"))
    assert cli.run(str(path), *RUN) == snapshot_cli


# A WSDL file with two operations at different addresses of one host, and a server that fails at the second.
@pytest.fixture
def two_addresses(ctx, tmp_path):
    app = Flask("two-addresses")
    paths = []

    @app.route("/<name>", methods=["POST"])
    def soap(name):
        paths.append(request.full_path.removesuffix("?"))
        if name == "second":
            body = "<soap:Fault><faultcode>soap:Server</faultcode><faultstring>Out of memory</faultstring></soap:Fault>"
        else:
            body = '<c:AddResponse xmlns:c="urn:calculator"><result>1</result></c:AddResponse>'
        return Response(
            f'<s:Envelope xmlns:s="{orders.ENVELOPES["1.1"]}" xmlns:soap="{orders.ENVELOPES["1.1"]}">'
            f"<s:Body>{body}</s:Body></s:Envelope>",
            content_type="text/xml",
            status=500 if name == "second" else 200,
        )

    path = tmp_path / "calculator.wsdl"
    path.write_text(orders.two_port_calculator_wsdl("http://production/first", "http://production/second?v=2"))
    return str(path), ctx.soap.serve(SoapApp(server=app)).base_url, paths


@pytest.mark.parametrize(
    ("option", "slash"), [("--origin", ""), ("--url", ""), ("--url", "/")], ids=["origin", "url", "trailing-slash"]
)
def test_soap_base_url_without_a_path_replaces_only_the_host(cli, two_addresses, option, slash):
    wsdl, base_url, paths = two_addresses
    cli.run(wsdl, f"{option}={base_url}{slash}", "--max-examples=1", "--phases=fuzzing")
    assert set(paths) == {"/first", "/second?v=2"}
    paths.clear()
    result = cli.main("replay")
    assert "x FAILED Calculator.SecondPort.Add" in result.stdout
    assert set(paths) == {"/second?v=2"}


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
    assert cli.run(str(path), f"--url={server.base_url}/soap", "--mode=positive", *RUN) == snapshot_cli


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
    assert (
        cli.run("/soap?wsdl" if location == "url" else str(path), f"--app={module}:app", "--mode=positive", *RUN)
        == snapshot_cli
    )


def test_soap_run_finds_failure_in_a_derived_type(ctx, cli, snapshot_cli):
    types = """<xs:complexType name="Contact" abstract="true"><xs:sequence>
        <xs:element name="name" type="xs:string"/></xs:sequence></xs:complexType>
      <xs:complexType name="Email"><xs:complexContent><xs:extension base="tns:Contact"/></xs:complexContent>
      </xs:complexType>
      <xs:complexType name="Phone"><xs:complexContent><xs:extension base="tns:Contact"><xs:sequence>
        <xs:element name="number" type="xs:int"/></xs:sequence></xs:extension></xs:complexContent></xs:complexType>"""
    operations = {"OpenTicket": ('<xs:element name="contact" type="tns:Contact"/>', "")}
    app = Flask("tickets")

    @app.route("/soap", methods=["GET", "POST"])
    def soap():
        if request.method == "GET":
            document = tickets.tickets_wsdl(request.base_url, operations, types)
            return Response(document, content_type="text/xml")
        contact = ElementTree.fromstring(request.get_data()).find(".//{urn:tickets}contact")
        type_name = contact.get("{http://www.w3.org/2001/XMLSchema-instance}type", "").rpartition(":")[2]
        fault = "<soap:Fault><faultcode>soap:{}</faultcode><faultstring>{}</faultstring></soap:Fault>"
        if type_name not in ("Email", "Phone"):
            body = fault.format("Client", "Contact is abstract")
        elif contact.find("{urn:tickets}number") is not None:
            body = fault.format("Server", "Out of memory")
        else:
            body = '<OpenTicketResponse xmlns="urn:tickets"/>'
        envelope = (
            f'<soap:Envelope xmlns:soap="{orders.ENVELOPES["1.1"]}"><soap:Body>{body}</soap:Body></soap:Envelope>'
        )
        return Response(envelope, status=500 if "Fault" in body else 200, content_type="text/xml")

    server = ctx.soap.serve(SoapApp(server=app))
    assert cli.run(server.wsdl_url, "--mode=positive", *RUN) == snapshot_cli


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


def test_soap_refused_requests_are_reported(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.tickets())
    assert cli.run(server.wsdl_url, "--mode=positive", *RUN) == snapshot_cli


def test_soap_refused_requests_are_not_a_schema_mismatch(ctx, cli):
    server = ctx.soap.serve(tickets.tickets())
    result = cli.run(server.wsdl_url, *RUN, "--warnings=validation_mismatch")
    assert "WARNINGS" not in result.stdout


def test_soap_operation_that_refuses_most_requests_is_reported(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.tickets())
    module = ctx.write_pymodule(
        """
import itertools
import re

calls = itertools.count()
ticket = {}

@schemathesis.hook
def after_call(context, case, response):
    if case.operation.label == "Tickets.OpenTicket":
        ticket["ticket"] = re.search("<ticket>(.+)</ticket>", response.text).group(1)
        ticket["queue"] = int(re.search("<queue>(.+)</queue>", response.text).group(1))

@schemathesis.hook
def map_body(context, body):
    return {**body, **ticket} if "ticket" in body and next(calls) % 10 == 0 else body
"""
    )
    assert (
        cli.run(
            server.wsdl_url,
            "--mode=positive",
            "--exclude-name=Tickets.GetReceipt",
            "--warnings=low_valid_rate",
            "--max-examples=20",
            "--phases=fuzzing",
            "--seed=1",
            hooks=module,
        )
        == snapshot_cli
    )


SESSION_PARAMETERS = {"parameters": {"body.$header.Session.token": "${SESSION_TOKEN}"}}


@pytest.fixture
def service_with_sessions(ctx, monkeypatch):
    monkeypatch.setenv("SESSION_TOKEN", "S-1")
    return ctx.soap.serve(tickets.tickets(session_token="S-1"))


@pytest.mark.parametrize("config", [{}, SESSION_PARAMETERS], ids=["default", "configured"])
def test_soap_service_that_needs_a_header_value(cli, snapshot_cli, service_with_sessions, config):
    result = cli.run(
        service_with_sessions.wsdl_url,
        "--mode=positive",
        "--phases=fuzzing,stateful",
        "--max-examples=10",
        "--seed=1",
        config=config,
    )
    assert result == snapshot_cli


def test_soap_replay_sends_the_configured_header_value(cli, service_with_sessions):
    cli.run(service_with_sessions.wsdl_url, "--phases=stateful", "--seed=1", config=SESSION_PARAMETERS)
    result = cli.main("replay", config=SESSION_PARAMETERS)
    assert "SOAP fault `Server`: No GetReceipt" in result.stdout


def test_soap_fuzz_sends_the_configured_header_value(cli, service_with_sessions):
    result = cli.main("fuzz", service_with_sessions.wsdl_url, "--max-time=60", config=SESSION_PARAMETERS)
    assert "SOAP fault `Server`: No GetReceipt" in result.stdout


def test_soap_settings_without_effect_are_an_error(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(tickets.tickets())
    assert cli.run(server.wsdl_url, config={"parameters": {"query.limit": 1}}) == snapshot_cli


@pytest.mark.parametrize("url_source", ["run", "replay"])
def test_soap_replay_with_another_address_than_the_wsdl_declares(ctx, cli, app_runner, tmp_path, url_source):
    service = tickets.tickets()
    paths = []

    @service.server.before_request
    def record():
        if request.method == "POST":
            paths.append(request.path)

    server = ctx.soap.serve(service)
    documents = Flask("documents")

    @documents.route("/service")
    def wsdl():
        return Response(tickets.tickets_wsdl("http://production/v1"), content_type="text/xml")

    location = app_runner.openapi_url(documents, path="/service?wsdl")
    cli.run(location, f"--url={server.base_url}/soap", "--phases=stateful", "--seed=1")
    paths.clear()
    result = cli.main("replay", *([f"--url={server.base_url}/other"] if url_source == "replay" else []))
    assert set(paths) == {"/other" if url_source == "replay" else "/soap"}
    assert ("SOAP fault `Server`: No GetReceipt" in result.stdout) is (url_source == "run")


@pytest.mark.parametrize("command", [("run", "--phases=stateful"), ("fuzz", "--max-time=60")], ids=["run", "fuzz"])
@pytest.mark.parametrize(
    ("service", "operation"),
    [(tickets.tickets, "GetReceipt"), (partial(tickets.encoded_tickets, fails=True), "CloseTicket")],
    ids=["literal", "encoded"],
)
def test_soap_replay_on_a_service_without_the_recorded_values(ctx, cli, command, service, operation):
    cli.main(command[0], ctx.soap.serve(service()).wsdl_url, *command[1:], "--seed=1")
    restarted = ctx.soap.serve(service())
    result = cli.main("replay", f"--url={restarted.base_url}/soap")
    assert f"SOAP fault `Server`: No {operation}" in result.stdout, result.output


def test_soap_replay_of_a_linked_call_with_a_serialized_body(ctx, cli):
    server = ctx.soap.serve(tickets.tickets())
    module = ctx.write_pymodule(
        """
@schemathesis.hook
def map_case(context, case):
    case.body = case.operation.schema.prepare_request_body(case)
    return case

@schemathesis.check
def never_refused(ctx, response, case):
    assert case.operation.label != "Tickets.CloseTicket" or response.status_code == 200
"""
    )
    result = cli.run(server.wsdl_url, "--phases=stateful", "--seed=1", "--checks=never_refused", hooks=module)
    assert "Custom check failed: `never_refused`" in result.stdout
    result = cli.main("replay", hooks=module)
    assert "x FAILED" in result.stdout


@pytest.mark.parametrize(
    "refuses_usual_form",
    [False, True],
    ids=["other-forms", "every-form"],
)
def test_soap_failure_on_a_form_of_the_message(ctx, cli, refuses_usual_form):
    def respond():
        if refuses_usual_form or re.search(OTHER_FORMS, request.get_data(as_text=True)):
            return "<soap:Fault><faultcode>soap:Server</faultcode><faultstring>No</faultstring></soap:Fault>", 500
        return "", 200

    server = ctx.soap.serve(orders.orders_with_response(respond))
    checks = "--checks=not_a_server_error,positive_data_acceptance"
    # Few messages have another form.
    options = ("--phases=fuzzing", "--mode=positive", "--max-examples=100", checks, "--seed=1")
    result = cli.main("run", server.wsdl_url, *options)
    assert "SOAP fault `Server`: No" in result.stdout, result.stdout
    assert bool(re.search(OTHER_FORMS, result.stdout)) is not refuses_usual_form, result.stdout
    assert "Schema-valid request rejected" not in result.stdout
    assert "x FAILED Orders." in cli.main("replay").stdout


def refusal(code="Client", reason="Cannot read the message"):
    return f"<soap:Fault><faultcode>soap:{code}</faultcode><faultstring>{reason}</faultstring></soap:Fault>", 500


@pytest.fixture
def cancel_orders(ctx, cli):
    # Run against a service that gives the answers in turn to messages in other forms, and one answer to usual messages.
    def cancel_orders(
        *answers, usual=(CANCELLED, 200), checks=("--checks=not_a_server_error,positive_data_acceptance",)
    ):
        answers = itertools.cycle(answers)

        def respond():
            return next(answers) if re.search(OTHER_FORMS, request.get_data(as_text=True)) else usual

        server = ctx.soap.serve(orders.orders_with_response(respond))
        # Few messages have another form.
        options = ("--phases=fuzzing", "--mode=positive", "--max-examples=100", "--seed=1", *checks)
        return cli.main("run", server.wsdl_url, "--include-name=Orders.CancelOrder", *options)

    return cancel_orders


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_soap_refused_form_of_the_message(cli, cancel_orders, snapshot_cli):
    assert cancel_orders(refusal()) == snapshot_cli
    assert "x FAILED Orders.CancelOrder" in cli.main("replay").stdout


def test_soap_refused_form_of_the_message_by_default(cancel_orders):
    result = cancel_orders(refusal(), checks=())
    assert result.exit_code == 0, result.stdout


@pytest.mark.parametrize(
    ("answer", "refused_with"),
    [
        (refusal("Client.Parse"), "SOAP fault `Client/Parse`: Cannot read the message"),
        (("Malformed", 400), "HTTP status 400"),
        (
            (
                "<soap:Fault><faultcode>soap:Server</faultcode><faultstring>Order 7</faultstring>"
                '<detail><OrderNotFound xmlns="urn:orders"><id>7</id></OrderNotFound></detail></soap:Fault>',
                500,
            ),
            "SOAP fault `Server`: Order 7",
        ),
    ],
    ids=["code-with-detail", "status", "declared-fault"],
)
def test_soap_ways_to_refuse_a_form_of_the_message(cancel_orders, answer, refused_with):
    result = cancel_orders(answer)
    assert "ST202 Schema-valid request rejected" in result.stdout, result.stdout
    assert refused_with in result.stdout


@pytest.mark.parametrize(
    ("answers", "usual"),
    [
        ([refusal()], refusal()),
        ([refusal()], ("Busy", 429)),
        ([refusal(), (CANCELLED, 200)], (CANCELLED, 200)),
        # The accepted message changed what the service answers.
        ([refusal(), refusal(reason="Order is already cancelled")], (CANCELLED, 200)),
        ([("Unauthorized", 401)], (CANCELLED, 200)),
        ([("Busy", 429)], (CANCELLED, 200)),
        ([(CANCELLED, 200)], (CANCELLED, 200)),
    ],
    ids=["every-form", "rate-limit-later", "refused-once", "another-reason", "401", "rate-limit", "accepted"],
)
def test_soap_form_of_the_message_is_not_the_reason(cancel_orders, answers, usual):
    result = cancel_orders(*answers, usual=usual)
    assert result.exit_code == 0, result.stdout


@pytest.mark.parametrize(
    ("other_form", "usual_form", "max_examples", "outcome", "is_kept"),
    [
        (refusal(), refusal(), 100, "ERROR", True),
        (refusal(), refusal("Server"), 100, "ERROR", True),
        (refusal(), ("Busy", 429), 100, "ERROR", True),
        (("Busy", 429), ("Busy", 429), 100, "ERROR", True),
        (refusal("Server"), (CANCELLED, 200), 100, "ERROR", True),
        # The first message of a run is in the usual form.
        (refusal(), (CANCELLED, 200), 1, "FAILED", True),
        ((CANCELLED, 200), (CANCELLED, 200), 100, "FIXED", False),
    ],
    ids=[
        "every-form-refused",
        "usual-form-fails",
        "usual-form-rate-limited",
        "every-form-rate-limited",
        "other-form-fails",
        "other-form-not-sent",
        "fixed",
    ],
)
def test_soap_refused_form_of_the_message_is_fixed_once_it_is_accepted(
    ctx, cli, tmp_path, other_form, usual_form, max_examples, outcome, is_kept
):
    answers = [(refusal(), (CANCELLED, 200))]

    def respond():
        return answers[-1][0 if re.search(OTHER_FORMS, request.get_data(as_text=True)) else 1]

    server = ctx.soap.serve(orders.orders_with_response(respond))
    options = (
        "--include-name=Orders.CancelOrder",
        "--checks=positive_data_acceptance",
        "--phases=fuzzing",
        "--mode=positive",
        "--seed=1",
    )
    # Few messages have another form.
    cli.main("run", server.wsdl_url, *options, "--max-examples=100")
    recorded = sorted(crash_cache_dir(tmp_path).rglob("*positive_data_acceptance*"))
    assert recorded

    answers.append((other_form, usual_form))
    result = cli.main("replay", "--keep")
    assert f" {outcome} " in result.stdout.replace("  ", " "), result.stdout
    cli.main("run", server.wsdl_url, *options, f"--max-examples={max_examples}")

    assert sorted(crash_cache_dir(tmp_path).rglob("*positive_data_acceptance*")) == (recorded if is_kept else [])


SESSION = (
    '<xs:complexType><xs:sequence><xs:element name="token" type="xs:string"/></xs:sequence></xs:complexType>',
    {"token": "abc"},
)


@pytest.mark.parametrize(
    ("header_type", "header", "fault", "expected"),
    [
        (*SESSION, "s:Server", "x FAILED Calculator.Add"),
        ('<xs:simpleType><xs:restriction base="xs:string"/></xs:simpleType>', "abc", "s:Server", "x FAILED"),
        (*SESSION, None, "+ FIXED  Calculator.Add"),
        # The recorded token may have expired, so a refusal does not show that the bug is fixed.
        (*SESSION, "s:Client", "recorded credentials may have expired"),
        (*SESSION, "s:FailedAuthentication", "does not show whether the failure is fixed"),
        (*SESSION, "wsse:FailedAuthentication", "replay was not authenticated: the API responded with 401"),
    ],
    ids=["object", "string", "fixed", "refused", "unknown-code", "not-authenticated"],
)
def test_soap_replay_sends_recorded_credentials(ctx, cli, header_type, header, fault, expected):
    app = Flask("calculator")
    current = ["s:Server"]

    @app.route("/soap", methods=["GET", "POST"])
    def soap():
        if request.method == "GET":
            document = orders.calculator_wsdl(request.base_url)
            for old, new in (
                ("</xs:schema>", f'<xs:element name="Session">{header_type}</xs:element></xs:schema>'),
                (
                    '<wsdl:message name="AddIn">',
                    '<wsdl:message name="Login"><wsdl:part name="session" element="tns:Session"/></wsdl:message>'
                    '<wsdl:message name="AddIn">',
                ),
                ("<wsdl:input>", '<wsdl:input><soap:header message="tns:Login" part="session" use="literal"/>'),
            ):
                document = document.replace(old, new)
            return Response(document, content_type="text/xml")
        code = current[0] if b">abc<" in request.get_data() else "s:Client"
        body = '<c:AddResponse xmlns:c="urn:calculator"><result>1</result></c:AddResponse>'
        if code is not None:
            code = f'<faultcode xmlns:wsse="{orders.WSSE}">{code}</faultcode>'
            body = f"<s:Fault>{code}<faultstring>Failed</faultstring></s:Fault>"
        return Response(
            f'<s:Envelope xmlns:s="{orders.ENVELOPES["1.1"]}"><s:Body>{body}</s:Body></s:Envelope>',
            content_type="text/xml",
            status=500 if code is not None else 200,
        )

    server = ctx.soap.serve(SoapApp(server=app))
    module = ctx.write_pymodule(
        f"""
@schemathesis.hook
def map_body(context, body):
    body["$header"] = {{"Session": {header!r}}}
    return body
"""
    )
    result = cli.run(server.wsdl_url, *RUN, "--checks=not_a_server_error", hooks=module)
    assert "SOAP fault `Server`: Failed" in result.stdout, result.stdout
    current[0] = fault
    result = cli.main("replay")
    assert expected in result.stdout, result.stdout


def test_soap_run_and_replay_with_ws_security_login(ctx, cli):
    login = orders.RequiredLogin(username="alice", password="secret")
    server = ctx.soap.serve(login.protect(tickets.tickets()))
    module = ctx.write_pymodule(
        """
@schemathesis.auth()
class Gateway:
    def get(self, case, context):
        return "token"

    def set(self, case, data, context):
        case.headers["X-Gateway"] = data

@schemathesis.check
def login_is_required(ctx, response, case):
    assert case.headers["X-Gateway"] == "token"
    assert b"FailedAuthentication" in ctx.send(case, auth=None).content
    ctx.send(case)
"""
    )
    config = {"auth": login.config}
    result = cli.run(server.wsdl_url, "--mode=positive", "--phases=stateful", "--seed=1", config=config)
    assert "SOAP fault `Server`: No GetReceipt" in result.stdout
    assert set(login.outcomes) == {"accepted"}

    login.outcomes.clear()
    result = cli.main("replay", "--keep", config=config)
    assert "x FAILED Tickets.GetReceipt" in result.stdout
    assert login.outcomes == ["accepted"] * 3

    login.outcomes.clear()
    result = cli.run(server.wsdl_url, *RUN, "--checks=login_is_required", hooks=module, config=config)
    assert result.exit_code == 0, result.stdout
    accepted, anonymous = login.outcomes.count("accepted"), login.outcomes.count("0 logins")
    assert (accepted, accepted + anonymous) == (2 * anonymous, len(login.outcomes))


def test_soap_run_without_a_ws_security_login(ctx, cli, snapshot_cli):
    login = orders.RequiredLogin(username="alice", password="secret")
    server = ctx.soap.serve(login.protect(tickets.tickets()))
    assert cli.run(server.wsdl_url, *RUN) == snapshot_cli


def coded_fault(code, namespace):
    return (
        f'<soap:Fault xmlns:n="{namespace}"><faultcode>n:{code}</faultcode><faultstring>No</faultstring></soap:Fault>'
    )


def subcoded_fault(code, subcode, namespace):
    return (
        f"<soap:Fault><soap:Code><soap:Value>soap:{code}</soap:Value>"
        f'<soap:Subcode><soap:Value xmlns:n="{namespace}">n:{subcode}</soap:Value></soap:Subcode></soap:Code>'
        '<soap:Reason><soap:Text xml:lang="en">No</soap:Text></soap:Reason></soap:Fault>'
    )


@pytest.mark.parametrize(
    ("version", "fault", "status", "expected"),
    [
        ("1.1", coded_fault("InvalidSecurity", orders.WSSE), 500, "401 Unauthorized (1 operation)"),
        ("1.1", coded_fault("SecurityError", "http://ws.apache.org/wss4j"), 500, "401 Unauthorized (1 operation)"),
        ("1.1", coded_fault("FailedAuthentication", orders.WSSE), 403, "403 Forbidden (1 operation)"),
        ("1.2", subcoded_fault("Sender", "FailedAuthentication", orders.WSSE), 400, "401 Unauthorized (1 operation)"),
        ("1.2", subcoded_fault("Receiver", "InvalidSecurity", orders.WSSE), 500, "401 Unauthorized (1 operation)"),
        ("1.1", coded_fault("FailedAuthentication", "urn:orders"), 500, None),
    ],
    ids=["standard", "generic", "forbidden", "subcode", "subcode-of-a-server-error", "other-namespace"],
)
def test_soap_faults_that_refuse_the_login(ctx, cli, version, fault, status, expected):
    server = ctx.soap.serve(orders.orders_with_response(lambda: (fault, status), version))
    result = cli.run(server.wsdl_url, *RUN, "--include-name=Orders.CancelOrder")
    assert result.exit_code == 0, result.stdout
    if expected is None:
        assert "Authentication failed" not in result.stdout, result.stdout
    else:
        assert f"{expected}:\n  - Orders.CancelOrder" in result.stdout, result.stdout


@pytest.mark.parametrize("command", ["run", "fuzz"])
def test_ws_security_login_for_another_specification(ctx, cli, command):
    api = ctx.openapi.serve(openapi_basic.success())
    login = orders.RequiredLogin(username="alice", password="secret")
    result = cli.main(command, api.schema_url, config={"auth": login.config})
    assert result.exit_code == 2
    assert (
        "`[auth.ws_security]` is only for SOAP services, and this API is described with Open API 3.0.2. "
        "Remove it, or move it to the `[[project]]` of the SOAP service"
    ) in " ".join(result.output.split())


@pytest.mark.parametrize("sanitize", [True, False], ids=["default", "no-sanitization"])
def test_pytest_report_leaves_out_ws_security_login(ctx, cli, tmp_path, sanitize):
    login = orders.RequiredLogin(username="alice", password="secret", password_type="text")
    module = ctx.write_pymodule(
        """
@schemathesis.check
def login_is_required(ctx, response, case):
    if case.operation.label == "Tickets.GetReceipt":
        assert ctx.send(case, auth=None).status_code == 200
"""
    )
    server = ctx.soap.serve(login.protect(tickets.tickets()))
    path = tmp_path / "test_regressions.py"
    cli.run(
        server.wsdl_url,
        "--phases=stateful",
        "--seed=1",
        f"--report-pytest-path={path}",
        f"--output-sanitize={sanitize}",
        "--checks=login_is_required",
        hooks=module,
        config={"auth": login.config},
    )
    content = path.read_text(encoding="utf-8")
    # The last of four requests is the one the check sent without the login.
    counts = [
        content.count(text) for text in ("requests.request(", "secret", "# Needs the login from `[auth.ws_security]`")
    ]
    assert counts == ([4, 0, 3] if sanitize else [4, 3, 0])


AUTHORIZATION = "--header=Authorization: Bearer x"


@pytest.fixture
def service_with_public_calls(ctx):
    # A service that accepts every call, and the operation and the `Authorization` header of the calls it got.
    service = tickets.tickets()
    calls = []

    @service.server.before_request
    def record():
        if request.method == "POST":
            calls.append((request.headers["SOAPAction"].strip('"'), request.headers.get("Authorization")))

    return ctx.soap.serve(service), calls


@pytest.mark.snapshot(replace_reproduce_with=False)
def test_soap_ignored_auth(ctx, cli, snapshot_cli):
    server = ctx.soap.serve(orders.orders_with_response(lambda: (CANCELLED, 200)))
    arguments = ("--include-name=Orders.CancelOrder", "--mode=positive", "--checks=ignored_auth", AUTHORIZATION)
    assert cli.run(server.wsdl_url, *RUN, *arguments) == snapshot_cli


REPORT_IGNORED_AUTH = {"ignored_auth": {"enabled": True}}


@pytest.mark.parametrize(
    ("options", "config", "is_reported"),
    [
        ([], None, False),
        (["--exclude-checks=not_a_server_error"], None, False),
        (["--checks=ignored_auth"], None, True),
        (["--checks=all"], None, True),
        ([], {"checks": REPORT_IGNORED_AUTH}, True),
        ([], {"phases": {"fuzzing": {"checks": REPORT_IGNORED_AUTH}}}, True),
        ([], {"operations": [{"include-name": "Tickets.OpenTicket", "checks": REPORT_IGNORED_AUTH}]}, True),
        ([], {"operations": [{"include-name": "Tickets.CloseTicket", "checks": REPORT_IGNORED_AUTH}]}, False),
        (["--exclude-checks=ignored_auth"], {"checks": REPORT_IGNORED_AUTH}, False),
    ],
    ids=[
        "default",
        "another-check-excluded",
        "selected",
        "all-checks",
        "config",
        "phase-config",
        "operation-config",
        "config-of-another-operation",
        "config-but-excluded",
    ],
)
def test_soap_calls_without_credentials_are_sent_if_the_check_is_on(
    cli, service_with_public_calls, options, config, is_reported
):
    server, calls = service_with_public_calls
    arguments = ("--include-name=Tickets.OpenTicket", "--mode=positive", AUTHORIZATION)
    result = cli.run(server.wsdl_url, *RUN, *arguments, *options, config=config)
    assert ("ST401 API accepts requests without authentication" in result.stdout) is is_reported, result.stdout
    assert (("urn:tickets/OpenTicket", None) in calls) is is_reported


@pytest.mark.parametrize(
    "command",
    [
        ("run", "--phases=fuzzing", "--max-examples=10"),
        ("run", "--phases=fuzzing", "--max-examples=10", "--continue-on-failure"),
        ("run", "--phases=stateful", "--max-examples=10"),
        ("run", "--phases=fuzzing,stateful", "--max-examples=10", "--workers=2"),
        ("fuzz", "--max-time=60", "--continue-on-failure"),
        ("fuzz", "--max-time=60"),
    ],
    ids=["fuzzing", "continue-on-failure", "stateful", "both-phases", "fuzz-continue-on-failure", "fuzz"],
)
def test_soap_call_without_credentials_is_sent_once_for_each_operation(
    cli, service_with_public_calls, command, run_clock
):
    server, calls = service_with_public_calls
    run_clock.advance_on_responses(seconds=1)
    name, *options = command
    result = cli.main(
        name, server.wsdl_url, *options, "--checks=ignored_auth", "--mode=positive", "--seed=1", AUTHORIZATION
    )
    assert result.exit_code == 1, result.stdout
    assert "ST401 API accepts requests without authentication" in result.stdout
    assert "# without credentials" in result.stdout
    assert "Error" not in result.stdout, result.stdout
    anonymous = [operation for operation, authorization in calls if authorization is None]
    assert "urn:tickets/OpenTicket" in anonymous
    assert len(anonymous) == len(set(anonymous))


@pytest.mark.parametrize(
    "command", [("run", "--phases=fuzzing", "--max-examples=10"), ("fuzz", "--max-time=60")], ids=["run", "fuzz"]
)
def test_soap_public_operation(cli, service_with_public_calls, command, run_clock):
    server, calls = service_with_public_calls
    run_clock.advance_on_responses(seconds=1)
    config = {
        "checks": REPORT_IGNORED_AUTH,
        "operations": [{"include-name": "Tickets.OpenTicket", "checks": {"ignored_auth": {"enabled": False}}}],
    }
    result = cli.main(
        command[0],
        server.wsdl_url,
        *command[1:],
        "--mode=positive",
        "--include-name=Tickets.OpenTicket",
        AUTHORIZATION,
        config=config,
    )
    assert result.exit_code == 0, result.stdout
    assert {authorization for _, authorization in calls} == {"Bearer x"}


def test_soap_in_process_app_that_ignores_credentials(ctx, cli):
    module = ctx.write_pymodule(
        """
from test.apps.catalog.soap import orders

app = orders.calculator().server
"""
    )
    result = cli.run(
        "/soap?wsdl", f"--app={module}:app", "--mode=positive", "--checks=ignored_auth", *RUN, AUTHORIZATION
    )
    assert "ST401 API accepts requests without authentication" in result.stdout, result.stdout


def test_soap_connection_dropped_without_credentials(ctx, cli, tmp_path):
    dropped = []

    def respond():
        if "Authorization" not in request.headers:
            dropped.append(request.path)
            request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)
        return CANCELLED, 200

    server = ctx.soap.serve(orders.orders_with_response(respond))
    report = tmp_path / "report.har"
    result = cli.run(
        server.wsdl_url,
        "--include-name=Orders.CancelOrder",
        "--mode=positive",
        "--checks=ignored_auth",
        f"--report-har-path={report}",
        *RUN,
        AUTHORIZATION,
    )
    assert result.exit_code == 0, result.stdout
    assert dropped
    requests = [entry["request"] for entry in json.loads(report.read_text())["log"]["entries"]]
    names = [{header["name"] for header in item["headers"]} for item in requests]
    assert sum("Authorization" not in item for item in names) == 1
    assert list(crash_cache_dir(tmp_path).rglob("*network_error*")) == []
