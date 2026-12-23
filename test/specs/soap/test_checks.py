import gc
import weakref

import pytest

import schemathesis
from schemathesis.checks import not_a_server_error
from schemathesis.core.failures import FailureGroup
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.core.transport import CallOutcome
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.soap.checks import MalformedSoapEnvelope, SoapSchemaViolation, UndeclaredSoapFault
from test.apps.catalog.soap import orders

ENVELOPE_11 = "http://schemas.xmlsoap.org/soap/envelope/"
ENVELOPE_12 = "http://www.w3.org/2003/05/soap-envelope"


def envelope(body, namespace=ENVELOPE_11):
    return f'<soap:Envelope xmlns:soap="{namespace}"><soap:Body>{body}</soap:Body></soap:Envelope>'.encode()


def fault(code, reason="failed", detail="", prefixes=""):
    return envelope(
        f"<soap:Fault {prefixes}><faultcode>{code}</faultcode><faultstring>{reason}</faultstring>{detail}</soap:Fault>"
    )


def fault_12(code, subcode=""):
    return envelope(
        f"<soap:Fault><soap:Code><soap:Value>soap:{code}</soap:Value>{subcode}</soap:Code>"
        '<soap:Reason><soap:Text xml:lang="en">failed</soap:Text></soap:Reason></soap:Fault>',
        ENVELOPE_12,
    )


DISPATCHER = 'xmlns:a="http://schemas.microsoft.com/net/2005/12/windowscommunicationfoundation/dispatcher"'
CUSTOMER = (
    '<GetCustomerResponse xmlns="urn:orders"><name>Jane</name><email>jane@example.com</email></GetCustomerResponse>'
)
CANCELLED = '<CancelOrderResponse xmlns="urn:orders"><cancelled>true</cancelled></CancelOrderResponse>'
NOT_FOUND = '<detail><OrderNotFound xmlns="urn:orders"><id>7</id></OrderNotFound></detail>'


@pytest.fixture
def schema():
    return schemathesis.soap.from_file(orders.orders_wsdl("http://127.0.0.1:1/soap"))


@pytest.fixture
def schema_12():
    return schemathesis.soap.from_file(orders.orders_wsdl("http://127.0.0.1:1/soap", version="1.2"))


@pytest.fixture
def server_error(schema, response_factory):
    def check(content, status_code, operation="CancelOrder", target=schema):
        case = target["Orders"][operation].Case(body={})
        response = response_factory.core(content=content, status_code=status_code, content_type="text/xml")
        return case.validate_response(response, checks=[not_a_server_error])

    return check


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
        (fault("app:Custom", prefixes='xmlns:app="urn:app"'), 500),
        (fault("soap:Client", detail=NOT_FOUND), 500),
    ],
    ids=[
        "success",
        "client",
        "client-without-prefix",
        "client-dotted",
        "version-mismatch",
        "must-understand",
        "vendor-rejection",
        "unknown-code",
        "declared-detail",
    ],
)
def test_response_is_not_a_server_error(server_error, content, status_code):
    assert server_error(content, status_code) is None


@pytest.mark.parametrize(
    ("content", "status_code", "message"),
    [
        (fault("soap:Server", "boom"), 500, "SOAP fault `Server`: boom"),
        (fault("soap:Server", "boom"), 200, "SOAP fault `Server`: boom"),
        (fault("a:InternalServiceFault", "boom", prefixes=DISPATCHER), 500, "SOAP fault `InternalServiceFault`: boom"),
        (b"<html>Bad Gateway</html>", 502, "Server error"),
        (b"", 500, "Server error"),
    ],
    ids=["server", "server-with-success-status", "vendor-server", "no-envelope", "empty"],
)
def test_response_is_a_server_error(server_error, content, status_code, message):
    with pytest.raises(FailureGroup) as raised:
        server_error(content, status_code)
    (failure,) = raised.value.exceptions
    assert message in f"{failure.title}: {failure.message}"


@pytest.mark.parametrize("status_code", [200, 500])
def test_expected_server_fault(schema, response_factory, status_code):
    schema.config.update(base_url="http://127.0.0.1:1/soap")
    schema.config.checks.not_a_server_error.expected_statuses = ["2XX", "500"]
    response = response_factory.core(content=fault("soap:Server"), status_code=status_code, content_type="text/xml")
    assert (
        schema["Orders"]["CancelOrder"].Case(body={}).validate_response(response, checks=[not_a_server_error]) is None
    )


