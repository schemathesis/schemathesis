import pytest

import schemathesis
import schemathesis.soap
from schemathesis.checks import CHECKS, load_all_checks, not_a_server_error
from schemathesis.core.failures import FailureGroup, ServerError
from schemathesis.core.transport import CallOutcome
from schemathesis.soap.checks import MalformedSoapEnvelope
from schemathesis.specs.openapi.checks import response_schema_conformance
from test.apps.catalog.soap import orders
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


def failures_of(operation, response, check):
    try:
        operation.Case(body={}).validate_response(response, checks=[check])
    except FailureGroup as group:
        return list(group.exceptions)
    return []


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
    ],
)
def test_response_is_not_a_server_error(operation, respond, content, status_code):
    assert failures_of(operation, respond(content, status_code), not_a_server_error) == []


@pytest.mark.parametrize(
    ("content", "status_code", "message"),
    [
        (fault("soap:Server", "boom"), 500, "SOAP fault `Server`: boom"),
        (fault("soap:Server", "boom"), 200, "SOAP fault `Server`: boom"),
        (fault("soap:Server.Database", "boom"), 500, "SOAP fault `Server/Database`: boom"),
        (fault("a:InternalServiceFault", "boom", prefixes=DISPATCHER), 500, "SOAP fault `InternalServiceFault`: boom"),
        (b"<html>Bad Gateway</html>", 502, ""),
        (b"", 500, ""),
    ],
    ids=["server", "server-with-success-status", "server-with-subcode", "vendor-code", "no-envelope", "empty"],
)
def test_response_is_a_server_error(operation, respond, content, status_code, message):
    (failure,) = failures_of(operation, respond(content, status_code), not_a_server_error)
    assert (type(failure), failure.status_code, failure.message) == (ServerError, status_code, message)


@pytest.mark.parametrize("code", ["Sender", "DataEncodingUnknown"])
def test_soap_12_rejection_is_not_a_server_error(respond, code):
    assert failures_of(cancel_order("1.2"), respond(fault_12(code), 500), not_a_server_error) == []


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


@pytest.mark.parametrize(
    ("content", "status_code", "expected"),
    [
        *((fault("soap:Client"), status, 400) for status in (200, 400, 404, 500)),
        *((fault("soap:Client"), status, status) for status in (401, 403, 429)),
        (fault("soap:Server"), 200, 500),
        *((fault("app:Custom", prefixes=CUSTOM), status, status) for status in (200, 400, 500)),
        (envelope(CANCELLED), 200, 200),
    ],
)
def test_status_of_a_response(operation, respond, content, status_code, expected):
    assert operation.schema.response_status_code(respond(content, status_code)) == expected


@pytest.mark.parametrize(
    ("content", "status_code", "expected"),
    [
        (fault("soap:Client"), 500, CallOutcome.REJECTED),
        (fault("soap:Server"), 200, CallOutcome.UNINFORMATIVE),
        (fault("app:Custom", prefixes=CUSTOM), 200, CallOutcome.UNINFORMATIVE),
        (envelope(CANCELLED), 200, CallOutcome.ACCEPTED),
        (b"", 503, CallOutcome.UNINFORMATIVE),
    ],
    ids=["client-fault", "server-fault", "custom-fault", "success", "no-envelope"],
)
def test_outcome_of_a_call(operation, respond, content, status_code, expected):
    assert operation.schema.classify_call_outcome(operation.Case(body={}), respond(content, status_code)) == expected


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ([fault("soap:Server", "Database is down"), fault("soap:Server", "Division by zero")], 2),
        ([fault("soap:Server", detail=TIMEOUT), fault("soap:Server", detail=TIMEOUT.replace("Timeout", "Other"))], 2),
        ([fault("soap:Server", "Order 17 failed for 'ab'"), fault("soap:Server", "Order 93 failed for 'xyz'")], 1),
        ([fault("soap:Server", "Order at 0x7f3a2b10"), fault("soap:Server", "Order at 0x7f3a2c99")], 1),
        ([fault("soap:Server", "first", TIMEOUT), fault("soap:Server", "second", TIMEOUT)], 1),
    ],
    ids=["reasons", "details", "echoed-values", "addresses", "same-detail"],
)
def test_server_faults_are_grouped_by_their_cause(operation, respond, contents, expected):
    failures = {
        failure for content in contents for failure in failures_of(operation, respond(content, 500), not_a_server_error)
    }
    assert len(failures) == expected


@pytest.mark.parametrize(
    ("content", "status_code"),
    [
        (envelope(CANCELLED), 200),
        (envelope(CANCELLED).replace(b"<soap:Body>", b"<soap:Header/><soap:Body>"), 200),
        (b"<!-- one -->" + envelope(CANCELLED).replace(b"<soap:Body>", b"<!-- two --><?three?><soap:Body>"), 200),
        (envelope(CANCELLED).replace(b"</soap:Envelope>", b'<x xmlns="urn:app"/></soap:Envelope>'), 200),
        (fault("soap:Client"), 500),
        (fault("soap:Client", detail='<x xmlns="urn:app"/>'), 500),
        # A service of one version refuses a request of another one in its own version.
        (fault_12("VersionMismatch"), 500),
        (b"<html>Bad Gateway</html>", 502),
        (b"Bad Gateway", 502),
        (b"", 503),
    ],
    ids=[
        "output",
        "header",
        "comments",
        "element-after-body",
        "fault",
        "fault-with-another-element",
        "fault-of-another-version",
        "html-error",
        "text-error",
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
