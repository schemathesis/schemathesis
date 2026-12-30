import html
import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape

import pytest
import requests
from flask import Flask, Response, request
from requests.auth import AuthBase

import schemathesis
import schemathesis.soap
from schemathesis.checks import CHECKS, load_all_checks, not_a_server_error
from schemathesis.config import ChecksConfig
from schemathesis.core.failures import AcceptedNegativeData, FailureGroup, IgnoredAuth, ServerError
from schemathesis.core.transport import CallOutcome
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.soap.checks import MalformedSoapEnvelope, SoapSchemaViolation
from schemathesis.specs.openapi.checks import ignored_auth, negative_data_rejection, response_schema_conformance
from test.apps.catalog.soap import orders, tickets
from test.apps.runtime import SoapApp
from test.utils import run_given


def envelope(body, version="1.1"):
    namespace = orders.ENVELOPES[version]
    return f'<soap:Envelope xmlns:soap="{namespace}"><soap:Body>{body}</soap:Body></soap:Envelope>'.encode()


def fault(code, reason="failed", detail="", prefixes=""):
    return envelope(
        f"<soap:Fault {prefixes}><faultcode>{code}</faultcode><faultstring>{reason}</faultstring>{detail}</soap:Fault>"
    )


def fault_12(code, subcode=""):
    return envelope(
        f"<soap:Fault><soap:Code><soap:Value>soap:{code}</soap:Value>{subcode}</soap:Code>"
        '<soap:Reason><soap:Text xml:lang="en">failed</soap:Text></soap:Reason></soap:Fault>',
        "1.2",
    )


DISPATCHER = 'xmlns:a="http://schemas.microsoft.com/net/2005/12/windowscommunicationfoundation/dispatcher"'
CUSTOM = 'xmlns:app="urn:app"'
# What some toolkits answer with the code for server errors when a request has text in place of a number.
UNREADABLE_VALUE = "SOAP-ERROR: Encoding: Violation of encoding rules"
NOT_FOUND = '<detail><OrderNotFound xmlns="urn:orders"><id>7</id></OrderNotFound></detail>'
# Some servers add a declared fault to every unexpected error and leave it empty.
EMPTY_NOT_FOUND = '<detail><OrderNotFound xmlns="urn:orders"/></detail>'
CANCELLED = '<CancelOrderResponse xmlns="urn:orders"><cancelled>true</cancelled></CancelOrderResponse>'
TIMEOUT = '<detail><Timeout xmlns="urn:app"/></detail>'
TIMEOUT_SUBCODE = f"<soap:Subcode><soap:Value {CUSTOM}>app:Timeout</soap:Value></soap:Subcode>"
XML_DECLARATION = '<?xml version="1.0" encoding="{}"?>'
MULTIPART = 'multipart/related; type="application/xop+xml"; start="<root>"; boundary=parts; start-info="text/xml"'


def cancel_order(version="1.1"):
    document = orders.orders_wsdl("http://127.0.0.1:1/soap", version=version)
    return schemathesis.soap.from_file(document)["Orders"]["CancelOrder"]


@pytest.fixture
def operation():
    return cancel_order()


@pytest.fixture
def respond(response_factory):
    def respond(content, status_code=200, content_type="text/xml"):
        return response_factory.core(content=content, status_code=status_code, content_type=content_type)

    return respond


@pytest.fixture
def server_error_count(ctx):
    # Number of different failures when a service answers each body with the reason next to it.
    def server_error_count(document, name, calls):
        reasons = iter([reason for _, reason in calls])

        def respond():
            text = escape(next(reasons))
            return f"<soap:Fault><faultcode>soap:Server</faultcode><faultstring>{text}</faultstring></soap:Fault>", 500

        server = ctx.soap.serve(orders.orders_with_response(respond))
        config = schemathesis.Config.from_dict({"base-url": f"{server.base_url}/soap"})
        (service,) = schemathesis.soap.from_file(document, config=config).values()
        failures = set()
        for body, _ in calls:
            with pytest.raises(FailureGroup) as exc:
                service[name].Case(body=body).call_and_validate(checks=[not_a_server_error])
            failures.update(exc.value.exceptions)
        return len(failures)

    return server_error_count


def failures_of(operation, response, check):
    try:
        operation.Case(body={}).validate_response(response, checks=[check])
    except FailureGroup as group:
        return list(group.exceptions)
    return []


@pytest.mark.parametrize(
    ("content", "status_code", "is_reported"),
    [
        (envelope(CANCELLED), 200, True),
        (fault("soap:Client"), 500, False),
        (fault("soap:Server", detail=NOT_FOUND), 500, False),
        # Reported by `not_a_server_error`.
        (fault("soap:Server"), 500, False),
        # Nothing says that the service processed the request.
        (b"", 202, False),
        (b"<html/>", 200, False),
    ],
    ids=["success", "client-fault", "declared-fault", "server-fault", "empty", "no-envelope"],
)
def test_accepted_invalid_request(respond, content, status_code, is_reported):
    operation = cancel_order()
    operation.schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    (case, *_) = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 1)
    case.body = {"id": 1001, "reason": "fraud"}
    response = respond(content, status_code)
    if not is_reported:
        assert case.validate_response(response, checks=[negative_data_rejection]) is None
        return
    with pytest.raises(FailureGroup) as exc:
        case.validate_response(response, checks=[negative_data_rejection])
    (failure,) = exc.value.exceptions
    assert isinstance(failure, AcceptedNegativeData)
    assert failure.message == (
        "The service accepted a request that does not match the WSDL:\n\n"
        "- /CancelOrder/id: value has to be less than or equal than 1000, got 1001"
    )
    # The caller sent something else.
    case.validate_response(response, checks=[negative_data_rejection], transport_kwargs={"data": b"<other/>"})


BOOM = "SOAP fault `Server`: boom"
NOT_IN_THE_WSDL = (
    "The request does not match the WSDL:\n\n- /CancelOrder/id: value has to be less than or equal than 1000, got 1001"
)


@pytest.mark.parametrize(
    ("mode", "body", "kwargs", "content", "expected"),
    [
        (GenerationMode.NEGATIVE, {"id": 1001}, {}, fault("soap:Server", "boom"), f"{BOOM}\n\n{NOT_IN_THE_WSDL}"),
        (GenerationMode.NEGATIVE, {"id": 1001}, {}, b"", NOT_IN_THE_WSDL),
        # Not what was generated.
        (GenerationMode.NEGATIVE, {"id": 1}, {}, fault("soap:Server", "boom"), BOOM),
        (GenerationMode.NEGATIVE, {"id": 1001}, {"data": b"<other/>"}, fault("soap:Server", "boom"), BOOM),
        (GenerationMode.NEGATIVE, {"id": 1001}, {"data": "<other/>"}, fault("soap:Server", "boom"), BOOM),
        (GenerationMode.POSITIVE, {"id": 1}, {}, fault("soap:Server", "boom"), BOOM),
    ],
    ids=["fault", "empty-response", "repaired", "replaced-with-bytes", "replaced-with-text", "valid"],
)
def test_server_error_says_how_the_request_breaks_the_wsdl(ctx, mode, body, kwargs, content, expected):
    app = Flask("orders")
    app.add_url_rule("/soap", "soap", lambda: Response(content, 500, content_type="text/xml"), methods=["POST"])
    server = ctx.soap.serve(SoapApp(server=app))
    operation = cancel_order()
    (case,) = generate_many(operation.as_strategy(generation_mode=mode), 1)
    case.body = {**body, "reason": "fraud"}
    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(base_url=f"{server.base_url}/soap", checks=[not_a_server_error], **kwargs)
    (failure,) = exc.value.exceptions
    assert failure.message == expected


@pytest.mark.parametrize("is_selected", [True, False])
def test_accepted_invalid_request_is_reported_if_the_check_is_selected(respond, is_selected):
    operation = cancel_order()
    if is_selected:
        operation.schema.config.checks.update(included_check_names=["negative_data_rejection"])
    (case,) = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE), 1)
    response = respond(envelope(CANCELLED))
    if not is_selected:
        assert case.validate_response(response) is None
        return
    with pytest.raises(FailureGroup) as exc:
        case.validate_response(response)
    assert [type(failure) for failure in exc.value.exceptions] == [AcceptedNegativeData]


def test_accepted_valid_request_is_not_a_negative_data_failure(operation, respond):
    assert failures_of(operation, respond(envelope(CANCELLED)), negative_data_rejection) == []


def test_service_that_follows_its_wsdl_passes_all_checks(ctx):
    schema = schemathesis.soap.from_url(ctx.soap.serve(orders.calculator()).wsdl_url)
    load_all_checks()

    def test(case):
        case.call_and_validate(checks=CHECKS.get_all())

    run_given(schema["Calculator"]["Add"].as_strategy(), max_examples=5)(test)


@pytest.mark.parametrize(
    ("content", "status_code"),
    [
        (envelope(CANCELLED), 200),
        (fault("soap:Client"), 500),
        (fault("Client"), 500),
        (fault("soap:Client.Validation"), 400),
        (fault("soap:VersionMismatch"), 500),
        (fault("soap:MustUnderstand"), 500),
        (fault("a:DeserializationFailed", prefixes=DISPATCHER), 500),
        # A code that does not say who is at fault gives no verdict, whatever the status.
        (fault("app:Custom", prefixes=CUSTOM), 500),
        (fault("soap:Unknown"), 500),
        # Some toolkits send every declared fault with the code for server errors.
        (fault("soap:Server", detail=NOT_FOUND), 500),
        (fault("soap:Server", UNREADABLE_VALUE), 500),
    ],
    ids=[
        "success",
        "client",
        "client-without-prefix",
        "client-with-subcode",
        "version-mismatch",
        "must-understand",
        "vendor-rejection",
        "vendor-code",
        "unknown-code",
        "declared-fault",
        "unreadable-value",
    ],
)
def test_response_is_not_a_server_error(operation, respond, content, status_code):
    assert failures_of(operation, respond(content, status_code), not_a_server_error) == []


def test_declared_fault_without_content_in_its_type_is_not_a_server_error(respond):
    document = orders.orders_wsdl("http://127.0.0.1:1/soap")
    document = re.sub(
        '(<xs:element name="OrderNotFound">).*?</xs:complexType>', r"\1<xs:complexType/>", document, flags=re.DOTALL
    )
    operation = schemathesis.soap.from_file(document)["Orders"]["CancelOrder"]
    assert failures_of(operation, respond(fault("soap:Server", detail=EMPTY_NOT_FOUND), 500), not_a_server_error) == []


def test_empty_declared_fault_is_not_a_server_error_when_the_operation_declares_several(respond):
    document = orders.orders_wsdl("http://127.0.0.1:1/soap")
    declared = '<wsdl:fault name="OrderNotFound" message="tns:OrderNotFoundFault"/>'
    document = document.replace(declared, declared + declared.replace('"OrderNotFound"', '"OrderIsLocked"'))
    operation = schemathesis.soap.from_file(document)["Orders"]["CancelOrder"]
    assert failures_of(operation, respond(fault("soap:Server", detail=EMPTY_NOT_FOUND), 500), not_a_server_error) == []


@pytest.mark.parametrize(
    ("content", "status_code", "message"),
    [
        (fault("soap:Server", "boom"), 500, "SOAP fault `Server`: boom"),
        (fault("soap:Server", "boom"), 200, "SOAP fault `Server`: boom"),
        (fault("soap:Server.Database", "boom"), 500, "SOAP fault `Server/Database`: boom"),
        (fault("a:InternalServiceFault", "boom", prefixes=DISPATCHER), 500, "SOAP fault `InternalServiceFault`: boom"),
        (fault("soap:Server", "boom", EMPTY_NOT_FOUND), 500, "SOAP fault `Server`: boom"),
        # The service failed to write its own response.
        (
            fault("soap:Server", "SOAP-ERROR: Encoding: object has no 'id' property"),
            500,
            "SOAP fault `Server`: SOAP-ERROR: Encoding: object has no 'id' property",
        ),
        (b"<html>Bad Gateway</html>", 502, ""),
        (b"", 500, ""),
    ],
    ids=[
        "server",
        "server-with-success-status",
        "server-with-subcode",
        "vendor-code",
        "empty-declared-fault",
        "unwritable-response",
        "no-envelope",
        "empty",
    ],
)
def test_response_is_a_server_error(operation, respond, content, status_code, message):
    (failure,) = failures_of(operation, respond(content, status_code), not_a_server_error)
    assert (type(failure), failure.status_code, failure.message) == (ServerError, status_code, message)