@pytest.mark.parametrize(("status_code", "is_expected"), [(503, True), (200, False), (502, False)])
def test_server_fault_with_another_status_than_500(schema, response_factory, status_code, is_expected):
    response = response_factory.core(content=fault("soap:Server"), status_code=status_code, content_type="text/xml")
    assert schema.is_response_status_expected(response, ["2XX", "503"]) is is_expected


@pytest.mark.parametrize(
    ("status_code", "expected"), [(500, 400), (200, 400), (400, 400), (404, 400), (401, 401), (403, 403), (429, 429)]
)
def test_status_of_a_rejected_request(schema, response_factory, status_code, expected):
    response = response_factory.core(content=fault("soap:Client"), status_code=status_code, content_type="text/xml")
    assert schema.response_status_code(response) == expected


@pytest.mark.parametrize("status_code", [200, 400, 500])
def test_status_of_a_fault_that_does_not_say_who_is_at_fault(schema, response_factory, status_code):
    content = fault("app:Custom", prefixes='xmlns:app="urn:app"')
    response = response_factory.core(content=content, status_code=status_code, content_type="text/xml")
    assert schema.response_status_code(response) == status_code


def test_soap_12_fault_codes(server_error, schema_12):
    assert server_error(fault_12("Sender"), 400, target=schema_12) is None
    assert server_error(fault_12("DataEncodingUnknown"), 500, target=schema_12) is None
    with pytest.raises(FailureGroup, match="SOAP fault `Receiver/Timeout`"):
        subcode = '<soap:Subcode><soap:Value xmlns:app="urn:app">app:Timeout</soap:Value></soap:Subcode>'
        server_error(fault_12("Receiver", subcode), 500, target=schema_12)
    with pytest.raises(FailureGroup, match="SOAP fault `Receiver/Timeout`"):
        server_error(fault_12("Receiver", f"<soap:Subcode>{subcode}</soap:Subcode>"), 500, target=schema_12)


def distinct(schema, response_factory, contents):
    failures = set()
    for content in contents:
        case = schema["Orders"]["CancelOrder"].Case(body={})
        response = response_factory.core(content=content, status_code=500, content_type="text/xml")
        try:
            case.validate_response(response, checks=[not_a_server_error])
        except FailureGroup as group:
            failures.update(group.exceptions)
    return len(failures)


def test_distinct_faults_are_distinct_failures(schema, response_factory):
    contents = [
        fault("soap:Server", "Database is down"),
        fault("soap:Server", "Division by zero"),
        fault("soap:Server", detail='<detail><Timeout xmlns="urn:app"/></detail>'),
        fault("soap:Server", detail='<detail><Overflow xmlns="urn:app"/></detail>'),
    ]
    assert distinct(schema, response_factory, contents) == 4


def test_faults_that_differ_in_echoed_values_are_one_failure(schema, response_factory):
    contents = [
        fault("soap:Server", "Order 17 failed for 'ab'"),
        fault("soap:Server", "Order 93 failed for 'xyz'"),
        fault("soap:Server", "first", detail='<detail><Timeout xmlns="urn:app"/></detail>'),
        fault("soap:Server", "second", detail='<detail><Timeout xmlns="urn:app"/></detail>'),
    ]
    assert distinct(schema, response_factory, contents) == 2


@pytest.mark.parametrize(
    ("content", "status_code", "expected"),
    [
        (fault("soap:Client"), 500, CallOutcome.REJECTED),
        (fault("soap:Server"), 500, CallOutcome.UNINFORMATIVE),
        (envelope(CANCELLED), 200, CallOutcome.ACCEPTED),
    ],
    ids=["client-fault", "server-fault", "success"],
)
def test_call_outcome(schema, response_factory, content, status_code, expected):
    case = schema["Orders"]["CancelOrder"].Case(body={})
    response = response_factory.core(content=content, status_code=status_code, content_type="text/xml")
    assert schema.classify_call_outcome(case, response) == expected