@pytest.mark.parametrize(
    "content",
    [
        fault_12("Sender"),
        fault_12("DataEncodingUnknown"),
        fault_12("Receiver").replace(b">failed<", f">{UNREADABLE_VALUE}<".encode()),
    ],
    ids=["sender", "data-encoding-unknown", "unreadable-value"],
)
def test_soap_12_rejection_is_not_a_server_error(respond, content):
    assert failures_of(cancel_order("1.2"), respond(content, 500), not_a_server_error) == []


@pytest.mark.parametrize(
    ("subcode", "expected"),
    [
        ("", "Receiver"),
        (TIMEOUT_SUBCODE, "Receiver/Timeout"),
        (TIMEOUT_SUBCODE.replace("</soap:Subcode>", f"{TIMEOUT_SUBCODE}</soap:Subcode>"), "Receiver/Timeout/Timeout"),
    ],
    ids=["none", "one", "nested"],
)
def test_soap_12_server_fault_names_its_codes(respond, subcode, expected):
    (failure,) = failures_of(cancel_order("1.2"), respond(fault_12("Receiver", subcode), 500), not_a_server_error)
    assert failure.message == f"SOAP fault `{expected}`: failed"


@pytest.mark.parametrize(
    ("status_code", "expected_statuses", "is_reported"),
    [
        (500, ["2XX", "500"], False),
        # The fault says what a successful status does not.
        (200, ["2XX", "500"], False),
        (503, ["2XX", "503"], False),
        (200, ["2XX", "503"], True),
        (502, ["2XX", "503"], True),
    ],
)
def test_server_fault_with_configured_statuses(operation, respond, status_code, expected_statuses, is_reported):
    operation.schema.config.checks.not_a_server_error.expected_statuses = expected_statuses
    failures = failures_of(operation, respond(fault("soap:Server"), status_code), not_a_server_error)
    assert bool(failures) == is_reported


UNKNOWN_COLUMN = "Unknown column 'total' in 'SELECT'"
DUPLICATE_ENTRY = "Duplicate entry 'ab' for key 'uk_order_reference'"


def cancelled(text):
    return envelope(CANCELLED.replace("true", text))


@pytest.mark.parametrize(
    "error",
    [
        "SQLSTATE[42S22]: Column not found: 1054 Unknown column 'x' in 'where clause'",
        "SQLSTATE[23000]: Integrity constraint violation: 1048 Column 'title' cannot be null",
        "SQLSTATE[HY000] [2002] Connection refused",
        "You have an error in your SQL syntax; check the manual that corresponds to your MySQL server version for the "
        "right syntax to use near 'x' at line 1",
        UNKNOWN_COLUMN,
        "Table 'shop.orders' doesn't exist",
        "Deadlock found when trying to get lock; try restarting transaction",
        "Lock wait timeout exceeded; try restarting transaction",
        'ERROR:  syntax error at or near "x"',
        "ERROR: syntax error at end of input",
        'ERROR: column "total" does not exist',
        "ERROR: column o.total does not exist",
        'ERROR: relation "orders" does not exist',
        "ERROR: deadlock detected",
        'relation "orders" does not exist\nLINE 1: SELECT * FROM orders',
        'syntax error at or near "x"\nLINE 1: SELECT x x',
        "current transaction is aborted, commands ignored until end of transaction block",
        'near "x": syntax error',
        'unrecognized token: "x"',
        "no such table: orders",
        "no such column: total",
        "Incorrect syntax near 'x'.",
        "Incorrect syntax near the keyword 'FROM'.",
        "Unclosed quotation mark after the character string 'x'.",
        "Invalid object name 'dbo.orders'.",
        "Invalid column name 'total'.",
        "Transaction (Process ID 52) was deadlocked on lock resources with another process and has been chosen as the "
        "deadlock victim. Rerun the transaction.",
        "ORA-00942: table or view does not exist",
        "ORA-01756: quoted string not properly terminated",
        "ORA-00060: deadlock detected while waiting for resource",
    ],
)
def test_database_error_in_any_response_is_a_server_error(operation, respond, error):
    for content, status_code in (
        (fault("soap:Client", error), 200),
        (fault("soap:Client", f"Cannot cancel the order: {error}"), 500),
        (fault("soap:Server", "failed", NOT_FOUND.replace("7", error)), 500),
        (fault("app:Custom", error, prefixes=CUSTOM), 500),
        (cancelled(error), 200),
        (cancelled(f"\n  {error}\n"), 200),
        (f"<p>Cannot cancel the order: {error}</p>".encode(), 200),
    ):
        (failure,) = failures_of(operation, respond(content, status_code), not_a_server_error)
        assert (type(failure), failure.status_code) == (ServerError, status_code)
        assert failure.message.startswith(f"Database error in the response: {error}"), content


@pytest.mark.parametrize(
    "content",
    [
        *(
            build(text)
            for build in (lambda reason: fault("soap:Client", reason), cancelled)
            for text in (
                # The database refused a value in the request.
                DUPLICATE_ENTRY,
                "Data too long for column 'reason' at row 1",
                "Cannot add or update a child row: a foreign key constraint fails (`shop`.`orders`)",
                'ERROR: duplicate key value violates unique constraint "orders_pkey"',
                "UNIQUE constraint failed: orders.id",
                "Cannot insert duplicate key in object 'dbo.orders'.",
                "ORA-00001: unique constraint (SHOP.ORDERS_PK) violated",
                # Refusals written in stored procedures.
                "ORA-20001: The order is already shipped",
                # Words that database errors also have.
                "The database is not available",
                "SQL reports are disabled",
                'Column "total" does not exist',
                "Table 'orders' doesn't exist",
                "Unknown column in the uploaded file",
            )
        ),
        # Documentation, or a line of a log.
        cancelled(f"MySQL answers {UNKNOWN_COLUMN} when a column is missing"),
        cancelled("2026-01-01 10:00:00 no such table: orders"),
    ],
)
def test_response_without_a_database_error(operation, respond, content):
    assert failures_of(operation, respond(content), not_a_server_error) == []


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ([fault("soap:Client", UNKNOWN_COLUMN.replace("total", name)) for name in ("a", "b'c", "\n1")], 1),
        (
            [
                fault("soap:Client", UNKNOWN_COLUMN),
                cancelled(UNKNOWN_COLUMN),
                b"<p>Unknown column <b>&#039;total&#039;</b> in &#039;SELECT&#039;</p>",
            ],
            1,
        ),
        ([cancelled(f"Table 'shop.{name}' doesn't exist") for name in ("a", "b")], 1),
        (
            [
                cancelled(f"SQLSTATE[42S22]: Column not found: 1054 Unknown column '{name}' in 'where clause'")
                for name in ("a", "b")
            ],
            1,
        ),
        (
            [
                cancelled("SQLSTATE[23000]: Integrity constraint violation: 1048 Column 'title' cannot be null"),
                cancelled("SQLSTATE[23000]: Integrity constraint violation: 1062 Duplicate entry 'a' for key 'title'"),
            ],
            2,
        ),
        *(
            (
                [
                    cancelled(f"SQLSTATE[23000]: Integrity constraint violation: {text.format(value, name)}")
                    for value, name in (("1", "first"), ("2", "first"), ("1", "second"))
                ],
                2,
            )
            for text in (
                "1048 Column '{1}' cannot be null",
                "1062 Duplicate entry '{0}' for key 'orders.{1}'",
                "1452 Cannot add or update a child row: a foreign key constraint fails (`shop`.`orders`, CONSTRAINT "
                "`{1}` FOREIGN KEY (`shop_id`) REFERENCES `shops` (`id`)), query was: UPDATE orders SET shop_id = {0}",
                '7 ERROR:  null value in column "{1}" of relation "orders" violates not-null constraint\n'
                "DETAIL:  Failing row contains ({0}, null).",
            )
        ),
        ([cancelled("ORA-00942: table or view does not exist"), cancelled('ORA-00904: "X": invalid identifier')], 2),
    ],
    ids=[
        "values",
        "places",
        "tables",
        "unknown-columns",
        "driver-codes",
        "null-columns",
        "duplicate-keys",
        "foreign-keys",
        "null-columns-in-postgres",
        "codes",
    ],
)
def test_database_errors_are_grouped_by_their_cause(operation, respond, contents, expected):
    failures = [failures_of(operation, respond(content), not_a_server_error) for content in contents]
    assert [len(found) for found in failures] == [1] * len(contents)
    assert len({failure for (failure,) in failures}) == expected


@pytest.mark.parametrize(
    "build",
    [
        # Not XML because of the control character.
        lambda error: fault(
            "soap:Client", error, "<detail><![CDATA[#0 /app/db.php(89): Query->run('\x01')]]></detail>"
        ),
        lambda error: f"<h1>Error</h1><p>{error}<br/>#0 /app/db.php(89): Query->run()</p>".encode(),
    ],
    ids=["broken-envelope", "page"],
)
def test_database_error_ends_with_its_element(operation, respond, build):
    error = "SQLSTATE[42S22]: Column not found: 1054 Unknown column &#039;a&#039; in &#039;where clause&#039;"
    (failure,) = failures_of(operation, respond(build(error)), not_a_server_error)
    assert failure.message == f"Database error in the response: {html.unescape(error)}"


def test_long_database_errors_are_cut(operation, respond):
    (failure,) = failures_of(operation, respond(cancelled(UNKNOWN_COLUMN + "x" * 5000)), not_a_server_error)
    assert len(failure.message) < 1000


@pytest.mark.parametrize("is_sent", [True, False])
def test_database_error_from_the_request_is_not_reported(ctx, is_sent):
    def respond():
        received = request.get_data(as_text=True)
        text = re.search("<note>(.*)</note>", received).group(1) if is_sent else UNKNOWN_COLUMN
        return f"<soap:Fault><faultcode>soap:Client</faultcode><faultstring>{text}</faultstring></soap:Fault>", 200

    schema = schemathesis.soap.from_url(ctx.soap.serve(orders.orders_with_response(respond)).wsdl_url)
    case = schema["Orders"]["GetOrder"].Case(body={"id": 1, "note": f"<{UNKNOWN_COLUMN}>" if is_sent else "total"})
    if is_sent:
        case.call_and_validate(checks=[not_a_server_error])
        return
    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(checks=[not_a_server_error])
    assert [type(failure) for failure in exc.value.exceptions] == [ServerError]


@pytest.mark.parametrize(
    ("content", "status_code", "message"),
    [
        (fault("soap:Server", f"Failed: {UNKNOWN_COLUMN}"), 200, f"SOAP fault `Server`: Failed: {UNKNOWN_COLUMN}"),
        (f"<p>{UNKNOWN_COLUMN}</p>".encode(), 500, ""),
    ],
    ids=["server-fault", "error-status"],
)
def test_response_that_already_says_the_service_failed(operation, respond, content, status_code, message):
    (failure,) = failures_of(operation, respond(content, status_code), not_a_server_error)
    assert failure.message == message


def test_database_error_can_be_expected(operation, respond):
    operation.schema.config.checks.not_a_server_error.expected_statuses = ["2XX", "500"]
    assert failures_of(operation, respond(cancelled(UNKNOWN_COLUMN)), not_a_server_error) == []


@pytest.mark.parametrize(
    ("content", "status_code", "expected"),
    [
        *((fault("soap:Client"), status, 400) for status in (200, 400, 404, 500)),
        *((fault("soap:Client"), status, status) for status in (401, 403, 429)),
        (fault("soap:Server"), 200, 500),
        (fault("soap:Server", detail=NOT_FOUND), 500, 500),
        (fault("soap:Client", detail=NOT_FOUND), 500, 400),
        *((fault("app:Custom", prefixes=CUSTOM), status, status) for status in (200, 400, 500)),
        (envelope(CANCELLED), 200, 200),
        (cancelled(UNKNOWN_COLUMN), 200, 500),
    ],
)
def test_status_of_a_response(operation, respond, content, status_code, expected):
    assert operation.schema.response_status_code(respond(content, status_code)) == expected


@pytest.mark.parametrize(
    ("content", "status_code", "expected"),
    [
        (fault("soap:Client"), 500, CallOutcome.REJECTED),
        (fault("soap:Server"), 200, CallOutcome.UNINFORMATIVE),
        (fault("soap:Server", UNREADABLE_VALUE), 500, CallOutcome.REJECTED),
        (fault("app:Custom", prefixes=CUSTOM), 200, CallOutcome.UNINFORMATIVE),
        (envelope(CANCELLED), 200, CallOutcome.ACCEPTED),
        (b"", 503, CallOutcome.UNINFORMATIVE),
        (cancelled(UNKNOWN_COLUMN), 200, CallOutcome.UNINFORMATIVE),
    ],
    ids=[
        "client-fault",
        "server-fault",
        "unreadable-value",
        "custom-fault",
        "success",
        "no-envelope",
        "database-error",
    ],
)
def test_outcome_of_a_call(operation, respond, content, status_code, expected):
    assert operation.schema.classify_call_outcome(operation.Case(body={}), respond(content, status_code)) == expected


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ([fault("soap:Server", detail=TIMEOUT), fault("soap:Server", detail=TIMEOUT.replace("Timeout", "Other"))], 2),
        ([fault("soap:Server", "Lock is held", TIMEOUT), fault("soap:Server", "Disk is full", TIMEOUT)], 2),
        ([fault("soap:Server.Lock", "Failed"), fault("soap:Server.Disk", "Failed")], 2),
        ([fault("soap:Server", "first", EMPTY_NOT_FOUND), fault("soap:Server", "second", EMPTY_NOT_FOUND)], 2),
        ([fault("soap:Server", "Order 1 failed", TIMEOUT), fault("soap:Server", "Order 2 failed", TIMEOUT)], 1),
    ],
    ids=["details", "reasons-with-the-same-detail", "codes", "empty-declared-faults", "numbers-with-the-same-detail"],
)
def test_server_faults_are_grouped_by_their_parts(operation, respond, contents, expected):
    failures = {
        failure for content in contents for failure in failures_of(operation, respond(content, 500), not_a_server_error)
    }
    assert len(failures) == expected


LONG_REASON = f"Cannot run {'the same long query ' * 10} on the table"


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([("a", "Database is down"), ("a", "Division by zero")], 2),
        ([("a", "Unknown column 'total'"), ("a", "Unknown column 'price'")], 2),
        ([("a", "Data too long for column 'title'"), ("a", "Data too long for column 'note'")], 2),
        # The character set of the database cannot store some texts, whatever the column.
        (
            [
                ("a", r"Failed; Incorrect string value: '\xF0\x9F\x98\x80' for column 'title' at row 1"),
                ("a", r"Failed; Incorrect string value: '\xF1\xBD'\xAD...' for column `shop`.`orders`.`note` at row 1"),
            ],
            1,
        ),
        ([("a", f"{LONG_REASON} Orders"), ("a", f"{LONG_REASON} Customers")], 2),
        ([("a", f"{LONG_REASON * 5} Orders"), ("a", f"{LONG_REASON * 5} Customers")], 1),
        ([("a", "\u041d\u0435\u0442 \u0437\u0430\u043a\u0430\u0437\u0430"), ("a", "\u0421\u0431\u043e\u0439")], 2),
        ([("kitten", "Bad session kitten"), ("black puppy", "Bad session black puppy")], 1),
        ([("Kitten", "Bad session KITTEN"), ("puppy", "Bad session puppy")], 1),
        ([("kitten", "Bad session kitten"), ("a", "Bad session a"), ("", "Bad session ")], 1),
        ([("kitten", "No kitten_label or kitten"), ("puppy", "No puppy_label or puppy")], 1),
        ([("kitten puppy", "Bad kitten puppy"), ("puppy", "Bad puppy")], 1),
        # Values that are a part of the reason by chance.
        ([("a", "Not a session"), ("ess", "Not a session"), ("not here", "Not a session")], 1),
        ([("null", "Session is null"), ("kitten", "Session is null")], 1),
        ([("tea & <cake>", "No tea &amp; &lt;cake&gt;"), ("kitten", "No kitten")], 1),
        ([("kitten\u00e9table", "No kitten\u00c3\u00a9table"), ("pup\u00e9kitten", "No pup?kitten")], 1),
        ([("\uf8ff", r"Bad value '\xEF\xA3\xBF...'"), ("\u82b1", r"Bad value '\u82b1'")], 1),
        ([("a", "Bad value 'a'"), ("\U0002fcfa", r"Bad value '\U0002fcfa'")], 1),
        ([("\ufffd", r"Bad value '\u{fffd}'"), ("\ufeff", r"Bad value '\x{feff}'")], 1),
        ([("a", "Bad value 'a'"), ("kitten\ntable\tleg", r"Bad value 'kitten\ntable\tleg'")], 1),
        (
            [
                ("a", "Bad value 'a'"),
                ("kitten \u0441\u0442\u043e\u043b leg", "Bad value 'kitten \u0441\u0442\u043e\u043b leg'"),
                ("kitten \u0441\u0442\u043e\u043b leg", r"Bad value 'kitten \u0441\u0442\u043e\u043b leg'"),
            ],
            1,
        ),
        ([("a", "No order -5"), ("a", "No order 5"), ("a", "No order 1.5E+19"), ("a", "No order NaN")], 1),
        ([("a", "Bad Order@1b2c3d"), ("a", "Bad Order@0x7f3a2c99")], 1),
        (
            [
                ("a", "Call 3f0a1c2e-abcd-4def-beef-0123456789ab failed"),
                ("a", "Call 7b1d2c3e-1234-4a5b-8c6d-0123456789ab failed"),
            ],
            1,
        ),
        ([("a", "Failed at Sun Dec 27 02:31:00 2026"), ("a", "Failed at Mon Jan 4 12:00:00 2027")], 1),
    ],
    ids=[
        "reasons",
        "quoted-names",
        "columns",
        "columns-that-cannot-store-a-text",
        "end-of-a-long-reason",
        "end-of-a-very-long-reason",
        "another-alphabet",
        "echoed-value",
        "echoed-value-in-upper-case",
        "echoed-short-values",
        "echoed-value-in-a-name",
        "echoed-values-with-a-common-word",
        "value-in-the-wording",
        "null-in-the-wording",
        "echoed-value-with-entities",
        "echoed-value-in-another-encoding",
        "echoed-value-with-escapes",
        "echoed-value-with-a-long-escape",
        "echoed-value-with-escapes-in-braces",
        "echoed-value-with-escaped-whitespace",
        "echoed-value-in-two-alphabets",
        "numbers",
        "addresses",
        "identifiers",
        "timestamps",
    ],
)
def test_server_faults_are_grouped_by_their_cause(server_error_count, calls, expected):
    calls = [({"id": 1, "note": value}, reason) for value, reason in calls]
    assert server_error_count(orders.orders_wsdl("http://test/soap"), "GetOrder", calls) == expected


def folder(id_, realm):
    return {"target": {"@id": id_, "title": "a"}, "owner": {"@realm": realm, "$value": "a"}}


@pytest.mark.parametrize(
    "calls",
    [
        [(folder("kitten", "a"), "No kitten"), (folder("puppy", "a"), "No puppy")],
        [(folder("kitten puppy", "kitten"), "No kitten puppy"), (folder("puppy", "a"), "No puppy")],
        [(b"<Envelope><id>kitten</id></Envelope>", "No kitten"), (b"<Envelope><id>puppy</id></Envelope>", "No puppy")],
    ],
    ids=["attribute", "value-that-starts-with-another-one", "serialized-body"],
)
def test_server_fault_that_repeats_a_value_of_a_folder(server_error_count, calls):
    document = tickets.tickets_wsdl(operations=tickets.FOLDER_OPERATIONS, types=tickets.FOLDER_TYPES)
    assert server_error_count(document, "RenameFolder", calls) == 1


def test_server_fault_with_a_header_value_the_wsdl_lists(server_error_count):
    document = tickets.tickets_wsdl_with_session("http://test/soap").replace(
        'name="token" type="xs:string"', 'name="token" type="tns:Priority"'
    )
    calls = [
        ({"$header": {"Session": {"token": token, "retries": 1}}, "subject": "a"}, "The load is high")
        for token in ("low", "high")
    ]
    assert server_error_count(document, "OpenTicket", calls) == 1


def test_server_faults_for_requests_without_an_envelope(server_error_count):
    calls = [(b"kitten", "Cannot read kitten"), (b"kitten", "Cannot read kitten")]
    assert server_error_count(orders.orders_wsdl("http://test/soap"), "GetOrder", calls) == 1


def test_server_fault_of_an_operation_with_unsupported_messages(server_error_count):
    document = orders.orders_wsdl("http://test/soap").replace('element="tns:GetOrder"', 'element="tns:Missing"')
    calls = [(b"<note>kitten</note>", "No kitten"), (b"<note>puppy</note>", "No puppy")]
    assert server_error_count(document, "GetOrder", calls) == 1


@pytest.mark.parametrize(
    "calls",
    [
        [("mistake", "Order made by mistake"), ("fraud", "Order made by mistake")],
        [("mistake", "Cannot refund mistake"), ("fraud", "Cannot refund fraud")],
    ],
    ids=["in-the-wording", "echoed"],
)
def test_server_fault_with_a_value_the_wsdl_lists(server_error_count, calls):
    calls = [({"id": 1, "reason": value}, reason) for value, reason in calls]
    assert server_error_count(orders.orders_wsdl("http://test/soap"), "CancelOrder", calls) == 1


@pytest.mark.parametrize(
    ("content", "status_code"),
    [
        (envelope(CANCELLED), 200),
        (envelope(CANCELLED).replace(b"<soap:Body>", b"<soap:Header/><soap:Body>"), 200),
        (b"<!-- one -->" + envelope(CANCELLED).replace(b"<soap:Body>", b"<!-- two --><?three?><soap:Body>"), 200),
        (envelope(CANCELLED).replace(b"</soap:Envelope>", b'<x xmlns="urn:app"/></soap:Envelope>'), 200),
        # The parser stops at this depth, so nothing is known about the envelope.
        (envelope("<x>" * 1000 + "</x>" * 1000), 200),
        (fault("soap:Client"), 500),
        (fault("soap:Client", detail='<x xmlns="urn:app"/>'), 500),
        # A service of one version refuses a request of another one in its own version.
        (fault_12("VersionMismatch"), 500),
        (b"<html>Bad Gateway</html>", 502),
        (b"Bad Gateway", 502),
        (b"<html><br>" + envelope(CANCELLED), 502),
        (b"", 503),
    ],
    ids=[
        "output",
        "header",
        "comments",
        "element-after-body",
        "too-deep",
        "fault",
        "fault-with-another-element",
        "fault-of-another-version",
        "html-error",
        "text-error",
        "html-error-with-an-envelope",
        "empty-error",
    ],
)
def test_valid_envelope(operation, respond, content, status_code):
    assert failures_of(operation, respond(content, status_code), response_schema_conformance) == []