@pytest.mark.parametrize(
    ("operation", "content", "status_code"),
    [
        ("GetCustomer", envelope(CUSTOMER), 200),
        ("GetCustomer", envelope(CUSTOMER).replace(b"<soap:Body>", b"<soap:Header/><soap:Body>"), 200),
        ("CancelOrder", fault("soap:Client", detail=NOT_FOUND), 500),
        ("CancelOrder", fault("soap:Client"), 500),
        # A service that declares no faults says nothing about their details.
        ("GetCustomer", fault("soap:Client", detail='<detail><Other xmlns="urn:app"/></detail>'), 500),
        ("GetCustomer", b"<html>Bad Gateway</html>", 502),
        ("GetCustomer", b"", 503),
    ],
    ids=["output", "with-header", "declared-fault", "fault-without-detail", "no-declared-faults", "gateway", "empty"],
)
def test_valid_response(schema, response_factory, operation, content, status_code):
    response = response_factory.core(content=content, status_code=status_code, content_type="text/xml")
    assert schema["Orders"][operation].validate_response(response) is None


@pytest.mark.parametrize(
    ("operation", "content", "status_code", "failure", "message"),
    [
        ("GetCustomer", b"<html>Welcome</html>", 200, MalformedSoapEnvelope, "Envelope"),
        ("GetCustomer", b"not xml", 200, MalformedSoapEnvelope, "XML"),
        ("GetCustomer", b"", 200, MalformedSoapEnvelope, "no body"),
        (
            "GetCustomer",
            b'<!DOCTYPE x [<!ENTITY e "v">]>' + envelope(CUSTOMER.replace("Jane", "&e;")),
            200,
            MalformedSoapEnvelope,
            "forbids",
        ),
        ("GetCustomer", envelope(CUSTOMER + CUSTOMER), 200, MalformedSoapEnvelope, "Body"),
        ("GetCustomer", envelope(CUSTOMER, ENVELOPE_12), 200, MalformedSoapEnvelope, "SOAP 1.2"),
        (
            "GetCustomer",
            envelope(CUSTOMER).replace(b"<soap:Body>", b"<x/><soap:Body>"),
            200,
            MalformedSoapEnvelope,
            "x",
        ),
        (
            "GetCustomer",
            envelope("<soap:Fault><faultcode>soap:Server</faultcode></soap:Fault>"),
            500,
            MalformedSoapEnvelope,
            "faultstring",
        ),
        (
            "GetCustomer",
            envelope("<soap:Fault><soap:faultcode>soap:Server</soap:faultcode></soap:Fault>"),
            500,
            MalformedSoapEnvelope,
            "expected only unqualified faultcode",
        ),
        (
            "GetCustomer",
            envelope("<soap:Fault><soap:Code/></soap:Fault>", ENVELOPE_12),
            500,
            MalformedSoapEnvelope,
            "Code/Value",
        ),
        ("GetCustomer", envelope(CANCELLED), 200, SoapSchemaViolation, "declares `{urn:orders}GetCustomerResponse`"),
        ("GetCustomer", envelope(""), 200, SoapSchemaViolation, "an empty body"),
        ("GetCustomer", envelope(CUSTOMER.replace("<name>Jane</name>", "")), 200, SoapSchemaViolation, "name"),
        ("CancelOrder", envelope(CANCELLED.replace("true", "maybe")), 200, SoapSchemaViolation, "cancelled"),
        (
            "CancelOrder",
            fault("soap:Client", detail='<detail><Other xmlns="urn:app"/></detail>'),
            500,
            UndeclaredSoapFault,
            "`{urn:app}Other`",
        ),
        (
            "CancelOrder",
            fault("soap:Client", detail=NOT_FOUND.replace("<id>7</id>", "<id>seven</id>")),
            500,
            SoapSchemaViolation,
            "OrderNotFound",
        ),
    ],
    ids=[
        "not-an-envelope",
        "not-xml",
        "empty",
        "entity-declaration",
        "two-body-children",
        "other-soap-version",
        "unknown-envelope-child",
        "fault-without-reason",
        "qualified-fault-children",
        "soap-12-fault-without-code",
        "other-element",
        "empty-body",
        "missing-element",
        "invalid-value",
        "undeclared-fault-detail",
        "invalid-fault-detail",
    ],
)
def test_invalid_response(schema, response_factory, operation, content, status_code, failure, message):
    response = response_factory.core(content=content, status_code=status_code, content_type="text/xml")
    with pytest.raises(failure, match=message):
        schema["Orders"][operation].validate_response(response)