@pytest.mark.parametrize(
    ("content", "status_code", "message"),
    [
        (b"<html>Welcome</html>", 200, "The root element is `html`, not a SOAP `Envelope`"),
        (b"", 200, "The response has no body"),
        (envelope("", "1.2"), 200, "The response is a SOAP 1.2 envelope, the binding declares SOAP 1.1"),
        (
            envelope(CANCELLED).replace(b"<soap:Body>", b"<x/><soap:Body>"),
            200,
            "`Envelope` contains `x`, `Body`, expected an optional `Header` and one `Body`",
        ),
        (
            envelope(CANCELLED).replace(b"</soap:Envelope>", b"<soap:Body/><x/></soap:Envelope>"),
            200,
            "`Envelope` contains `Body`, `Body`, `x`, expected an optional `Header` and one `Body`",
        ),
        (
            f'<soap:Envelope xmlns:soap="{orders.ENVELOPES["1.1"]}"/>'.encode(),
            200,
            "`Envelope` contains nothing, expected an optional `Header` and one `Body`",
        ),
        (
            envelope("").replace(b"soap:Body", b"soap:Header"),
            200,
            "`Envelope` contains `Header`, expected an optional `Header` and one `Body`",
        ),
        (
            envelope("<soap:Fault><faultcode>soap:Server</faultcode></soap:Fault>"),
            500,
            "`Fault` lacks an unqualified `faultcode` or `faultstring`",
        ),
        (
            fault("soap:Server").replace(b"faultcode>", b"soap:faultcode>"),
            500,
            "`Fault` lacks an unqualified `faultcode` or `faultstring`",
        ),
        (envelope("<soap:Fault><soap:Code/></soap:Fault>", "1.2"), 500, "`Fault` lacks `Code/Value` or `Reason/Text`"),
        (
            fault("soap:Server")[:-20],
            500,
            "Cannot read the response as XML: invalid XML syntax: unclosed token: line 1, column 174",
        ),
        (
            b'\xef\xbb\xbf<?xml version="1.0"?>\n<!-- one -->' + fault("soap:Server", "a & b"),
            500,
            "Cannot read the response as XML: invalid XML syntax: not well-formed (invalid token): line 2, column 156",
        ),
    ],
    ids=[
        "other-document",
        "empty",
        "other-version",
        "unknown-child",
        "elements-after-body",
        "nothing",
        "no-body",
        "fault-without-reason",
        "qualified-fault-code",
        "soap-12-fault-without-code",
        "cut-fault",
        "unescaped-fault",
    ],
)
def test_malformed_envelope(operation, respond, content, status_code, message):
    (failure,) = failures_of(operation, respond(content, status_code), response_schema_conformance)
    assert (type(failure), failure.message) == (MalformedSoapEnvelope, message)


def test_entity_declarations_are_refused(operation, respond):
    content = b'<!DOCTYPE x [<!ENTITY e "v">]>' + envelope(CANCELLED.replace("true", "&e;"))
    (failure,) = failures_of(operation, respond(content), response_schema_conformance)
    assert failure.message.startswith("The response uses XML features SOAP forbids: ")


def test_soap_12_envelope_ends_with_its_body(respond):
    content = envelope("", "1.2").replace(b"</soap:Envelope>", b'<x xmlns="urn:app"/></soap:Envelope>')
    (failure,) = failures_of(cancel_order("1.2"), respond(content), response_schema_conformance)
    assert failure.message == "`Envelope` contains `Body`, `x`, expected an optional `Header` and one `Body`"


def test_same_problem_of_different_envelopes_is_one_failure(operation, respond):
    first, second, third = (
        failures_of(operation, respond(content), response_schema_conformance)[0]
        for content in (b"first", b"second, longer", b"<html/>")
    )
    assert first == second != third


def test_empty_response_to_a_one_way_operation(respond):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace('<wsdl:output message="tns:AddOut"/>', "")
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    assert failures_of(operation, respond(b"", 202), response_schema_conformance) == []


def multipart(content):
    # The envelope is not the first part, so it is found by its ID.
    return (
        b"--parts\r\nContent-Type: image/png\r\nContent-ID: <im\xe9ge>\r\n\r\n\x89PNG\r\n--parts\r\n"
        b'Content-Type: application/xop+xml; type="text/xml"\r\nContent-ID: <root>\r\n\r\n'
        + content
        + b"\r\n--parts--\r\n"
    )


def test_multipart_response(operation, respond):
    response = respond(multipart(envelope(CANCELLED)), content_type=MULTIPART)
    assert failures_of(operation, response, response_schema_conformance) == []
    assert operation.schema.response_status_code(respond(multipart(fault("soap:Client")), 500, MULTIPART)) == 400


def test_multipart_response_with_a_start_without_brackets(operation, respond):
    response = respond(multipart(envelope(CANCELLED)), content_type=MULTIPART.replace("<root>", "root"))
    assert failures_of(operation, response, response_schema_conformance) == []


@pytest.mark.parametrize("start", ["", 'start="<other>"; '], ids=["absent", "unknown"])
def test_envelope_is_the_first_part_when_the_header_names_none(operation, respond, start):
    content = b"--parts\r\nContent-Type: text/xml\r\n\r\n" + envelope(CANCELLED) + b"\r\n--parts--\r\n"
    response = respond(content, content_type=f"multipart/related; {start}boundary=parts")
    assert failures_of(operation, response, response_schema_conformance) == []


@pytest.mark.parametrize("content_type", ["multipart/related", "multipart/related; boundary=other"])
def test_multipart_response_without_its_boundary(operation, respond, content_type):
    response = respond(multipart(envelope(CANCELLED)), content_type=content_type)
    (failure,) = failures_of(operation, response, response_schema_conformance)
    assert failure.message.startswith("Cannot read the response as XML: ")


@pytest.mark.parametrize(
    ("declaration", "content_type"),
    [
        (XML_DECLARATION.format("Shift_JIS"), "text/xml"),
        ("", "text/xml; charset=Shift_JIS"),
        (XML_DECLARATION.format("Shift_JIS"), "text/xml; charset=Shift_JIS"),
    ],
    ids=["declaration", "header", "both"],
)
def test_response_in_another_encoding(operation, respond, declaration, content_type):
    content = (declaration + fault("soap:Server", "\u82b1\u5b50").decode()).encode("shift_jis")
    (failure,) = failures_of(operation, respond(content, 500, content_type), not_a_server_error)
    assert failure.message == "SOAP fault `Server`: \u82b1\u5b50"


@pytest.mark.parametrize(
    ("declaration", "content_type"),
    [
        *((XML_DECLARATION.format(name), "text/xml") for name in ("unknown", "hex", "shift_jis")),
        *(("", f"text/xml; charset={name}") for name in ("unknown", "ascii", "hex")),
    ],
)
def test_response_its_encoding_cannot_read(operation, respond, declaration, content_type):
    response = respond(declaration.encode() + b"<a>\xfd\xff</a>", content_type=content_type)
    (failure,) = failures_of(operation, response, response_schema_conformance)
    assert failure.message.startswith("Cannot read the response as XML: ")


SHAPES = """<wsdl:definitions name="Shapes" targetNamespace="urn:shapes" xmlns:tns="urn:shapes"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
  <wsdl:types><xs:schema targetNamespace="urn:shapes">
    <xs:simpleType name="Color"><xs:restriction base="xs:QName">
      <xs:enumeration value="tns:red"/><xs:enumeration value="tns:blue"/>
    </xs:restriction></xs:simpleType>
    <xs:attribute name="color" type="tns:Color" default="tns:blue"/>
    <xs:complexType name="Shape" abstract="true"><xs:sequence>
      <xs:element name="inside" type="tns:Shape" minOccurs="0"/>
    </xs:sequence></xs:complexType>
    <xs:complexType name="Circle"><xs:complexContent><xs:extension base="tns:Shape">
      <xs:attribute name="radius" type="xs:int"/>
    </xs:extension></xs:complexContent></xs:complexType>
    <xs:element name="Get"><xs:complexType/></xs:element>
    <xs:element name="Got"><xs:complexType><xs:sequence>
      <xs:element name="shape" type="tns:Shape" minOccurs="0" maxOccurs="9"/>
      <xs:element name="kind" type="xs:QName" minOccurs="0"/>
      <xs:element name="color" type="tns:Color" default="tns:red" minOccurs="0"/>
      <xs:element name="unit" type="xs:QName" fixed="tns:meter" minOccurs="0"/>
      <xs:element name="border" minOccurs="0"><xs:complexType>
        <xs:attribute name="color" type="tns:Color" default="tns:red"/>
        <xs:attribute ref="tns:color"/>
        <xs:attribute name="unit" type="xs:QName" fixed="tns:meter"/>
      </xs:complexType></xs:element>
      <xs:element name="icon" type="xs:base64Binary" minOccurs="0"/>
      <xs:element name="area" type="xs:decimal" minOccurs="0"/>
      <xs:element name="share" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:decimal"><xs:maxInclusive value="1"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="built" type="xs:date" minOccurs="0"/>
      <xs:element name="sold" minOccurs="0"><xs:simpleType><xs:restriction base="xs:date">
        <xs:minInclusive value="2026-01-01"/><xs:maxInclusive value="99999999999-01-01"/>
      </xs:restriction></xs:simpleType></xs:element>
      <xs:element name="ratio" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:double"><xs:minExclusive value="0"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="word" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="\\w+"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="text" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="\\S+"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="mark" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="\\W"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="gap" minOccurs="0"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="\\s"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="any" minOccurs="0"><xs:complexType>
        <xs:sequence><xs:any namespace="##other" minOccurs="0" maxOccurs="9"/></xs:sequence>
        <xs:anyAttribute namespace="##other"/>
      </xs:complexType></xs:element>
    </xs:sequence></xs:complexType></xs:element>
  </xs:schema></wsdl:types>
  <wsdl:message name="In"><wsdl:part name="body" element="tns:Get"/></wsdl:message>
  <wsdl:message name="Out"><wsdl:part name="body" element="tns:Got"/></wsdl:message>
  <wsdl:portType name="Port"><wsdl:operation name="Get">
    <wsdl:input message="tns:In"/><wsdl:output message="tns:Out"/>
  </wsdl:operation></wsdl:portType>
  <wsdl:binding name="Binding" type="tns:Port">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="Get"><soap:operation soapAction=""/>
      <wsdl:input><soap:body use="literal"/></wsdl:input>
      <wsdl:output><soap:body use="literal"/></wsdl:output>
    </wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="Shapes">
    <wsdl:port name="Port" binding="tns:Binding"><soap:address location="http://127.0.0.1:1/soap"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""
XSI = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
CIRCLE = '<shape xsi:type="s:Circle" radius="1"/>'
ICON = '<icon><xop:Include xmlns:xop="http://www.w3.org/2004/08/xop/include" href="cid:image"/></icon>'
WIDE = '<shape xsi:type="s:Circle" radius="wide"/>'


# More than a 64-bit float can hold.
LARGE = "9" * 320


def got(content, declarations=""):
    return envelope(f'<s:Got xmlns:s="urn:shapes" {XSI} {declarations}>{content}</s:Got>')


def get_shape(old="", new=""):
    assert old in SHAPES
    return schemathesis.soap.from_file(SHAPES.replace(old, new))["Shapes"]["Get"]


def violations(operation, response):
    failures = failures_of(operation, response, response_schema_conformance)
    assert all(type(failure) is SoapSchemaViolation for failure in failures), failures
    return [failure.message for failure in failures]


@pytest.mark.parametrize(
    "content",
    [
        got(""),
        got(CIRCLE),
        got('<shape xmlns:own="urn:shapes" xsi:type="own:Circle" radius="1"/>'),
        # The same prefix has another meaning on the outer element.
        got('<shape xmlns:p="urn:shapes" xsi:type="p:Circle" radius="1"/>', 'xmlns:p="urn:other"'),
        got('<kind xmlns:own="urn:shapes">own:circle</kind>'),
        # Prefixes in values of the schema mean nothing in a message.
        got("<color/><unit/><border/>"),
        got("<color/><unit/><border/>", 'xmlns:tns="urn:other"'),
        got('<color>s:blue</color><border color="s:blue"/>'),
        got('<border s:color="s:red"/>'),
        got('<unit>s:meter</unit><border unit="s:meter"/>'),
        got('<unit xmlns:own="urn:shapes">own:meter</unit><border xmlns:own="urn:shapes" unit="own:meter"/>'),
        got(ICON),
        got(f"<area>{LARGE}.5</area>"),
        got("<built>99999999999-01-01</built>"),
        got("<built>99999999996-02-29</built>"),
        got("<sold>99999999998-01-01</sold>"),
        got("<word>a+b</word>"),
        got("<word>\u0939\u093f\u0928\u094d\u0926\u0940</word>"),
        got("<text>10\u00a0000</text>"),
        got("<mark>_</mark>"),
        # Nothing tells how elements and attributes the WSDL does not declare should look.
        got('<any app:x="1" xmlns:app="urn:app"><app:y/></any>'),
        got('<any xmlns:xlink="http://www.w3.org/1999/xlink" xlink:type="own"/>'),
    ],
    ids=[
        "empty",
        "derived-type",
        "own-prefix",
        "redefined-prefix",
        "qualified-name",
        "default-qualified-name",
        "default-qualified-name-with-a-redefined-prefix",
        "qualified-name-in-place-of-a-default",
        "one-of-two-attributes-with-the-same-local-name",
        "fixed-qualified-name-with-another-prefix",
        "fixed-qualified-name-with-its-own-prefix",
        "attachment",
        "large-decimal",
        "large-year",
        "large-leap-year",
        "large-year-in-its-limits",
        "symbol-in-a-word",
        "combining-mark-in-a-word",
        "no-break-space-outside-of-whitespace",
        "underscore-outside-of-a-word",
        "wildcard",
        "wildcard-with-a-well-known-namespace",
    ],
)
def test_response_that_follows_the_schema(respond, content):
    assert violations(get_shape(), respond(content)) == []


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (got(WIDE), "/Got/shape: attribute radius='wide': invalid value 'wide' for xs:int"),
        (got(CIRCLE + WIDE), "/Got/shape[2]: attribute radius='wide': invalid value 'wide' for xs:int"),
        (
            got(CIRCLE.replace('"1"', '"2147483648"') * 2),
            "/Got/shape[1]: attribute radius='2147483648': value must be -2^31 <= x < 2^31\n- /Got/shape[2]",
        ),
        (
            got('<shape xsi:type="s:Square"/>'),
            "/Got: An element has an unknown `xsi:type`: global component '{urn:shapes}Square' not found",
        ),
        (
            got("", 'xsi:type="s:Square"'),
            "/Got: An element has an unknown `xsi:type`: global component '{urn:shapes}Square' not found",
        ),
        (got('<shape xsi:type="unbound:Circle"/>'), "'unbound:Circle' not found"),
        (got('<shape xsi:type="Circle"/>'), "'Circle' not found"),
        (got('<shape xsi:type=":"/>'), "/Got: "),
        (got("<kind>own:circle</kind>"), "/Got/kind: unmapped prefix 'own' in a QName, got 'own:circle'"),
        (got("<color>tns:red</color>"), "/Got/color: unmapped prefix 'tns' in a QName, got 'tns:red'"),
        (got('<border color="tns:red"/>'), "/Got/border: attribute color='tns:red': unmapped prefix 'tns' in a QName"),
        (got('<border unit="s:foot"/>'), "/Got/border: attribute 'unit' has a fixed value 'tns:meter'"),
        (got("<unit>s:foot</unit>"), "/Got/unit: must have the fixed value 'tns:meter'"),
        (
            got('<unit xmlns:own="urn:other">own:meter</unit>'),
            "/Got/unit: must have the fixed value 'tns:meter'",
        ),
        (got("<area/>"), "/Got/area: invalid value '' for xs:decimal"),
        (got("<shape/>"), "- /Got/shape: type `tns:Shape` is abstract"),
        (
            got('<icon xsi:type="s:Circle"/>'),
            "- /Got/icon: type `tns:Circle` cannot substitute type `xs:base64Binary`",
        ),
        (got("<other/>"), "other"),
        (got('<any plain="1"/>'), "plain"),
        (got("<any><plain/></any>"), "plain"),
        (got("<share>1.5</share>"), "/Got/share: value has to be less than or equal than 1, got 1.5"),
        (got(f"<share>{LARGE}</share>"), "/Got/share: value has to be less than or equal"),
        (got("<sold>2025-12-31</sold>"), "/Got/sold: value has to be greater or equal than 2026-01-01"),
        (got("<built>99999999999-01-01</built><area>wide</area>"), "/Got/area: "),
        (got("<ratio>NaN</ratio>"), "/Got/ratio: `NaN` is outside of every limit"),
        (got("<word>a_b</word>"), "/Got/word: value doesn't match any pattern of ['\\\\w+'], got 'a_b'"),
        (got("<mark>+</mark>"), "/Got/mark: value doesn't match any pattern"),
        (got("<gap>\u00a0</gap>"), "/Got/gap: value doesn't match any pattern"),
        (got(WIDE * 3), "/Got/shape[3]: attribute radius='wide': invalid value 'wide' for xs:int"),
        (got(WIDE * 4), "for xs:int\n- ... and more"),
        (got("<area>1e400</area>"), "/Got/area: "),
    ],
    ids=[
        "attribute",
        "second-item",
        "attribute-out-of-range",
        "unknown-type",
        "unknown-type-of-the-message",
        "unbound-prefix",
        "type-without-a-prefix",
        "malformed-type",
        "undeclared-prefix",
        "undeclared-prefix-in-place-of-a-default",
        "undeclared-prefix-in-an-attribute",
        "another-value-in-place-of-a-fixed-one",
        "another-element-value-in-place-of-a-fixed-one",
        "fixed-name-in-another-namespace",
        "empty-value-without-a-default",
        "abstract-type",
        "unrelated-type",
        "undeclared-element",
        "attribute-outside-of-wildcard",
        "element-outside-of-wildcard",
        "above-its-limit",
        "large-decimal-above-its-limit",
        "date-below-its-limit",
        "violation-after-a-large-year",
        "not-a-number-with-a-limit",
        "underscore-in-a-word",
        "symbol-outside-of-a-word",
        "no-break-space-in-whitespace",
        "all-violations-shown",
        "more-violations-than-shown",
        "decimal-with-an-exponent",
    ],
)
def test_response_that_breaks_the_schema(respond, content, expected):
    (message,) = violations(get_shape(), respond(content))
    assert expected in message
    assert ("... and more" in message) == ("... and more" in expected)


KEYS = """<xs:element name="days">
  <xs:complexType>
    <xs:sequence>
      <xs:element name="day" maxOccurs="3">
        <xs:complexType><xs:attribute name="id" type="xs:int"/><xs:attribute name="on" type="xs:date"/></xs:complexType>
      </xs:element>
    </xs:sequence>
  </xs:complexType>
  <xs:key name="id"><xs:selector xpath="day"/><xs:field xpath="@id"/></xs:key>
  <xs:unique name="on"><xs:selector xpath="day"/><xs:field xpath="@on"/></xs:unique>
</xs:element>"""
WRONG_KEYS = '<days><day id="1" on="2020-01-01"/><day id="1" on="2020-01-02"/><day id="3" on="2020-01-01"/></days>'
KEY_VIOLATIONS = [
    "- /Got/days/day[2]: duplicated value 1 for key `tns:id`",
    "- /Got/days/day[3]: duplicated value 2020-01-01 for key `tns:on`",
]
WORDS = """<xs:element name="words">
  <xs:complexType><xs:sequence><xs:element name="word" type="xs:string" maxOccurs="2"/></xs:sequence></xs:complexType>
  <xs:key name="word"><xs:selector xpath="word"/><xs:field xpath="."/></xs:key>
</xs:element>"""
DEEP = f"Date({'-' * 200_000}1)"
CORNER = '<xs:element name="corner" type="xs:int" minOccurs="{}" maxOccurs="2"/>'


@pytest.mark.parametrize(
    ("declaration", "content", "expected"),
    [
        (
            f'<xs:sequence minOccurs="0">{CORNER.format(2)}</xs:sequence>',
            "<corner>1</corner>",
            [
                "- /Got: The content of element 's:Got' is not complete. The element `corner` occurs 1 times "
                "but the minimum is 2. Tag 'corner' expected."
            ],
        ),
        (
            f'<xs:sequence minOccurs="0"><xs:choice minOccurs="2" maxOccurs="2">{CORNER.format(1)}</xs:choice></xs:sequence>',
            "<corner>1</corner>",
            [
                "- /Got: The content of element 's:Got' is not complete. The `xs:choice` occurs 1 times "
                "but the minimum is 2. Tag 'corner' expected."
            ],
        ),
        (
            f'<xs:sequence minOccurs="0">{CORNER.format(1)}<xs:any minOccurs="2" maxOccurs="2" namespace="##other"/></xs:sequence>',
            '<corner>1</corner><other xmlns="urn:other"/>',
            [
                "- /Got: The content of element 's:Got' is not complete. The `xs:any` occurs 1 times "
                "but the minimum is 2. Tag from '##other' namespace/s expected."
            ],
        ),
        (
            '<xs:element name="when"><xs:simpleType><xs:union memberTypes="xs:int xs:date"/></xs:simpleType></xs:element>',
            "<when>a b</when>",
            ["- /Got/when: invalid value 'a b'"],
        ),
        (
            '<xs:element name="sold"><xs:simpleType><xs:restriction base="xs:date">'
            '<xs:minInclusive value="2020-01-01Z"/></xs:restriction></xs:simpleType></xs:element>',
            "<sold>2019-01-01Z</sold>",
            ["- /Got/sold: value has to be greater or equal than 2020-01-01Z, got 2019-01-01Z"],
        ),
        (
            '<xs:element name="opens"><xs:simpleType><xs:restriction base="xs:time">'
            '<xs:minInclusive value="10:00:00.5"/></xs:restriction></xs:simpleType></xs:element>',
            "<opens>09:00:00</opens>",
            ["- /Got/opens: value has to be greater or equal than 10:00:00.5, got 09:00:00"],
        ),
        (
            '<xs:element name="lasts"><xs:simpleType><xs:restriction base="xs:duration">'
            '<xs:maxInclusive value="P1DT0.5S"/></xs:restriction></xs:simpleType></xs:element>',
            "<lasts>P2D</lasts>",
            ["- /Got/lasts: value has to be less than or equal than P1DT0.5S, got P2D"],
        ),
        (
            '<xs:element name="size"><xs:simpleType><xs:restriction base="xs:string">'
            '<xs:enumeration value="Size(XL)"/></xs:restriction></xs:simpleType></xs:element>',
            "<size>Size(S)</size>",
            ["- /Got/size: value must be one of ['Size(XL)'], got 'Size(S)'"],
        ),
        (
            '<xs:element name="sizes"><xs:simpleType><xs:restriction><xs:simpleType><xs:list itemType="xs:decimal"/>'
            '</xs:simpleType><xs:enumeration value="1.5 2"/></xs:restriction></xs:simpleType></xs:element>',
            "<sizes>1.5</sizes>",
            ["- /Got/sizes: value must be one of [[1.5, 2]]"],
        ),
        (
            '<xs:element name="when"><xs:simpleType><xs:union memberTypes="xs:int xs:date"/></xs:simpleType></xs:element>',
            '<when xsi:type="s:Circle">1</when>',
            [
                "- /Got: type `tns:Circle` cannot substitute an unnamed type",
                "- /Got/when: type `tns:Circle` cannot substitute an unnamed type",
            ],
        ),
        (
            '<xs:element name="corners"><xs:complexType><xs:sequence><xs:element name="corner" type="tns:Circle"/>'
            '</xs:sequence></xs:complexType><xs:key name="id"><xs:selector xpath="corner"/>'
            '<xs:field xpath="@radius"/></xs:key></xs:element>',
            "<corners><corner/></corners>",
            ["- /Got/corners/corner: missing key field '@radius'"],
        ),
        (
            '<xs:element name="corners"><xs:complexType><xs:sequence><xs:element name="corner" type="xs:int" '
            'maxOccurs="2"/></xs:sequence></xs:complexType><xs:key name="id"><xs:selector xpath="."/>'
            '<xs:field xpath="corner"/></xs:key></xs:element>',
            "<corners><corner>1</corner><corner>2</corner></corners>",
            ["- /Got/corners: a key field selects multiple values!"],
        ),
        (
            '<xs:element name="corner"><xs:complexType><xs:attribute name="x" use="required"/></xs:complexType></xs:element>',
            "<corner/>",
            ["- /Got/corner: missing required attribute 'x'"],
        ),
        # A server can send text that looks like a Python object or is too deep to parse.
        (
            WORDS,
            "<words><word>Date(2020, 1, 1)</word><word>Date(2020, 1, 1)</word></words>",
            ["- /Got/words/word[2]: duplicated value 'Date(2020, 1, 1)' for key `tns:word`"],
        ),
        (
            WORDS,
            f"<words><word>{DEEP}</word><word>{DEEP}</word></words>",
            [f"- /Got/words/word[2]: duplicated value ('{DEEP}"[:196] + " ..."],
        ),
        (KEYS, WRONG_KEYS, KEY_VIOLATIONS),
        # An assertion makes the validator read the schema as XSD 1.1.
        (KEYS.replace("</xs:sequence>", '</xs:sequence><xs:assert test="true()"/>'), WRONG_KEYS, KEY_VIOLATIONS),
        (
            '<xs:element name="Get" form="qualified" type="tns:Circle"/><xs:any namespace="##targetNamespace"/>',
            "<s:Get/><s:Get/>",
            [
                "- /Got/Get[1]: element `Get` that matches element `tns:Get` is not consistent with "
                "local declaration element `tns:Get`"
            ],
        ),
    ],
    ids=[
        "too-few-elements",
        "too-few-choices",
        "too-few-of-any-element",
        "union",
        "date-limit",
        "time-limit",
        "duration-limit",
        "limit-with-parentheses",
        "list-limit",
        "unnamed-type",
        "missing-key",
        "ambiguous-key",
        "missing-attribute",
        "value-that-looks-like-an-object",
        "value-too-deep-to-parse",
        "wrong-keys",
        "wrong-keys-xsd-1.1",
        "conflicting-declarations",
    ],
)
def test_violations_are_described_in_plain_words(respond, declaration, content, expected):
    built = '<xs:element name="built" type="xs:date" minOccurs="0"/>'
    (message,) = violations(get_shape(built, declaration), respond(got(content)))
    assert message.splitlines() == ["The response does not match its type in the WSDL:", "", *expected]


def test_schema_embedded_in_a_response(respond):
    data = '<xs:any namespace="##other" minOccurs="0" maxOccurs="9"/>'
    operation = get_shape(data, '<xs:element ref="xs:schema"/><xs:any/>')
    embedded = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:data="urn:data" id="Rows">'
        '<xs:element name="Rows" type="xs:string" data:row="1"/></xs:schema>'
    )
    content = got(f'<any>{embedded}<d:diff xmlns:d="urn:data"><Rows xmlns="">text</Rows></d:diff></any>')
    assert violations(operation, respond(content)) == []


def test_attachment_reference_declared_in_the_wsdl(respond):
    document = SHAPES.replace(
        '<xs:element name="icon" type="xs:base64Binary" minOccurs="0"/>',
        '<xs:element name="icon"><xs:complexType><xs:sequence><xs:element ref="xop:Include"/></xs:sequence>'
        "</xs:complexType></xs:element>",
    ).replace(
        '<wsdl:types><xs:schema targetNamespace="urn:shapes">',
        '<wsdl:types><xs:schema targetNamespace="http://www.w3.org/2004/08/xop/include"><xs:element name="Include">'
        '<xs:complexType><xs:attribute name="href" type="xs:anyURI"/></xs:complexType></xs:element></xs:schema>'
        '<xs:schema targetNamespace="urn:shapes" xmlns:xop="http://www.w3.org/2004/08/xop/include">'
        '<xs:import namespace="http://www.w3.org/2004/08/xop/include"/>',
    )
    operation = schemathesis.soap.from_file(document)["Shapes"]["Get"]
    assert violations(operation, respond(got(ICON))) == []
    assert len(violations(operation, respond(got("<icon/>")))) == 1


def test_deeply_nested_response(respond):
    def nested(depth, item):
        opening, closing = '<inside xsi:type="s:Circle">' * depth, "</inside>" * depth
        return got(f'<shape xsi:type="s:Circle">{opening}{item}{closing}</shape>')

    assert violations(get_shape(), respond(nested(900, ""))) == []
    assert len(violations(get_shape(), respond(nested(50, "<other/>")))) == 1


def test_same_violation_in_different_places_is_one_failure(respond):
    def violation(content):
        (failure,) = failures_of(get_shape(), respond(content), response_schema_conformance)
        return failure

    first = violation(got(CIRCLE + WIDE))
    assert first == violation(got(CIRCLE * 2 + WIDE))
    assert first == violation(envelope(f'<x:Got xmlns:x="urn:shapes" xmlns:s="urn:shapes" {XSI}>{WIDE}</x:Got>'))
    assert first != violation(got("<icon>?</icon>"))


def test_long_violations_are_cut(respond):
    (message,) = violations(get_shape(), respond(got(WIDE.replace("wide", "x" * 5000) * 5)))
    assert message.count("/Got/shape") == 3
    assert len(message) < 1000


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", "The response has nothing in its body, the output message declares `{urn:orders}CancelOrderResponse`"),
        (
            CANCELLED.replace("CancelOrderResponse", "GetOrderResponse"),
            "The response has `{urn:orders}GetOrderResponse` in its body, "
            "the output message declares `{urn:orders}CancelOrderResponse`",
        ),
        (
            CANCELLED * 2,
            "The response has `{urn:orders}CancelOrderResponse`, `{urn:orders}CancelOrderResponse` in its body, "
            "the output message declares `{urn:orders}CancelOrderResponse`",
        ),
    ],
    ids=["empty", "other", "repeated"],
)
def test_response_with_another_body(operation, respond, body, expected):
    assert violations(operation, respond(envelope(body))) == [expected]


OUTPUT = '<wsdl:output><soap:body use="literal"/>'
OUT_PART = '<wsdl:part name="body" element="tns:Got"/>'
HEADER_PART = '<wsdl:part name="session" element="tns:Get"/>'


def test_response_to_an_operation_with_an_empty_output(respond):
    operation = get_shape(OUT_PART, "")
    assert violations(operation, respond(envelope(""))) == []
    assert violations(operation, respond(got(""))) == [
        "The response has `{urn:shapes}Got` in its body, the output message declares nothing"
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (OUTPUT, OUTPUT.replace("literal", "encoded")),
        ('message="tns:Out"', 'message="tns:Missing"'),
        (OUT_PART, OUT_PART + HEADER_PART),
        (OUT_PART, '<wsdl:part name="body" type="tns:Circle"/>'),
        ('<wsdl:output message="tns:Out"/>', ""),
    ],
    ids=["encoded", "undeclared", "several-parts", "type", "one-way"],
)
def test_output_message_that_does_not_say_what_the_body_is(respond, old, new):
    assert violations(get_shape(old, new), respond(envelope("<any/><other/>"))) == []


def test_header_declared_in_the_output_message_is_not_a_part_of_the_body(respond):
    document = SHAPES.replace(OUT_PART, OUT_PART + HEADER_PART).replace(
        OUTPUT, f'{OUTPUT}<soap:header message="tns:Out" part="session" use="literal"/>'
    )
    operation = schemathesis.soap.from_file(document)["Shapes"]["Get"]
    assert violations(operation, respond(got(""))) == []
    assert len(violations(operation, respond(got("<other/>")))) == 1


@pytest.mark.parametrize(
    ("operation_name", "detail"),
    [
        ("CancelOrder", NOT_FOUND),
        ("CancelOrder", "<detail>text</detail>"),
        # Services can have faults the WSDL does not mention.
        ("CancelOrder", TIMEOUT),
        ("GetOrder", TIMEOUT),
    ],
    ids=["declared", "text", "undeclared", "no-declared-faults"],
)
def test_fault_with_a_valid_detail(operation, respond, operation_name, detail):
    operation = operation.schema["Orders"][operation_name]
    assert violations(operation, respond(fault("soap:Client", detail=detail), 500)) == []


def test_fault_with_an_invalid_detail(operation, respond):
    detail = NOT_FOUND.replace("<id>7</id>", "<id>seven</id>")
    (message,) = violations(operation, respond(fault("soap:Client", detail=detail), 500))
    assert "/OrderNotFound/id: " in message


def test_fault_declared_without_its_element(respond):
    document = orders.orders_wsdl("http://127.0.0.1:1/soap").replace(
        '<wsdl:part name="fault" element="tns:OrderNotFound"/>', '<wsdl:part name="fault" type="tns:OrderId"/>'
    )
    operation = schemathesis.soap.from_file(document)["Orders"]["CancelOrder"]
    assert violations(operation, respond(fault("soap:Client", detail=NOT_FOUND), 500)) == []


def calculator(old="", new=""):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap")
    assert old in document
    return schemathesis.soap.from_file(document.replace(old, new))["Calculator"]["Add"]


def answer(content, name="m:AddResponse"):
    return envelope(f'<{name} xmlns:m="urn:calculator" xmlns:xs="{tickets.XSD}" {XSI}>{content}</{name}>')


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (answer("<result>3</result>"), []),
        (answer("<result>3</result>", "m:Add"), ["`{urn:calculator}Add` in its body"]),
        (answer("<result>3</result>", "AddResponse"), ["`AddResponse` in its body"]),
        (answer(""), ["The response lacks the `result` part of the output message"]),
        (answer("<m:result>3</m:result>"), ["The response lacks the `result` part of the output message"]),
        (answer("<result>three</result>"), ["/result: "]),
        (
            answer("<result>3<other/></result>"),
            ["- /result: a simple content element can't have child elements"],
        ),
    ],
    ids=[
        "valid",
        "other-wrapper",
        "wrapper-without-a-namespace",
        "missing",
        "qualified",
        "invalid",
        "elements-in-a-simple-type",
    ],
)
def test_rpc_response(respond, content, expected):
    messages = violations(calculator(), respond(content))
    assert len(messages) == len(expected)
    assert all(text in message for text, message in zip(expected, messages, strict=True))


def test_rpc_response_when_the_binding_gives_no_namespace(respond):
    operation = calculator(' namespace="urn:calculator"/>', "/>")
    for name in ("AddResponse", "m:AddResponse"):
        assert violations(operation, respond(answer("<result>3</result>", name))) == []


def test_rpc_response_with_a_derived_type(respond):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace(
        '<wsdl:part name="result" type="xs:long"/>', '<wsdl:part name="result" type="tns:Pair"/>'
    )
    extended = (
        '<xs:complexType name="Named"><xs:complexContent><xs:extension base="tns:Pair"><xs:sequence>'
        '<xs:element name="name" type="xs:int"/></xs:sequence></xs:extension></xs:complexContent></xs:complexType>'
    )
    unrelated = '<xs:complexType name="Unrelated"><xs:sequence/></xs:complexType>'
    document = document.replace("</xs:schema>", f"{extended}{unrelated}</xs:schema>")
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]

    def validate(content, type_name="Named"):
        return violations(operation, respond(answer(f'<result xsi:type="m:{type_name}">{content}</result>')))

    pair = "<left>1</left><right>2</right>"
    assert validate(f"{pair}<name>3</name>") == []
    (message,) = validate(f"{pair}<name>three</name>")
    assert "/result/name: " in message
    (message,) = validate(pair, "Other")
    assert "Other" in message
    (message,) = validate(pair, "Unrelated")
    assert "- /result: type `tns:Unrelated` cannot substitute type `tns:Pair`" in message


@pytest.mark.parametrize(
    ("declared", "content", "expected"),
    [
        ("xs:int", '<result xsi:type="xs:short">3</result>', None),
        ("xs:int", '<result xsi:type="m:Digit">3</result>', None),
        ("xs:int", '<result xsi:type="m:Digit">30</result>', "got 30"),
        ("xs:int", '<result xsi:type="m:Measure" unit="1">3</result>', None),
        ("xs:int", '<result xsi:type="m:Measure" unit="m">3</result>', "attribute unit='m': "),
        ("xs:int", '<result xsi:type="xs:string">3</result>', "string"),
        ("xs:int", '<result xsi:type="m:Other">3</result>', "'{urn:calculator}Other' not found"),
        ("xs:int", '<result xsi:nil="maybe">3</result>', "- /result: element is not nillable"),
        ("xs:string", '<result xsi:nil="true"/>', "- /result: element is not nillable"),
        (
            "xs:int",
            '<result app:x="1" xmlns:app="urn:app">3</result>',
            "'{urn:app}x' attribute not allowed for element",
        ),
        ("tns:Either", '<result xsi:type="xs:int">3</result>', None),
        ("xs:anyType", '<result xsi:type="xs:int">3</result>', None),
        ("xs:anyType", '<result xsi:type="xs:int">three</result>', "invalid value 'three' for xs:int"),
        ("xs:anyType", '<result xsi:type="m:Digit">3</result>', None),
        ("xs:anyType", '<result xsi:type="m:Pair"><left>1</left><right>2</right></result>', None),
        ("tns:Image", ICON.replace("icon", "result"), None),
        ("xs:int", ICON.replace("icon", "result"), None),
    ],
    ids=[
        "built-in",
        "declared",
        "invalid-for-the-derived-type",
        "with-attributes",
        "with-an-invalid-attribute",
        "not-derived",
        "unknown",
        "malformed-nil",
        "nil",
        "attribute-of-another-namespace",
        "union-member",
        "any-type",
        "invalid-any-type",
        "any-type-declared",
        "any-type-with-elements",
        "attachment",
        "attachment-in-another-type",
    ],
)
def test_rpc_response_with_a_simple_part(respond, declared, content, expected):
    types = """<xs:simpleType name="Digit"><xs:restriction base="xs:int"><xs:maxInclusive value="9"/></xs:restriction>
        </xs:simpleType><xs:complexType name="Measure"><xs:simpleContent><xs:extension base="xs:int">
        <xs:attribute name="unit" type="xs:int"/></xs:extension></xs:simpleContent></xs:complexType>
        <xs:simpleType name="Either"><xs:union memberTypes="xs:int xs:date"/></xs:simpleType>
        <xs:simpleType name="Image"><xs:restriction base="xs:base64Binary"><xs:minLength value="1"/></xs:restriction>
        </xs:simpleType></xs:schema>"""
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace("</xs:schema>", types)
    document = document.replace('name="result" type="xs:long"', f'name="result" type="{declared}"')
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    messages = violations(operation, respond(answer(content)))
    assert len(messages) == (expected is not None)
    assert all(expected in message for message in messages)


ENCODED_TYPES = f"""{tickets.ENCODED_TYPES}{tickets.array_type("Matrix", "xs:int[,]")}
  <xs:complexType name="Urgent"><xs:complexContent><xs:extension base="tns:Ticket"><xs:sequence>
    <xs:element name="due" type="xs:date"/></xs:sequence></xs:extension></xs:complexContent></xs:complexType>
  <xs:complexType name="Report"><xs:sequence><xs:element name="ticket" type="tns:Ticket" minOccurs="0"/>
    <xs:element name="size" type="enc:int" xmlns:enc="{tickets.ENCODING}"/><xs:element name="any" type="xs:anyType"/>
    <xs:element name="level" type="xs:int" default="1"/><xs:element name="matrix" type="tns:Matrix"/>
  </xs:sequence></xs:complexType>"""
ENCODED_PREFIXES = (
    f'xmlns:t="urn:tickets" xmlns:xsd="{tickets.XSD}" xmlns:xsi="{tickets.XSI}" xmlns:enc="{tickets.ENCODING}"'
)


TICKETS = '<xs:element name="tickets" type="tns:Tickets"/>'
TOTAL = '<xs:element name="total" type="xs:int"/>'
REPORT = '<xs:element name="report" type="tns:Report"/>'


def encoded_operation(output, old="", new=""):
    document = tickets.tickets_wsdl(operations={"Get": ("", output)}, types=ENCODED_TYPES, style="rpc", use="encoded")
    assert old in document
    return schemathesis.soap.from_file(document.replace(old, new))["Tickets"]["Get"]


def encoded_answer(content, rest=""):
    return envelope(f"<t:GetResponse {ENCODED_PREFIXES}>{content}</t:GetResponse>{rest}")


@pytest.mark.parametrize(
    ("output", "content"),
    [
        (TICKETS, "<return><item><queue>1</queue></item></return>"),
        (
            TICKETS,
            "<tickets><a><queue> 1 </queue><ticket>T-00000000000a</ticket></a><b><other/><queue>2</queue></b></tickets>",
        ),
        (TICKETS, '<tickets xsi:type="enc:Array" enc:arrayType="t:Ticket[1]" enc:offset="[2]"><item/></tickets>'),
        (TICKETS, '<tickets xsi:type="t:Tickets"><item xsi:nil="1"/><item xsi:nil="true"/></tickets>'),
        (TICKETS, '<tickets xsi:type="xsd:" enc:arrayType=":[1]"><item xsi:type="xsd:"/></tickets>'),
        # A type the WSDL does not declare or one of another kind says nothing about the declared one.
        (TICKETS, '<tickets xsi:type="t:Map"><item><queue>a</queue></item></tickets>'),
        (TICKETS, '<tickets><item xsi:type="enc:Array"><queue>a</queue></item></tickets>'),
        (TICKETS, '<tickets xsi:type="t:Ticket"><item><queue>a</queue></item></tickets>'),
        (TICKETS, '<tickets href="#1"/>'),
        (TICKETS, '<tickets><item><queue href="#1"/></item></tickets>'),
        (TICKETS, ""),
        (TOTAL, '<return xsi:type="enc:string" id="a">5</return>'),
        (TOTAL + TICKETS, "<return>a</return>"),
        (REPORT, '<report><size xsi:type="xsd:int">5</size><any>a<b/></any><level/><matrix><i>a</i></matrix></report>'),
        (REPORT, '<report><size>5</size><any xsi:type="t:Ticket"><queue>a</queue></any></report>'),
    ],
    ids=[
        "return-value-with-another-name",
        "items-with-any-names",
        "array-attributes",
        "nil",
        "broken-type-names",
        "undeclared-array-type",
        "undeclared-item-type",
        "struct-type-of-an-array",
        "reference",
        "nested-reference",
        "no-return-value",
        "simple-type-of-the-encoding",
        "unknown-accessor",
        "other-types",
        "any-type",
    ],
)
def test_encoded_response_that_can_be_valid(respond, output, content):
    assert violations(encoded_operation(output), respond(encoded_answer(content))) == []


WRONG_TOTAL = "<total>five</total>"


@pytest.mark.parametrize(
    ("old", "new", "content"),
    [
        ("", "", encoded_answer('<total href="#1"/>', f'<multiRef id="1">{WRONG_TOTAL}</multiRef>')),
        ("", "", encoded_answer(WRONG_TOTAL, "<multiRef/>")),
        ("", "", envelope("")),
        ('style="rpc"', 'style="document"', encoded_answer(WRONG_TOTAL)),
        ("http://schemas.xmlsoap.org/wsdl/soap/", "http://schemas.xmlsoap.org/wsdl/soap12/", None),
    ],
    ids=["references", "other-values", "empty", "document-style", "soap-1.2"],
)
def test_encoded_response_that_cannot_be_read(respond, old, new, content):
    if content is None:
        content = encoded_answer(WRONG_TOTAL).replace(
            orders.ENVELOPES["1.1"].encode(), orders.ENVELOPES["1.2"].encode()
        )
    assert violations(encoded_operation(TOTAL, old, new), respond(content)) == []


@pytest.mark.parametrize(
    ("output", "content", "expected"),
    [
        (TOTAL, "<return>five</return>", ["- /return: invalid value 'five' for xs:int"]),
        (TOTAL, "<total/>", ["- /total: invalid value '' for xs:int"]),
        (TOTAL.replace("int", "double"), "<total>n/a</total>", ["- /total: invalid value 'n/a' for xs:double"]),
        (TOTAL.replace("int", "NCName"), "<total>a b</total>", ["- /total: invalid value 'a b' for xs:NCName"]),
        (TOTAL.replace("int", "dateTime"), "<total/>", ["- /total: invalid value '' for xs:dateTime"]),
        (
            TOTAL,
            "<total><item>1</item></total>",
            ["- /total: The element has other elements inside, its type allows only text"],
        ),
        (TOTAL + TICKETS, "<tickets/><total>five</total>", ["- /total: invalid value 'five' for xs:int"]),
        (
            TICKETS,
            "<tickets>none</tickets>",
            ["- /tickets: The element has the text `none`, its type allows only elements"],
        ),
        (
            TICKETS,
            '<tickets xsi:type="enc:Array"><item>a</item><item xsi:type="t:Ticket"><queue/></item></tickets>',
            [
                "- /tickets/item[1]: The element has the text `a`, its type allows only elements",
                "- /tickets/item[2]/queue: invalid value '' for xs:int",
            ],
        ),
        (
            TICKETS,
            '<tickets><item xsi:type="t:Urgent"><queue>a</queue><due>soon</due></item></tickets>',
            [
                "- /tickets/item[1]/queue: invalid value 'a' for xs:int",
                "- /tickets/item[1]/due: invalid value 'soon' for xs:date",
            ],
        ),
        (
            REPORT,
            "<report><size>big</size><ticket><queue>1</queue><queue>a</queue></ticket></report>",
            ["- /report/size: invalid value 'big' for xs:int", "- /report/ticket/queue: invalid value 'a' for xs:int"],
        ),
    ],
    ids=[
        "text",
        "empty",
        "number",
        "name",
        "empty-date",
        "elements-in-a-simple-type",
        "several-return-values",
        "text-in-an-array",
        "array-items",
        "derived-type",
        "members",
    ],
)
def test_encoded_response_that_breaks_its_types(respond, output, content, expected):
    (message,) = violations(encoded_operation(output), respond(encoded_answer(content)))
    header, *lines = message.splitlines()
    assert header == "The response does not match its type in the WSDL:"
    assert [line[: len(start)] for line, start in zip(lines[1:], expected, strict=True)] == expected, message


def test_rpc_response_with_a_part_declared_with_element(respond):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace(
        '<wsdl:part name="result" type="xs:long"/>', '<wsdl:part name="result" element="tns:Sum"/>'
    )
    document = document.replace("</xs:schema>", '<xs:element name="Sum" type="xs:long"/></xs:schema>')
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    assert violations(operation, respond(answer("<result><other/></result>"))) == []
    assert len(violations(operation, respond(answer("")))) == 1


def test_response_with_attachments_declared_in_the_wsdl(respond):
    operation = get_shape(
        OUTPUT,
        '<wsdl:output><mime:multipartRelated xmlns:mime="http://schemas.xmlsoap.org/wsdl/mime/">'
        '<mime:part><soap:body use="literal"/></mime:part>'
        '<mime:part><mime:content part="image" type="image/png"/></mime:part></mime:multipartRelated>',
    )
    assert violations(operation, respond(got("<other/>"))) == []


OPENED = '<OpenTicketResponse xmlns="urn:tickets"><total>0</total></OpenTicketResponse>'
# Headers of every request, with or without credentials.
COMMON_HEADERS = {
    "Host",
    "User-Agent",
    "Accept",
    "Accept-Encoding",
    "Connection",
    "Content-Length",
    "Content-Type",
    "Soapaction",
    "X-Schemathesis-Testcaseid",
}
WS_SECURITY = {"auth": {"ws_security": {"username": "alice", "password": "secret"}}}
SESSION_VALUES = {"body.$header.Session.token": "S-1", "body.$header.Session.retries": 1}


class SignedRequest(AuthBase):
    def __call__(self, prepared):
        prepared.headers["X-Signature"] = "abc"
        return prepared


@pytest.fixture
def open_ticket(ctx):
    # Operation of a service that sends `answer()` to every call, and the calls it got: headers with query, and body.
    def open_ticket(answer=lambda: (OPENED, 200), config=None):
        calls = []

        def respond():
            calls.append(({**request.headers, **request.args}, request.get_data()))
            return answer()

        server = ctx.soap.serve(orders.orders_with_response(respond))
        config = schemathesis.Config.from_dict({"base-url": f"{server.base_url}/soap", **(config or {})})
        schema = schemathesis.soap.from_file(tickets.tickets_wsdl_with_session("http://test/soap"), config=config)
        return schema["Tickets"]["OpenTicket"], calls

    return open_ticket


def has_credentials():
    return "Authorization" in request.headers


def assert_repeated_without_credentials(case, calls, **kwargs):
    with pytest.raises(FailureGroup) as exc:
        case.call_and_validate(checks=[ignored_auth], **kwargs)
    (failure,) = exc.value.exceptions
    assert (type(failure), failure.message) == (
        IgnoredAuth,
        "Expected a fault, 401 or 403 without credentials, got a regular response for `Tickets.OpenTicket`",
    )
    assert "# without credentials" in str(exc.value)
    (first_headers, first_body), (headers, body) = calls
    assert (first_headers.keys() - COMMON_HEADERS, first_body) != (set(), body)
    assert headers.keys() - COMMON_HEADERS == set()
    assert headers["Soapaction"] == '"urn:tickets/OpenTicket"'
    assert b"Header" not in body
    return body


@pytest.mark.parametrize(
    ("config", "headers", "kwargs"),
    [
        ({}, {"Authorization": "Bearer x", "X-Api-Key": "k"}, {}),
        ({"headers": {"Authorization": "Bearer x", "X-Api-Key": "k"}}, {}, {"headers": {"Authorization": "Bearer x"}}),
        ({}, {}, {"auth": ("alice", "secret"), "cookies": {"sid": "1"}, "params": {"key": "k"}}),
        ({}, {}, {"auth": SignedRequest()}),
        (WS_SECURITY, {"X-Api-Key": "k"}, {}),
        ({"parameters": {"body.subject": "a"}}, {"Authorization": "Bearer x"}, {}),
    ],
    ids=["case-headers", "call-headers", "call-auth", "call-auth-class", "ws-security", "configured-value"],
)
def test_ignored_auth_repeats_the_call_without_credentials(open_ticket, config, headers, kwargs):
    operation, calls = open_ticket(config=config)
    case = operation.Case(body={"$header": {"Session": {"token": "S-1"}}, "subject": "a"}, headers=headers)
    body = assert_repeated_without_credentials(case, calls, **kwargs)
    assert b">a</subject>" in body
    assert case.body == {"$header": {"Session": {"token": "S-1"}}, "subject": "a"}


def test_ignored_auth_repeats_a_call_without_a_body(open_ticket):
    operation, calls = open_ticket()
    assert_repeated_without_credentials(operation.Case(headers={"Authorization": "Bearer x"}), calls)


@pytest.mark.parametrize("auth", [("alice", "secret"), SignedRequest(), None], ids=["basic", "class", "headers"])
def test_ignored_auth_leaves_out_credentials_of_a_session(open_ticket, auth):
    operation, calls = open_ticket()
    session = requests.Session()
    session.auth = auth
    session.cookies.set("sid", "1")
    session.headers["X-Api-Key"] = "k"
    if auth is None:
        session.headers["Authorization"] = "Bearer x"
    assert_repeated_without_credentials(operation.Case(body={"subject": "a"}), calls, session=session)


def set_http_values(case):
    case.headers["X-Token"] = "T-1"
    case.cookies["sid"] = "T-1"
    case.query["sid"] = "T-1"


def set_soap_header(case):
    case.body["$header"] = {"Session": {"token": "T-1", "retries": 1}}


def set_message_values(case):
    case.body["subject"] = "T-1"


def replace_body(case):
    case.body = {**case.body, "subject": "T-1"}


@pytest.mark.parametrize("set_credentials", [set_http_values, set_soap_header, set_message_values, replace_body])
def test_ignored_auth_leaves_out_what_an_auth_provider_sets(open_ticket, set_credentials):
    operation, calls = open_ticket()

    @operation.schema.auth()
    class Login:
        def get(self, case, context):
            return "T-1"

        def set(self, case, data, context):
            set_credentials(case)

    (case,) = generate_many(operation.as_strategy(), 1)
    assert_repeated_without_credentials(case, calls)
    assert [b"T-1" in body or "T-1" in str(headers) for headers, body in calls] == [
        set_credentials is not set_http_values or "T-1" in str(calls[0][0]),
        False,
    ]


def test_ignored_auth_keeps_the_rest_of_a_message_an_auth_provider_changes(ctx):
    bodies = []

    def respond():
        bodies.append(request.get_data())
        return OPENED, 200

    server = ctx.soap.serve(orders.orders_with_response(respond))
    schema = schemathesis.soap.from_url(server.wsdl_url)

    @schema.auth()
    class Login:
        def get(self, case, context):
            return "T-1"

        def set(self, case, data, context):
            for item in case.body["item"]:
                item["sku"] = data

    (case,) = generate_many(schema["Orders"]["CreateOrder"].as_strategy(), 1)
    with pytest.raises(FailureGroup):
        case.call_and_validate(checks=[ignored_auth])
    with_credentials, without_credentials = bodies
    assert re.sub(b"<item>.*</item>", b"", with_credentials) == without_credentials
    assert b"T-1" not in without_credentials


def test_ignored_auth_leaves_out_a_requests_auth_class_from_a_provider(open_ticket):
    operation, calls = open_ticket()
    operation.schema.auth.set_from_requests(SignedRequest())
    (case,) = generate_many(operation.as_strategy(), 1)
    assert_repeated_without_credentials(case, calls)


@pytest.mark.parametrize(
    ("config", "case_kwargs", "kwargs"),
    [
        ({}, {}, {}),
        # Nothing says that these are credentials.
        ({}, {"headers": {"X-Api-Key": "k"}}, {}),
        ({}, {}, {"cookies": {"sid": "1"}}),
        ({"parameters": SESSION_VALUES}, {"body": {"$header": {"Session": {"token": "S-1"}}, "subject": "a"}}, {}),
        (WS_SECURITY, {}, {"auth": None}),
        # The message itself may have credentials that cannot be told apart from the rest of it.
        ({}, {"headers": {"Authorization": "x"}, "body": b"<Envelope/>"}, {}),
        ({}, {"headers": {"Authorization": "x"}}, {"data": b"<Envelope/>"}),
        ({"parameters": {"body.password": "secret"}}, {"headers": {"Authorization": "x"}}, {}),
    ],
    ids=[
        "no-credentials",
        "another-header",
        "cookie",
        "configured-soap-header",
        "login-left-out-by-the-caller",
        "serialized-body",
        "body-of-the-caller",
        "configured-password",
    ],
)
def test_ignored_auth_does_not_repeat_a_call(open_ticket, config, case_kwargs, kwargs):
    operation, calls = open_ticket(config=config)
    case = operation.Case(**{"body": {"subject": "a"}, **case_kwargs})
    case.call_and_validate(checks=[ignored_auth], **kwargs)
    assert len(calls) == 1


def test_ignored_auth_is_not_checked_when_a_provider_fails_on_another_message(open_ticket):
    operation, calls = open_ticket()

    @operation.schema.auth()
    class Login:
        def get(self, case, context):
            return "T-1"

        def set(self, case, data, context):
            case.headers["X-Token"] = {"a": data}[case.body["subject"]]

    @operation.schema.hook
    def map_body(context, body):
        return {"subject": "a"}

    (case,) = generate_many(operation.as_strategy(), 1)
    case.call_and_validate(checks=[ignored_auth])
    assert len(calls) == 1


FAULT = "<soap:Fault><faultcode>{}</faultcode><faultstring>Refused</faultstring></soap:Fault>"
CLOSED = '<CloseResponse xmlns="urn:tickets"><closed>{}</closed></CloseResponse>'


@pytest.mark.parametrize(
    ("accepted", "answer", "expected"),
    [
        (OPENED, (FAULT.format("soap:Client"), 500), None),
        (OPENED, (FAULT.format("soap:Server"), 500), None),
        (OPENED, (FAULT.format("FailedAuthentication"), 200), None),
        (OPENED, ("Unauthorized", 401), None),
        (OPENED, ("", 403), None),
        (OPENED, ("Bad Request", 400), None),
        # These neither accept nor refuse the call.
        (OPENED, ("Sign in", 200), True),
        (OPENED, ("", 202), True),
        (OPENED, ("Bad Gateway", 502), True),
        (OPENED, ("Busy", 429), True),
        (OPENED, (OPENED, 503), True),
        # A service may report an error in a regular response.
        (OPENED, (OPENED.replace("</total>", "</total><error>Denied</error>"), 200), True),
        (OPENED, (OPENED.replace("0", "5"), 200), True),
        (CLOSED.format("true"), (CLOSED.format("false"), 200), True),
        (CLOSED.format("Done"), (CLOSED.format("Access denied"), 200), True),
    ],
    ids=[
        "client-fault",
        "server-fault",
        "custom-fault",
        "401",
        "403",
        "400",
        "other-page",
        "empty",
        "proxy-error",
        "rate-limit",
        "error-status",
        "error-element",
        "error-number",
        "false",
        "message",
    ],
)
def test_ignored_auth_verdict_on_an_answer_without_credentials(open_ticket, accepted, answer, expected):
    operation, calls = open_ticket(lambda: (accepted, 200) if has_credentials() else answer)
    case = operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"})
    context = schemathesis.CheckContext(
        override=None, auth=None, headers=None, config=ChecksConfig(), transport_kwargs=None
    )
    assert ignored_auth(context, case.call(), case) is expected
    assert len(calls) == 2


@pytest.mark.parametrize(
    "answer",
    [(FAULT.format("soap:Client"), 500), ("Unauthorized", 401), ("Welcome", 200), ("", 202)],
    ids=["fault", "401", "other-page", "empty"],
)
def test_ignored_auth_needs_an_accepted_call(open_ticket, answer):
    operation, calls = open_ticket(lambda: answer)
    operation.Case(body={"subject": "a"}, headers={"Authorization": "x"}).call_and_validate(checks=[ignored_auth])
    assert len(calls) == 1


def test_ignored_auth_follows_the_outcome_a_hook_gives(open_ticket):
    # The response has the same elements for everyone.
    operation, calls = open_ticket(lambda: (OPENED.replace("0", "1" if has_credentials() else "2"), 200))

    @operation.schema.hook
    def classify_call_outcome(context, case, response):
        return CallOutcome.REJECTED if b"<total>2<" in response.content else None

    case = operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"})
    case.call_and_validate(checks=[ignored_auth])
    assert len(calls) == 2


def test_ignored_auth_with_a_connection_dropped_without_credentials(open_ticket):
    def answer():
        if not has_credentials():
            request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)
        return OPENED, 200

    operation, calls = open_ticket(answer)
    case = operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"})
    case.call_and_validate(checks=[ignored_auth])
    assert len(calls) == 2


def test_ignored_auth_with_credentials_from_netrc(open_ticket, monkeypatch, tmp_path):
    path = tmp_path / "netrc"
    path.write_text("machine 127.0.0.1 login alice password secret")
    monkeypatch.setenv("NETRC", str(path))
    operation, calls = open_ticket()
    with pytest.raises(FailureGroup):
        operation.Case(body={"subject": "a"}).call_and_validate(checks=[ignored_auth])
    assert ["Authorization" in headers for headers, _ in calls] == [True, False]


def test_ignored_auth_asks_a_service_that_refuses_once(open_ticket):
    operation, calls = open_ticket(lambda: (OPENED, 200) if has_credentials() else ("", 401))
    for subject in ("a", "b"):
        case = operation.Case(body={"subject": subject}, headers={"Authorization": "Bearer x"})
        case.call_and_validate(checks=[ignored_auth])
    assert ["Authorization" in headers for headers, _ in calls] == [True, False, True]


def test_ignored_auth_asks_a_service_that_accepted_again(open_ticket):
    operation, calls = open_ticket()
    case = operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"})
    for _ in range(2):
        with pytest.raises(FailureGroup):
            case.call_and_validate(checks=[ignored_auth])
    assert ["Authorization" in headers for headers, _ in calls] == [True, False, True, False]


def test_ignored_auth_asks_once_from_several_threads(open_ticket):
    operation, calls = open_ticket(lambda: (OPENED, 200) if has_credentials() else ("", 401))
    both_accepted = threading.Barrier(2, timeout=5)

    @operation.schema.hook
    def classify_call_outcome(context, case, response):
        if response.status_code == 200:
            both_accepted.wait()

    cases = [operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"}) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        for result in [executor.submit(case.call_and_validate, checks=[ignored_auth]) for case in cases]:
            result.result()
    assert ["Authorization" in headers for headers, _ in calls].count(False) == 1


def test_ignored_auth_with_a_fault_that_a_hook_accepts(open_ticket):
    operation, calls = open_ticket(lambda: (FAULT.format("soap:Client"), 500))

    @operation.schema.hook
    def classify_call_outcome(context, case, response):
        return CallOutcome.ACCEPTED

    case = operation.Case(body={"subject": "a"}, headers={"Authorization": "Bearer x"})
    case.call_and_validate(checks=[ignored_auth])
    assert len(calls) == 1