SECOND_FAULT = '<wsdl:fault name="Other" message="tns:Other"/>'


@pytest.mark.parametrize(
    "part",
    ['<wsdl:part name="fault" element="tns:NotLoaded"/>', '<wsdl:part name="fault" type="tns:Anything"/>', ""],
    ids=["undeclared-element", "type", "no-parts"],
)
def test_fault_when_the_detail_of_a_declared_one_is_unknown(response_factory, part):
    document = (
        orders.orders_wsdl("http://127.0.0.1:1/soap")
        .replace('message="tns:OrderNotFoundFault"/>', f'message="tns:OrderNotFoundFault"/>{SECOND_FAULT}')
        .replace("<wsdl:portType ", f'<wsdl:message name="Other">{part}</wsdl:message><wsdl:portType ')
    )
    operation = schemathesis.soap.from_file(document)["Orders"]["CancelOrder"]

    def validate(detail):
        response = response_factory.core(
            content=fault("soap:Client", detail=detail), status_code=500, content_type="text/xml"
        )
        return operation.validate_response(response)

    assert validate('<detail><Other xmlns="urn:app"/></detail>') is None
    with pytest.raises(SoapSchemaViolation, match="OrderNotFound"):
        validate(NOT_FOUND.replace("<id>7</id>", "<id>seven</id>"))


MULTIPART = 'multipart/related; type="application/xop+xml"; start="<root>"; boundary=parts; start-info="text/xml"'


def multipart(content):
    # The envelope is not the first part, so it is found by its ID.
    return (
        b"--parts\r\nContent-Type: image/png\r\nContent-ID: <image>\r\n\r\n\x89PNG\r\n--parts\r\n"
        b'Content-Type: application/xop+xml; type="text/xml"\r\nContent-ID: <root>\r\n\r\n'
        + content
        + b"\r\n--parts--\r\n"
    )


def test_multipart_response(schema, response_factory):
    operation = schema["Orders"]["GetCustomer"]

    def respond(content, status_code=200):
        return response_factory.core(content=multipart(content), status_code=status_code, content_type=MULTIPART)

    assert operation.validate_response(respond(envelope(CUSTOMER))) is None
    with pytest.raises(SoapSchemaViolation, match="name"):
        operation.validate_response(respond(envelope(CUSTOMER.replace("<name>Jane</name>", ""))))
    assert schema.response_status_code(respond(fault("soap:Client"), 500)) == 400


def test_response_with_the_encoding_in_its_content_type(schema, response_factory):
    response = response_factory.core(
        content=envelope(CUSTOMER.replace("Jane", "Jos\xe9")).decode().encode("iso-8859-1"),
        content_type="text/xml; charset=ISO-8859-1",
    )
    assert schema["Orders"]["GetCustomer"].validate_response(response) is None


JAPANESE_CUSTOMER = CUSTOMER.replace("Jane", "\u82b1\u5b50")


@pytest.mark.parametrize(
    ("declaration", "content_type"),
    [
        ('<?xml version="1.0" encoding="Shift_JIS"?>', "text/xml"),
        ("", "text/xml; charset=Shift_JIS"),
        ('<?xml version="1.0" encoding="Shift_JIS"?>', "text/xml; charset=Shift_JIS"),
    ],
    ids=["declaration", "header", "both"],
)
def test_response_in_a_multi_byte_encoding(schema, response_factory, declaration, content_type):
    content = (declaration + envelope(JAPANESE_CUSTOMER).decode()).encode("shift_jis")
    response = response_factory.core(content=content, content_type=content_type)
    assert schema["Orders"]["GetCustomer"].validate_response(response) is None


def test_multipart_response_with_a_non_ascii_part_id(schema, response_factory):
    content = multipart(envelope(CUSTOMER)).replace(b"<image>", b"<im\xe9ge>")
    response = response_factory.core(content=content, content_type=MULTIPART)
    assert schema["Orders"]["GetCustomer"].validate_response(response) is None


SHAPES = """<wsdl:definitions name="Shapes" targetNamespace="urn:shapes" xmlns:tns="urn:shapes"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
  <wsdl:types><xs:schema targetNamespace="urn:shapes">
    <xs:complexType name="Shape" abstract="true"/>
    <xs:complexType name="Circle"><xs:complexContent><xs:extension base="tns:Shape">
      <xs:attribute name="radius" type="xs:int"/>
    </xs:extension></xs:complexContent></xs:complexType>
    <xs:element name="Get"><xs:complexType/></xs:element>
    <xs:element name="Got"><xs:complexType><xs:sequence>
      <xs:element name="shape" type="tns:Shape" minOccurs="0" maxOccurs="9"/>
      <xs:element name="kind" type="xs:QName" minOccurs="0"/>
      <xs:element name="icon" type="xs:base64Binary" minOccurs="0"/>
      <xs:element name="area" type="xs:decimal" minOccurs="0"/>
      <xs:element name="scale" type="xs:double" minOccurs="0"/>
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


def got(content, prefixes=""):
    return envelope(f'<s:Got xmlns:s="urn:shapes" {XSI} {prefixes}>{content}</s:Got>')


@pytest.fixture
def get_shape():
    return schemathesis.soap.from_file(SHAPES)["Shapes"]["Get"]


@pytest.mark.parametrize(
    "content",
    [
        got('<shape xsi:type="s:Circle" radius="1"/>'),
        got('<shape xmlns:own="urn:shapes" xsi:type="own:Circle" radius="1"/>'),
        # The same prefix has another meaning on the outer element.
        got('<shape xmlns:p="urn:shapes" xsi:type="p:Circle" radius="1"/>', 'xmlns:p="urn:other"'),
        got('<kind xmlns:own="urn:shapes">own:circle</kind>'),
    ],
    ids=["outer-prefix", "own-prefix", "redefined-prefix", "qualified-name"],
)
def test_response_with_prefixed_values(get_shape, response_factory, content):
    assert get_shape.validate_response(response_factory.core(content=content, content_type="text/xml")) is None


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (got('<shape xsi:type="s:Circle" radius="wide"/>'), "radius"),
        (got('<shape xsi:type="s:Square"/>'), "Square"),
        (got('<shape xsi:type="unbound:Circle"/>'), "Circle"),
        (got("<shape/>"), "abstract"),
    ],
    ids=["invalid-attribute", "unknown-type", "unbound-prefix", "abstract"],
)
def test_response_with_a_wrong_type(get_shape, response_factory, content, message):
    with pytest.raises(SoapSchemaViolation, match=message):
        get_shape.validate_response(response_factory.core(content=content, content_type="text/xml"))


def test_response_with_an_attached_value(get_shape, response_factory):
    include = '<xop:Include xmlns:xop="http://www.w3.org/2004/08/xop/include" href="cid:image"/>'
    response = response_factory.core(content=multipart(got(f"<icon>{include}</icon>")), content_type=MULTIPART)
    assert get_shape.validate_response(response) is None


def test_same_violation_in_different_items_is_one_failure(get_shape, response_factory):
    circle, broken = '<shape xsi:type="s:Circle"/>', '<shape xsi:type="s:Circle" radius="x"/>'

    def violation(content):
        with pytest.raises(SoapSchemaViolation) as caught:
            get_shape.validate_response(response_factory.core(content=content, content_type="text/xml"))
        return caught.value

    first = violation(got(circle + broken))
    assert "- /Got/shape[2]: attribute radius" in first.message
    assert first == violation(got(circle * 2 + broken))
    assert first == violation(envelope(f'<x:Got xmlns:x="urn:shapes" xmlns:s="urn:shapes" {XSI}>{broken}</x:Got>'))


@pytest.mark.parametrize(
    ("element", "text", "expected"),
    [
        ("area", "2.50", 2.5),
        ("area", "12345678901234567890", 12345678901234567890),
        ("scale", "1e3", 1000.0),
        ("scale", "INF", "INF"),
    ],
)
def test_returned_number_keeps_its_value(get_shape, response_factory, element, text, expected):
    response = response_factory.core(content=got(f"<{element}>{text}</{element}>"), content_type="text/xml")
    output = StepOutput(response=response, case=get_shape.Case(body={}))
    assert get_shape.schema.resolve_link_value(element, output, None) == expected


@pytest.mark.parametrize("charset", ["unknown", "ascii"])
def test_response_that_its_declared_encoding_cannot_read(schema, response_factory, charset):
    response = response_factory.core(content=b"<a>\xe9</a>", content_type=f"text/xml; charset={charset}")
    with pytest.raises(MalformedSoapEnvelope, match="not well-formed"):
        schema["Orders"]["GetCustomer"].validate_response(response)


@pytest.mark.parametrize("encoding", ["unknown", "hex", "shift_jis"])
def test_response_with_an_encoding_that_cannot_be_read(schema, response_factory, encoding):
    content = f'<?xml version="1.0" encoding="{encoding}"?>'.encode() + b"<a>\xfd\xff</a>"
    with pytest.raises(MalformedSoapEnvelope, match="not well-formed"):
        schema["Orders"]["GetCustomer"].validate_response(
            response_factory.core(content=content, content_type="text/xml")
        )


def test_malformed_envelopes_with_the_same_problem_are_one_failure(schema, response_factory):
    failures = []
    for content in (b"first", b"second, longer", envelope(CUSTOMER * 2)):
        with pytest.raises(MalformedSoapEnvelope) as caught:
            schema["Orders"]["GetCustomer"].validate_response(
                response_factory.core(content=content, content_type="text/xml")
            )
        failures.append(caught.value)
    assert failures[0] == failures[1] != failures[2]


def test_repeated_malformed_envelopes_do_not_keep_responses_in_memory(schema, response_factory):
    operation = schema["Orders"]["GetCustomer"]
    requests = []
    for _ in range(3):
        response = response_factory.core(content=b"<html/>", content_type="text/xml")
        requests.append(weakref.ref(response.request))
        with pytest.raises(MalformedSoapEnvelope):
            operation.validate_response(response)
        del response
    gc.collect()
    assert [reference() for reference in requests] == [None, None, None]


def test_faults_with_memory_addresses_are_one_failure(schema, response_factory):
    operation = schema["Orders"]["GetCustomer"]
    failures = [
        operation.schema.server_error(
            operation.Case(body={"code": "AB123"}),
            response_factory.core(
                content=fault("soap:Server", f"Order object at {address}"), content_type="text/xml", status_code=500
            ),
        )
        for address in ("0x7f3a2b10", "0x7f3a2c99")
    ]
    assert failures[0] == failures[1]


def test_long_list_of_violations_is_cut(get_shape, response_factory):
    content = got('<shape xsi:type="s:Circle" radius="x"/>' * 5)
    with pytest.raises(SoapSchemaViolation) as caught:
        get_shape.validate_response(response_factory.core(content=content, content_type="text/xml"))
    assert caught.value.message.count("attribute radius") == 3


OUT_PART = '<wsdl:part name="body" element="tns:Got"/>'
SECOND_OUT_PART = '<wsdl:part name="second" element="tns:Got"/>'
LITERAL_OUTPUT = '<wsdl:output><soap:body use="literal"/>'


@pytest.mark.parametrize(
    ("old", "new", "content"),
    [
        (LITERAL_OUTPUT, LITERAL_OUTPUT.replace("literal", "encoded"), envelope("<any/><other/>")),
        ('message="tns:Out"', 'message="tns:Missing"', envelope("<any/>")),
        (OUT_PART, "", envelope("")),
        (OUT_PART, OUT_PART + SECOND_OUT_PART, envelope("<any/><other/>")),
        ('<wsdl:output message="tns:Out"/>', "", envelope("<any/>")),
        ('<wsdl:output message="tns:Out"/>', "", b""),
    ],
    ids=["encoded", "undeclared", "empty", "several-parts", "one-way", "one-way-without-a-body"],
)
def test_response_without_a_checked_message(response_factory, old, new, content):
    assert old in SHAPES
    operation = schemathesis.soap.from_file(SHAPES.replace(old, new))["Shapes"]["Get"]
    response = response_factory.core(content=content, content_type="text/xml")
    assert operation.validate_response(response) is None
    output = StepOutput(response=response, case=operation.Case(body={}))
    assert operation.schema.resolve_link_value("area", output, None) is UNRESOLVABLE


def test_response_to_an_operation_with_an_empty_output(response_factory):
    operation = schemathesis.soap.from_file(SHAPES.replace(OUT_PART, ""))["Shapes"]["Get"]
    with pytest.raises(SoapSchemaViolation, match="the output message declares an empty one"):
        operation.validate_response(response_factory.core(content=got(""), content_type="text/xml"))


@pytest.mark.parametrize(
    ("element", "content"),
    [
        ("area", fault("soap:Client")),
        ("area", b"not xml"),
        ("area", got("")),
        ("area", got("<area>wide</area>")),
        ("shape", got('<shape xsi:type="s:Circle"/>')),
        ("unknown", got("<unknown>1</unknown>")),
    ],
    ids=["fault", "malformed", "absent", "invalid", "without-text", "undeclared"],
)
def test_response_without_a_value_to_pass_on(get_shape, response_factory, element, content):
    output = StepOutput(
        response=response_factory.core(content=content, content_type="text/xml"), case=get_shape.Case(body={})
    )
    assert get_shape.schema.resolve_link_value(element, output, None) is UNRESOLVABLE


# A ticket next to the one it follows up on, which has the same type.
LINKED_TICKETS_XSD = orders.TICKETS_XSD.replace(
    orders.TICKET_ELEMENT,
    '<xs:element name="previous" type="tns:Ticket" minOccurs="0"/><xs:element name="opened" type="tns:Ticket"/>',
    1,
).replace(
    "</xs:schema>",
    '<xs:complexType name="Ticket"><xs:sequence><xs:element name="previous" type="tns:Ticket" minOccurs="0"/>'
    f"{orders.TICKET_ELEMENT}</xs:sequence></xs:complexType></xs:schema>",
)


def test_link_from_a_response_type_that_contains_itself(response_factory):
    schema = schemathesis.soap.from_file(orders.tickets_wsdl("http://127.0.0.1:1/soap", LINKED_TICKETS_XSD))
    assert schema.apply_stateful_inference(None).inferred == 1
    first, second, third = ("T-000000000001", "T-000000000002", "T-000000000003")
    content = envelope(
        '<OpenTicketResponse xmlns="urn:tickets">'
        f"<previous><previous><ticket>{first}</ticket></previous><ticket>{second}</ticket></previous>"
        f"<opened><ticket>{third}</ticket></opened></OpenTicketResponse>"
    )
    operation = schema["Tickets"]["OpenTicket"]
    response = response_factory.core(content=content, content_type="text/xml")
    assert operation.validate_response(response) is None
    output = StepOutput(response=response, case=operation.Case(body={}))
    assert schema.resolve_link_value("previous/ticket", output, None) == second


def test_rpc_response_without_a_namespace(response_factory):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace(' namespace="urn:calculator"/>', "/>")
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    content = envelope("<AddResponse><result>3</result></AddResponse>")
    assert operation.validate_response(response_factory.core(content=content, content_type="text/xml")) is None


def test_rpc_response_with_a_part_declared_with_element(response_factory):
    document = orders.calculator_wsdl("http://127.0.0.1:1/soap").replace(
        '<wsdl:part name="result" type="xs:long"/>',
        '<wsdl:part name="result" element="tns:Sum"/><wsdl:part name="rest" type="xs:int"/>',
    )
    document = document.replace("</xs:schema>", '<xs:element name="Sum" type="xs:long"/></xs:schema>')
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]

    def validate(rest):
        body = f'<m:AddResponse xmlns:m="urn:calculator"><result><m:Sum>3</m:Sum></result><rest>{rest}</rest></m:AddResponse>'
        return operation.validate_response(response_factory.core(content=envelope(body), content_type="text/xml"))

    assert validate("1") is None
    with pytest.raises(SoapSchemaViolation, match="rest"):
        validate("none")


def test_rpc_literal_response(response_factory):
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://127.0.0.1:1/soap"))
    operation = schema["Calculator"]["Add"]

    def validate(body):
        response = response_factory.core(content=envelope(body), status_code=200, content_type="text/xml")
        return operation.validate_response(response)

    assert validate('<m:AddResponse xmlns:m="urn:calculator"><result>3</result></m:AddResponse>') is None
    with pytest.raises(SoapSchemaViolation, match="lacks the `result` part"):
        validate('<m:AddResponse xmlns:m="urn:calculator"/>')
    with pytest.raises(SoapSchemaViolation, match="result"):
        validate('<m:AddResponse xmlns:m="urn:calculator"><result>three</result></m:AddResponse>')
    with pytest.raises(SoapSchemaViolation, match="AddResponse"):
        validate('<m:Add xmlns:m="urn:calculator"><result>3</result></m:Add>')
