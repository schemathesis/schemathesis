import itertools
import json
import re
import socket
from collections import Counter
from decimal import Decimal
from xml.etree import ElementTree

import pytest
import requests
import xmlschema
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from flask import Flask, Response, request
from hypothesis import HealthCheck, Phase, given, seed, settings
from hypothesis.errors import Unsatisfiable

import schemathesis
import schemathesis.soap
from schemathesis.core import NOT_SET
from schemathesis.core.control import SkipTest
from schemathesis.core.errors import IncorrectUsage, InvalidSchema, SerializationError
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from test.apps.catalog.soap import tickets
from test.apps.catalog.soap.orders import (
    BASE64_BINARY,
    BINDINGS,
    ENVELOPES,
    PASSWORD_TYPES,
    WSSE,
    WSU,
    RequiredLogin,
    calculator,
    calculator_wsdl,
    password_digest,
    two_port_calculator_wsdl,
)
from test.apps.runtime import SoapApp
from test.fixtures.app_runner import accept_connections
from test.utils import run_given

ADDRESS = "http://127.0.0.1:1/soap"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


def wsdl_with(types, version="1.1"):
    return f"""<wsdl:definitions name="Probe" targetNamespace="urn:probe" xmlns:tns="urn:probe"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="{BINDINGS[version]}">
  <wsdl:types><xs:schema targetNamespace="urn:probe" elementFormDefault="qualified">{types}</xs:schema></wsdl:types>
  <wsdl:message name="In"><wsdl:part name="parameters" element="tns:Request"/></wsdl:message>
  <wsdl:portType name="ProbePort"><wsdl:operation name="Call"><wsdl:input message="tns:In"/></wsdl:operation></wsdl:portType>
  <wsdl:binding name="ProbeBinding" type="tns:ProbePort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="Call"><soap:operation soapAction="urn:probe/Call"/>
      <wsdl:input><soap:body use="literal"/></wsdl:input></wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="Probe">
    <wsdl:port name="ProbePort" binding="tns:ProbeBinding"><soap:address location="{ADDRESS}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def request_with(content, types=""):
    return f'{types}<xs:element name="Request"><xs:complexType>{content}</xs:complexType></xs:element>'


def sequence(*elements):
    return f"<xs:sequence>{''.join(elements)}</xs:sequence>"


def simple_content(name, derivation, base, content=""):
    return (
        f'<xs:complexType name="{name}"><xs:simpleContent><xs:{derivation} base="{base}">{content}</xs:{derivation}>'
        "</xs:simpleContent></xs:complexType>"
    )


def restriction(base, *facets):
    content = "".join(f'<xs:{name} value="{value}"/>' for name, value in facets)
    return f'<xs:restriction base="{base}">{content}</xs:restriction>'


def simple_type(name, content):
    return f'<xs:simpleType name="{name}">{content}</xs:simpleType>'


def request_with_value(content, types=""):
    return request_with(sequence(VALUE.format(content)), types)


def load_operation(types, version="1.1"):
    return schemathesis.soap.from_file(wsdl_with(types, version))["Probe"]["Call"]


def sent_payload(case, version="1.1"):
    envelope = ElementTree.fromstring(case.as_transport_kwargs()["data"])
    assert envelope.tag == f"{{{ENVELOPES[version]}}}Envelope"
    (body,) = envelope
    assert body.tag == f"{{{ENVELOPES[version]}}}Body"
    (payload,) = body
    return payload


def valid_payloads(operation, count=10):
    declaration = operation.definition.raw.input.parts[0].element
    payloads = []
    for case in generate_many(operation.as_strategy(), count):
        payload = sent_payload(case)
        # The parsed payload does not keep the prefixes that names of types use.
        document = xmlschema.XMLResource(case.as_transport_kwargs()["data"].decode())
        # Only the whole schema tells whether references have targets.
        errors = declaration.schema.iter_errors(payload, namespaces=document.get_namespaces(root_only=False))
        assert [str(error.reason) for error in errors] == [], ElementTree.tostring(payload)
        payloads.append(payload)
    assert payloads
    return payloads


def assert_answers(operation):
    for case in generate_many(operation.as_strategy(), 10):
        response = case.call()
        assert response.status_code == 200, response.text
        pair = case.body["pair"]
        expected = (pair["left"] + pair["right"]) * case.body["scale"]
        assert f"<result>{expected}</result>" in response.text


@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_generated_requests_are_accepted_by_a_service(ctx, version):
    server = ctx.soap.serve(calculator(version))
    assert_answers(schemathesis.soap.from_url(server.wsdl_url)["Calculator"]["Add"])


@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_generated_requests_are_accepted_by_an_application(version):
    schema = schemathesis.soap.from_wsgi("/soap?wsdl", calculator(version).server)
    assert_answers(schema["Calculator"]["Add"])


def test_application_at_an_address_without_a_path():
    app = Flask("root")
    received = []

    @app.route("/", methods=["GET", "POST"])
    def service():
        received.append(request.method)
        return Response(calculator_wsdl("http://localhost"), content_type="text/xml")

    operation = schemathesis.soap.from_wsgi("/?wsdl", app)["Calculator"]["Add"]
    assert operation.Case(body={"scale": 1}).call().status_code == 200
    assert received == ["GET", "POST"]


@pytest.mark.parametrize(
    ("version", "action", "expected"),
    [
        ("1.1", "urn:probe/Call", {"SOAPAction": '"urn:probe/Call"', "Content-Type": "text/xml; charset=utf-8"}),
        ("1.1", "", {"SOAPAction": '""', "Content-Type": "text/xml; charset=utf-8"}),
        ("1.1", "urn:\xe9t\xe9", {"SOAPAction": '"urn:\xe9t\xe9"', "Content-Type": "text/xml; charset=utf-8"}),
        (
            "1.1",
            "urn:\u8ba1?a=%20",
            {"SOAPAction": '"urn:%E8%AE%A1?a=%20"', "Content-Type": "text/xml; charset=utf-8"},
        ),
        ("1.2", "", {"Content-Type": "application/soap+xml; charset=utf-8"}),
        ("1.2", "urn:\u8ba1", {"Content-Type": 'application/soap+xml; charset=utf-8; action="urn:%E8%AE%A1"'}),
    ],
    ids=["plain", "empty", "latin-1", "non-latin-1", "empty-in-soap-1.2", "non-latin-1-in-soap-1.2"],
)
def test_action_is_sent_in_the_header_of_the_soap_version(version, action, expected):
    document = wsdl_with('<xs:element name="Request" type="xs:int"/>', version).replace("urn:probe/Call", action)
    case = schemathesis.soap.from_file(document)["Probe"]["Call"].Case(body=1)
    assert sent_payload(case, version).text == "1"
    headers = case.as_transport_kwargs()["headers"]
    assert {name: value for name, value in headers.items() if name in ("SOAPAction", "Content-Type")} == expected


BUILTIN_TYPES = [
    *("string", "normalizedString", "token", "language", "NMTOKEN", "Name", "NCName", "QName", "ID", "anyURI"),
    *("boolean", "decimal", "float", "double", "integer", "long", "int", "short", "byte", "unsignedLong"),
    *("unsignedInt", "unsignedShort", "unsignedByte", "nonNegativeInteger", "positiveInteger", "nonPositiveInteger"),
    *("negativeInteger", "dateTime", "date", "time", "duration", "gYear", "gYearMonth", "gMonth", "gMonthDay", "gDay"),
    *("base64Binary", "hexBinary", "anySimpleType", "anyType"),
    *("dateTimeStamp", "dayTimeDuration", "yearMonthDuration", "anyAtomicType"),
]


def test_schema_without_a_namespace():
    document = wsdl_with(request_with(SHAPE, POINT + CIRCLE))
    document = document.replace('<xs:schema targetNamespace="urn:probe"', "<xs:schema")
    document = document.replace('"tns:Request"', '"Request"').replace('"tns:Shape"', '"Shape"')
    payloads = valid_payloads(schemathesis.soap.from_file(document)["Probe"]["Call"], 30)
    assert {(payload.tag, payload[0].get(XSI_TYPE)) for payload in payloads} == {
        ("Request", None),
        ("Request", "Circle"),
    }


@pytest.mark.parametrize("name", BUILTIN_TYPES)
def test_generated_values_are_valid_for_a_built_in_type(name):
    valid_payloads(load_operation(request_with(sequence(f'<xs:element name="value" type="xs:{name}"/>'))))


VALUE = '<xs:element name="value"><xs:simpleType>{}</xs:simpleType></xs:element>'
NOT_FINITE = {"INF", "-INF", "NaN"}
# More than a 64-bit float can hold.
LARGE = "9" * 320


@pytest.mark.parametrize(
    ("content", "pattern", "expected"),
    [
        ('<xs:restriction base="xs:double"/>', "-?INF|NaN", NOT_FINITE),
        ('<xs:restriction base="xs:float"/>', "-?INF|NaN", NOT_FINITE),
        (restriction("xs:double", ("minInclusive", 0)), "-?INF|NaN", {"INF"}),
        ('<xs:list itemType="xs:double"/>', "-?INF|NaN", NOT_FINITE),
        ('<xs:restriction base="xs:dateTime"/>', r"T24:00:00|\+14:00", {"T24:00:00", "+14:00"}),
        ('<xs:restriction base="xs:time"/>', r"\b24:00:00|\+14:00", {"24:00:00", "+14:00"}),
        ('<xs:restriction base="xs:date"/>', r"\+14:00", {"+14:00"}),
    ],
    ids=["double", "float", "limited-double", "list", "dateTime", "time", "date"],
)
def test_rare_forms_of_values_are_sent_in_few_messages(content, pattern, expected):
    elements = [VALUE.format(content).replace('"value"', f'"value{index}"') for index in range(5)]
    operation = load_operation(request_with(sequence(*elements)))
    # Rare forms need many messages to show up.
    messages = [" ".join(element.text or "" for element in payload) for payload in valid_payloads(operation, 300)]
    found = [set(re.findall(pattern, message, re.MULTILINE)) for message in messages]
    assert set().union(*found) == expected
    assert sum(map(bool, found)) < 90


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            restriction("xs:string", ("enumeration", "a ]]&gt; &amp;lt; &lt;b&gt; &quot;")),
            {
                "a ]]&gt; &amp;lt; &lt;b&gt; &quot;",
                '<![CDATA[a ]]]]><![CDATA[> &lt; <b> "]]>',
                'a ]]&gt; &amp;l<![CDATA[t; <b> "]]>',
                "a ]]&gt; &amp;l<!-- -->t; &lt;b&gt; &quot;",
                "".join(f"&#{ord(character)};" for character in 'a ]]> &lt; <b> "'),
            },
        ),
        (
            restriction("xs:string", ("enumeration", "a&#13;b")),
            {"a&#13;b", "a<!-- -->&#13;b", "&#97;&#13;&#98;"},
        ),
        (restriction("xs:int", ("enumeration", "7")), {"7", "<![CDATA[7]]>", "<!-- -->7", "&#55;"}),
        (restriction("xs:string", ("enumeration", "")), {""}),
    ],
    ids=["markup", "carriage-return", "number", "empty"],
)
def test_same_message_is_written_in_another_form_in_few_cases(content, expected):
    operation = load_operation(request_with(sequence(VALUE.format(content))))
    # Rare forms need many messages to show up.
    cases = generate_many(operation.as_strategy(), 300)
    forms = Counter()
    for case in cases:
        (value,) = sent_payload(case)
        assert value.text == (str(case.body["value"]) or None)
        forms[re.search(r"<value>(.*)</value>", case.as_transport_kwargs()["data"].decode(), re.DOTALL)[1]] += 1
    assert forms.keys() == expected
    assert len(cases) - forms.most_common(1)[0][1] < 90


def test_rare_forms_do_not_empty_other_messages():
    names = ("a", "b", "c")
    operation = load_operation(
        request_with(sequence(*[f'<xs:element name="{n}" type="xs:date" minOccurs="0"/>' for n in names]))
    )
    # The share of empty messages varies between short runs.
    cases = generate_many(operation.as_strategy(), 300)
    assert sum(not case.body for case in cases) < 60


def complex_type(name, *elements):
    return f'<xs:complexType name="{name}">{sequence(*elements)}</xs:complexType>'


NUMBER = '<xs:element name="x" type="xs:int"/>'


def choice(*particles, **occurs):
    attributes = "".join(f' {name}="{value}"' for name, value in occurs.items())
    return f"<xs:choice{attributes}>{''.join(particles)}</xs:choice>"


def numbers(*names):
    return "".join(f'<xs:element name="{name}" type="xs:int"/>' for name in names)


ABSTRACT = '<xs:complexType name="Shape" abstract="true"/>'
POSITION = simple_type("Position", '<xs:union memberTypes="xs:int xs:IDREF"/>')
EITHER = simple_type("Either", '<xs:union memberTypes="xs:int xs:boolean"/>')
ELEMENT_OF_AN_ABSTRACT_TYPE = '<xs:element name="shape" type="tns:Shape"/>'
OPTIONAL_NUMBER = '<xs:element name="x" type="xs:int" minOccurs="0"/>'
DATE = '<xs:element name="y" type="xs:date"/>'
# Both types have an anonymous one inside, declared by elements of the same name.
NAMESAKES = "".join(
    complex_type(name, f'<xs:element name="value"><xs:complexType>{sequence(inner)}</xs:complexType></xs:element>')
    for name, inner in (("Left", NUMBER), ("Right", DATE))
)


@pytest.mark.parametrize(
    "types",
    [
        request_with(
            sequence('<xs:element name="value" type="tns:Price"/>'),
            simple_content("Money", "extension", "xs:decimal", '<xs:attribute name="currency"/>')
            + simple_content("Price", "restriction", "tns:Money"),
        ),
        request_with(
            sequence(
                '<xs:element name="value" fixed="x"><xs:complexType><xs:simpleContent><xs:extension base="xs:string">'
                '<xs:attribute name="unit"/></xs:extension></xs:simpleContent></xs:complexType></xs:element>'
            )
        ),
        request_with(
            sequence(
                '<xs:element name="amount" type="tns:Amount" fixed="1.50"/>',
                '<xs:element name="flag" type="tns:Flag" fixed="1"/>',
                '<xs:element name="sizes" type="tns:Sizes" fixed="1  02"/>',
                '<xs:element name="label" type="tns:Label" fixed=" a "/>',
                '<xs:element name="other" type="tns:Label"/>',
                '<xs:element name="codes" type="tns:Codes" fixed="1 2"/>',
                '<xs:element name="position" type="tns:Position" fixed="5"/>',
                '<xs:element name="any" type="xs:anyType" fixed="a"/>',
            ),
            simple_type("Digits", restriction("xs:decimal", ("fractionDigits", 2)))
            + simple_type("Numbers", '<xs:list itemType="xs:int"/>')
            + simple_content("Amount", "extension", "tns:Digits", '<xs:attribute name="unit" use="required"/>')
            + simple_content("Flag", "extension", "xs:boolean")
            + simple_content("Sizes", "extension", "tns:Numbers")
            + simple_content("Label", "extension", "xs:token")
            + simple_type("Codes", '<xs:union memberTypes="tns:Numbers xs:NMTOKENS"/>')
            + POSITION,
        ),
        request_with(sequence('<xs:element name="value" type="xs:int" fixed="007"/>')),
        request_with(
            sequence(
                '<xs:element name="value" nillable="true"><xs:complexType><xs:sequence/>'
                '<xs:attribute name="unit" type="xs:int" use="required"/></xs:complexType></xs:element>'
            )
        ),
        request_with(
            '<xs:attribute ref="xml:base" use="required"/><xs:attribute ref="tns:unit" use="required"/>'
            '<xs:attribute name="kind" fixed="a" use="required"/><xs:attribute name="old" use="prohibited"/>'
            "<xs:anyAttribute/>",
            '<xs:import namespace="http://www.w3.org/XML/1998/namespace"/><xs:attribute name="unit" type="xs:string"/>',
        ),
        request_with(
            f'<xs:complexContent><xs:extension base="tns:Base">{sequence(DATE)}</xs:extension></xs:complexContent>',
            complex_type("Base", NUMBER),
        ),
        request_with(f"<xs:all>{NUMBER}{DATE}</xs:all>"),
        request_with(
            sequence('<xs:element name="value" type="tns:Point" form="unqualified"/>'), complex_type("Point", NUMBER)
        ),
        request_with(sequence(NUMBER, DATE, NUMBER)),
        request_with(
            sequence('<xs:element name="left" type="tns:Left"/><xs:element name="right" type="tns:Right"/>'),
            NAMESAKES,
        ),
        request_with(
            sequence('<xs:element name="value" type="tns:Gr\u00f6\u00dfe"/>'),
            complex_type("Gr\u00f6\u00dfe", NUMBER.replace('"x"', '"h\u00f6he"')),
        ),
        request_with(
            sequence('<xs:element name="value" type="tns:Alias"/>'),
            '<xs:simpleType name="Alias"><xs:restriction base="xs:string"><xs:whiteSpace value="collapse"/>'
            "</xs:restriction></xs:simpleType>",
        ),
        # `Item` refers to `Group`, which cannot be generated itself.
        request_with(
            sequence(
                '<xs:element name="group" type="tns:Group" minOccurs="0"/><xs:element name="item" type="tns:Item"/>'
            ),
            ABSTRACT
            + complex_type(
                "Group", '<xs:element name="item" type="tns:Item"/><xs:element name="shape" type="tns:Shape"/>'
            )
            + complex_type("Item", '<xs:element name="group" type="tns:Group" minOccurs="0"/>', NUMBER),
        ),
        request_with(
            sequence('<xs:element name="value" type="tns:Node"/>'),
            complex_type("Node", NUMBER, '<xs:element name="child" type="tns:Node" minOccurs="0" maxOccurs="2"/>'),
        ),
        request_with(
            f'<xs:sequence>{NUMBER}<xs:sequence>{DATE}</xs:sequence><xs:sequence minOccurs="0"/></xs:sequence>'
        ),
        request_with(f'<xs:sequence>{NUMBER}<xs:any minOccurs="0" processContents="lax"/></xs:sequence>'),
        request_with(sequence(NUMBER, '<xs:element name="old" type="xs:int" minOccurs="0" maxOccurs="0"/>')),
        request_with(
            sequence('<xs:element name="old" type="tns:Color"/><xs:element name="new" type="tns:Color"/>'),
            simple_type("Color", restriction("xs:string", ("enumeration", "red"), ("enumeration", "blue"))),
        ),
    ],
    ids=[
        "restricted-simple-content",
        "fixed-with-attribute",
        "fixed-values-of-types-with-attributes",
        "fixed",
        "nil-with-attribute",
        "attributes",
        "extension",
        "all",
        "unqualified",
        "repeated-name",
        "anonymous-types-of-one-name",
        "non-ascii-names",
        "white-space",
        "mutual-types",
        "recursive-type",
        "nested-sequences",
        "optional-wildcard",
        "removed-element",
        "shared-enumeration",
    ],
)
def test_generated_requests_are_valid_for_the_schema(types):
    valid_payloads(load_operation(types))


RESTRICTED_TYPES = {
    "enumeration": (restriction("xs:string", ("enumeration", "a b"), ("enumeration", "&lt;")), ""),
    "enumeration-with-limits": (
        restriction("xs:string", ("enumeration", "long"), ("enumeration", "s"), ("maxLength", 1)),
        "",
    ),
    "limits-on-an-enumerated-type": (
        restriction("tns:Code", ("maxLength", 2)),
        simple_type("Code", restriction("xs:string", ("enumeration", "long"), ("enumeration", "bc"))),
    ),
    "list-enumeration": (restriction("xs:NMTOKENS", ("enumeration", "a b")), ""),
    "union-enumeration": (restriction("tns:Either", ("enumeration", "7")), EITHER),
    "string-length": (restriction("xs:string", ("length", 3)), ""),
    "token-length": (restriction("xs:token", ("minLength", 3), ("maxLength", 6)), ""),
    "empty-token": (restriction("xs:token", ("maxLength", 0)), ""),
    "collapsed-string-length": (restriction("xs:string", ("whiteSpace", "collapse"), ("minLength", 3)), ""),
    "name-length": (restriction("xs:NCName", ("minLength", 2), ("maxLength", 4)), ""),
    "language-length": (restriction("xs:language", ("minLength", 7)), ""),
    "address-length": (restriction("xs:anyURI", ("maxLength", 12)), ""),
    "inherited-length": (
        restriction("tns:Code", ("minLength", 2)),
        simple_type("Code", restriction("xs:string", ("maxLength", 3))),
    ),
    "binary-length": (restriction("xs:hexBinary", ("length", 2)), ""),
    "least-binary-length": (restriction("xs:hexBinary", ("minLength", 2)), ""),
    "unreachable-binary-length": (restriction("xs:hexBinary", ("maxLength", 2**31 - 1)), ""),
    "long-token": (restriction("xs:token", ("minLength", 100)), ""),
    "token-too-long-to-draw": (restriction("xs:token", ("minLength", 12_000)), ""),
    "address-too-long-to-draw": (restriction("xs:anyURI", ("minLength", 12_000), ("maxLength", 12_008)), ""),
    "unreachable-token-length": (restriction("xs:token", ("minLength", 1), ("maxLength", 2**32)), ""),
    "integer-range": (restriction("xs:int", ("minExclusive", 1), ("maxInclusive", 3)), ""),
    "integer-digits": (restriction("xs:integer", ("totalDigits", 2)), ""),
    "unreachable-integer-digits": (restriction("xs:integer", ("totalDigits", 5_000)), ""),
    # Neither limit has an exact float.
    "decimal-range": (restriction("xs:decimal", ("minInclusive", "0.3"), ("maxInclusive", "0.8")), ""),
    # The nearest float is outside each limit.
    "decimal-range-of-many-digits": (
        restriction("xs:decimal", ("minInclusive", "9999999999999999.1"), ("maxInclusive", "99999999999999999.99")),
        "",
    ),
    "decimal-digits": (restriction("xs:decimal", ("totalDigits", 2)), ""),
    "infinite-range": (restriction("xs:double", ("minInclusive", "-INF"), ("maxInclusive", "INF")), ""),
    "float-range": (restriction("xs:float", ("minInclusive", 0), ("maxExclusive", 1)), ""),
    "list-of-strings": ('<xs:list itemType="xs:string"/>', ""),
    "list-of-decimals": ('<xs:list itemType="xs:decimal"/>', ""),
    "list-of-binary": ('<xs:list itemType="xs:base64Binary"/>', ""),
    "list-of-enumerated-values": (
        '<xs:list itemType="tns:Code"/>',
        simple_type("Code", restriction("xs:string", ("enumeration", "a b"), ("enumeration", "c"))),
    ),
    "list-of-patterns": (
        '<xs:list itemType="tns:Code"/>',
        simple_type("Code", restriction("xs:string", ("pattern", "[a-c ]{1,3}"))),
    ),
    "list-of-a-union": (
        restriction("tns:Values", ("length", 2)),
        simple_type("Either", '<xs:union memberTypes="xs:int xs:string"/>')
        + simple_type("Values", '<xs:list itemType="tns:Either"/>'),
    ),
    "list-length": (
        restriction("tns:Codes", ("length", 2)),
        simple_type("Codes", '<xs:list itemType="xs:token"/>'),
    ),
    "name-tokens": (restriction("xs:NMTOKENS", ("maxLength", 2)), ""),
    "union": ('<xs:union memberTypes="xs:decimal xs:date"/>', ""),
    "union-with-unsupported-member": ('<xs:union memberTypes="xs:IDREF xs:int"/>', ""),
    "union-of-references-and-strings": ('<xs:union memberTypes="xs:IDREF xs:string"/>', ""),
    "union-of-references-and-names": ('<xs:union memberTypes="xs:IDREF xs:language xs:Name"/>', ""),
    "union-of-references-and-numbers": (
        '<xs:union memberTypes="tns:Target tns:Size"/>',
        simple_type("Target", '<xs:union memberTypes="xs:int xs:IDREF"/>')
        + simple_type("Size", restriction("xs:double", ("minInclusive", 0))),
    ),
    "union-of-references-and-enumerated-values": (
        '<xs:union memberTypes="xs:IDREFS tns:Code"/>',
        simple_type("Code", restriction("xs:string", ("enumeration", "one two"), ("enumeration", "2"))),
    ),
    "union-of-references-and-lists": ('<xs:union memberTypes="xs:IDREFS xs:NMTOKENS"/>', ""),
    "list-of-references-and-strings": (
        '<xs:list itemType="tns:Target"/>',
        simple_type("Target", '<xs:union memberTypes="xs:IDREF xs:string"/>'),
    ),
    "union-of-lists": (
        '<xs:union memberTypes="xs:NMTOKENS tns:Prices"/>',
        simple_type("Prices", '<xs:list itemType="xs:decimal"/>'),
    ),
    **{
        f"pattern-on-{base}": (restriction(f"xs:{base}", ("pattern", ".{2,5}")), "")
        for base in ("token", "NCName", "Name", "NMTOKEN", "QName", "language", "anyURI")
    },
    "patterns-of-two-steps": (
        restriction("tns:Code", ("pattern", "a.*"), ("pattern", "b.*")),
        simple_type("Code", restriction("xs:string", ("pattern", "[a-c]{2,4}"))),
    ),
    # The receiver removes a tab at the start or the end.
    "pattern-with-a-tab": (restriction("xs:token", ("pattern", "[&#9;a]{3}")), ""),
    "pattern-with-a-next-line-character": (restriction("xs:token", ("pattern", "[&#x85;a]{3}")), ""),
    "list-of-long-strings": (
        '<xs:list itemType="tns:Code"/>',
        simple_type("Code", restriction("xs:string", ("minLength", 20))),
    ),
    "pattern-with-length": (restriction("xs:string", ("pattern", r"\w+"), ("maxLength", 3)), ""),
    # How .NET services declare `TimeSpan`.
    "duration-with-wide-limits": (
        restriction(
            "xs:duration",
            ("pattern", r"\-?P(\d*D)?(T(\d*H)?(\d*M)?(\d*(\.\d*)?S)?)?"),
            ("minInclusive", "-P10675199DT2H48M5.4775808S"),
            ("maxInclusive", "P10675199DT2H48M5.4775807S"),
        ),
        "",
    ),
}


@pytest.mark.parametrize(("content", "types"), RESTRICTED_TYPES.values(), ids=RESTRICTED_TYPES)
def test_generated_values_are_valid_for_a_restricted_type(content, types):
    # Values at the limits are rare.
    valid_payloads(load_operation(request_with_value(content, types)), 50)


def test_values_of_a_union_with_identifiers_are_unique():
    operation = load_operation(
        request_with(
            sequence('<xs:element name="value" type="tns:Key" minOccurs="3" maxOccurs="3"/>'),
            simple_type("Key", '<xs:union memberTypes="xs:ID xs:boolean"/>'),
        )
    )
    for payload in valid_payloads(operation):
        assert len({value.text for value in payload}) == 3


def test_listed_references_are_never_sent():
    content = restriction("tns:Position", ("enumeration", "a"), ("enumeration", "7"))
    assert {payload[0].text for payload in valid_payloads(load_operation(request_with_value(content, POSITION)))} == {
        "7"
    }


@pytest.mark.parametrize(
    "types",
    [
        simple_content("Money", "extension", "xs:decimal", '<xs:attribute name="currency"/>')
        + simple_content("Price", "restriction", "tns:Money", '<xs:maxInclusive value="10"/>')
        + simple_content("Value", "restriction", "tns:Price", '<xs:minInclusive value="1"/>'),
        simple_type("Numbers", '<xs:list itemType="xs:int"/>')
        + simple_content("Values", "extension", "tns:Numbers")
        + simple_content("Value", "restriction", "tns:Values", '<xs:length value="2"/>'),
        EITHER
        + simple_content("Values", "extension", "tns:Either")
        + simple_content("Value", "restriction", "tns:Values", '<xs:enumeration value="7"/>'),
        f"""<xs:complexType name="Value"><xs:attribute name="kind" use="required">
          <xs:simpleType>{restriction("xs:string", ("enumeration", "a b"))}</xs:simpleType></xs:attribute></xs:complexType>""",
    ],
    ids=["number", "list", "union", "attribute"],
)
def test_generated_values_are_valid_for_restricted_text(types):
    valid_payloads(load_operation(request_with(sequence('<xs:element name="value" type="tns:Value"/>'), types)))


@pytest.mark.parametrize(
    ("base", "limits"),
    [
        ("anyURI", [("maxLength", 16)]),
        ("anyURI", [("minLength", 40)]),
        ("token", [("minLength", 1), ("maxLength", 2)]),
        ("language", [("length", 12)]),
        ("language", [("minLength", 60)]),
    ],
    ids=["short-address", "long-address", "short-token", "language", "long-language"],
)
def test_requests_with_length_limits_take_few_attempts(base, limits):
    limited = simple_type("Limited", restriction(f"xs:{base}", *limits))
    elements = [f'<xs:element name="{name}" type="tns:Limited"/>' for name in "abcdef"]

    # The default limit on discarded examples applies.
    @seed(1)
    @settings(max_examples=20, database=None, deadline=None, phases=[Phase.generate])
    @given(load_operation(request_with(sequence(*elements), limited)).as_strategy())
    def test(case):
        assert sorted(case.body) == list("abcdef")

    test()


def test_short_addresses_stay_varied():
    operation = load_operation(request_with_value(restriction("xs:anyURI", ("maxLength", 16))))
    # Repeated values waste requests.
    assert len({case.body["value"] for case in generate_many(operation.as_strategy(), 100)}) > 70


@pytest.mark.parametrize(
    "pattern",
    [
        r"\p{Lu}\P{L}{1,2}",
        r"[^\d\s]{2}",
        r"\p{IsBasicLatin}{2}",
        r"[a-z-[aeiou]]+",
        r"\S\D\W?\s?\w",
        r"\i\c*",
        r"[\w\-]+@\w+\.\w{2,3}",
        r"[\d\s-\(\)]{7,20}",
        "[&amp;&amp;~~a]{2}",
        "^a$",
        "a|bc|",
    ],
)
def test_generated_values_match_the_declared_pattern(pattern):
    # Characters that regular expression engines treat differently are rare.
    valid_payloads(load_operation(request_with_value(restriction("xs:string", ("pattern", pattern)))), 30)


def test_generated_words_have_characters_that_every_engine_accepts():
    operation = load_operation(request_with_value(restriction("xs:string", ("pattern", r"\w{9}"))))
    values = [payload[0].text for payload in valid_payloads(operation, 30)]
    assert [value for value in values if not re.fullmatch("[A-Za-z0-9]{9}", value)] == []


@pytest.mark.parametrize(
    ("facets", "is_expected"),
    [
        ([("totalDigits", 4), ("fractionDigits", 4), ("minExclusive", 0)], lambda value: 0 < value < 1),
        ([("totalDigits", 4), ("fractionDigits", 2)], lambda value: abs(value) > 100),
        ([("totalDigits", 4), ("fractionDigits", 2)], lambda value: value % 1),
        ([("totalDigits", 3), ("minInclusive", "0.5"), ("maxInclusive", "0.9")], lambda value: value % 1),
        ([("fractionDigits", 0), ("minInclusive", 10**12)], lambda value: value >= 10**12),
        ([("fractionDigits", 2), ("minInclusive", 10**15)], lambda value: value >= 10**15),
        ([("totalDigits", 38), ("fractionDigits", 18)], lambda value: value % 1),
        ([("fractionDigits", 9), ("minExclusive", 0), ("maxExclusive", "0.00000001")], lambda value: value > 0),
        ([("totalDigits", 2**63 - 1)], lambda value: value % 1),
        ([("fractionDigits", 2**63 - 1)], lambda value: value % 1),
    ],
    ids=[
        "positive-fraction",
        "whole-with-all-digits",
        "fraction-next-to-whole",
        "limits-between-whole-numbers",
        "large-whole",
        "large-with-fraction",
        "many-digits",
        "tiny",
        "unreachable-total",
        "unreachable-fraction",
    ],
)
def test_generated_decimals_use_the_declared_digits(facets, is_expected):
    # The expected values are a part of what is generated.
    operation = load_operation(request_with_value(restriction("xs:decimal", *facets)))
    assert any(is_expected(Decimal(payload[0].text)) for payload in valid_payloads(operation, 30))


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (choice(numbers("a", "b")), {("a",), ("b",)}),
        (choice(numbers("a", "b"), minOccurs=0), {(), ("a",), ("b",)}),
        (sequence(numbers("a"), choice(numbers("b", "c")), numbers("d")), {("a", "b", "d"), ("a", "c", "d")}),
        (
            sequence(choice(numbers("a", "b")), choice(numbers("c", "d"))),
            {("a", "c"), ("a", "d"), ("b", "c"), ("b", "d")},
        ),
        (choice(sequence(numbers("a"), choice(numbers("b", "c"))), numbers("d")), {("a", "b"), ("a", "c"), ("d",)}),
        (
            choice(sequence(numbers("a", "b")), sequence(numbers("c"), OPTIONAL_NUMBER)),
            {("a", "b"), ("c",), ("c", "x")},
        ),
        (choice(OPTIONAL_NUMBER, numbers("a")), {(), ("x",), ("a",)}),
        (choice('<xs:any minOccurs="0"/>', numbers("a")), {(), ("a",)}),
        (choice(numbers("a"), sequence(numbers("b", "a"))), {("a",), ("a#2", "b")}),
        (choice(numbers("a", "b"), maxOccurs="unbounded"), {("a",), ("b",), ("a", "b")}),
        (choice(numbers("a", "b"), minOccurs=0, maxOccurs=2), {(), ("a",), ("b",)}),
        (choice(sequence(numbers("a", "b")), numbers("c"), maxOccurs="unbounded"), {("a", "b"), ("c",)}),
        (f'<xs:sequence minOccurs="0">{numbers("a", "b")}</xs:sequence>', {(), ("a", "b")}),
        (f'<xs:sequence maxOccurs="2">{numbers("a", "b")}</xs:sequence>', {("a", "b")}),
        (f'<xs:sequence minOccurs="0" maxOccurs="0">{numbers("a")}</xs:sequence>', {()}),
        (f'<xs:all minOccurs="0">{numbers("a")}{OPTIONAL_NUMBER}</xs:all>', {(), ("a",), ("a", "x")}),
        (choice(ELEMENT_OF_AN_ABSTRACT_TYPE, numbers("a")), {("a",)}),
        (choice(sequence(numbers("a"), ELEMENT_OF_AN_ABSTRACT_TYPE), numbers("b")), {("b",)}),
    ],
    ids=[
        "choice",
        "optional-choice",
        "choice-in-a-sequence",
        "two-choices",
        "nested-choice",
        "choice-of-sequences",
        "choice-with-an-optional-element",
        "choice-with-a-wildcard",
        "repeated-name",
        "unbounded-choice",
        "limited-choice",
        "repeated-choice-of-groups",
        "optional-sequence",
        "repeated-sequence",
        "disallowed-sequence",
        "optional-all",
        "unsupported-element",
        "unsupported-sequence",
    ],
)
def test_groups_decide_which_elements_are_sent_together(content, expected):
    operation = load_operation(request_with(content, ABSTRACT))
    # Every combination is expected, and the rarest ones take the most requests.
    assert {tuple(sorted(case.body)) for case in generate_many(operation.as_strategy(), 60)} == expected
    valid_payloads(operation)


def test_type_with_many_choices():
    choices = [choice(numbers(f"a{index}", f"b{index}"), minOccurs=index % 2) for index in range(40)]
    operation = load_operation(request_with(sequence(*choices)))
    assert all(20 <= len(payload) <= 40 for payload in valid_payloads(operation))


def test_elements_of_a_repeated_choice_are_lists():
    operation = load_operation(request_with(choice(numbers("a", "b"), minOccurs=2, maxOccurs="unbounded")))
    assert max(len(payload) for payload in valid_payloads(operation)) > 2
    payload = sent_payload(operation.Case(body={"b": [3], "a": [1, 2]}))
    assert [(child.tag, child.text) for child in payload] == [
        ("{urn:probe}a", "1"),
        ("{urn:probe}a", "2"),
        ("{urn:probe}b", "3"),
    ]


@pytest.mark.parametrize(
    ("occurs", "body", "expected"),
    [
        ({"maxOccurs": 2}, {"b": [2, 3]}, [("b", "2"), ("b", "3")]),
        ({"minOccurs": 2, "maxOccurs": 2}, {"a": [1, 2]}, [("a", "1"), ("a", "2")]),
        ({"minOccurs": 0, "maxOccurs": "unbounded"}, {"b": [3], "a": [1, 2]}, [("a", "1"), ("a", "2"), ("b", "3")]),
    ],
    ids=["limited", "required-twice", "unbounded"],
)
def test_elements_of_a_repeated_group_reference_are_lists(occurs, body, expected):
    attributes = "".join(f' {name}="{value}"' for name, value in occurs.items())
    group = f'<xs:group name="Pair">{choice(numbers("a", "b"))}</xs:group>'
    operation = load_operation(request_with(sequence(f'<xs:group ref="tns:Pair"{attributes}/>'), group))
    payload = sent_payload(operation.Case(body=body))
    assert [(child.tag.removeprefix("{urn:probe}"), child.text) for child in payload] == expected
    assert max(len(payload) for payload in valid_payloads(operation, 30)) > 1


def test_nil_empty_and_omitted_elements_are_generated():
    note = '<xs:element name="note" type="xs:string" minOccurs="0" nillable="true"/>'
    seen = set()
    # Four outcomes, two of them rare.
    for payload in valid_payloads(load_operation(request_with(sequence(NUMBER, note))), 100):
        element = payload.find("{urn:probe}note")
        if element is None:
            seen.add("omitted")
        elif element.get(XSI_NIL) == "true":
            seen.add("nil")
        else:
            seen.add("text" if element.text else "empty")
    assert seen == {"omitted", "nil", "empty", "text"}


def test_unbounded_element_is_repeated():
    operation = load_operation(request_with(sequence('<xs:element name="tag" type="xs:int" maxOccurs="unbounded"/>')))
    # Long lists are rare.
    lengths = {len(payload) for payload in valid_payloads(operation, 50)}
    assert min(lengths) == 1
    assert max(lengths) > 2


def derived_type(name, base, content="", derivation="extension", **attributes):
    extra = "".join(f' {key}="{value}"' for key, value in attributes.items())
    return (
        f'<xs:complexType name="{name}"{extra}><xs:complexContent><xs:{derivation} base="{base}">{content}'
        f"</xs:{derivation}></xs:complexContent></xs:complexType>"
    )


def types_of(cases, key="shape"):
    return {case.body[key].get("@xsi:type") for case in cases if case.body.get(key) is not None}


POINT = complex_type("Shape", NUMBER)
REFERENCE = '<xs:attribute name="target" type="xs:IDREF" use="required"/>'
CIRCLE = derived_type("Circle", "tns:Shape", sequence(DATE))
# Concrete types derived from an abstract one, which is derived itself.
ROUND = derived_type("Round", "tns:Shape", abstract="true") + derived_type("Dot", "tns:Round", sequence(DATE))
WITHOUT_X = derived_type("Empty", "tns:Shape", "<xs:sequence/>", "restriction")
OPTIONAL_POINT = complex_type("Shape", OPTIONAL_NUMBER)
SHAPE = sequence(ELEMENT_OF_AN_ABSTRACT_TYPE)


@pytest.mark.parametrize(
    ("content", "types", "expected"),
    [
        (SHAPE, POINT + CIRCLE + ROUND, {None, "Circle", "Dot"}),
        (SHAPE, ABSTRACT + CIRCLE + ROUND, {"Circle", "Dot"}),
        (SHAPE, ABSTRACT + CIRCLE, {"Circle"}),
        (SHAPE, OPTIONAL_POINT + CIRCLE + WITHOUT_X, {None, "Circle", "Empty"}),
        (
            sequence('<xs:element name="shape" type="tns:Shape" block="extension"/>'),
            OPTIONAL_POINT + CIRCLE + WITHOUT_X + derived_type("Late", "tns:Empty", sequence(DATE)),
            {None, "Empty"},
        ),
        (
            sequence('<xs:element name="shape" type="tns:Shape" block="extension"/>'),
            OPTIONAL_POINT.replace("<xs:complexType", '<xs:complexType block="restriction"') + CIRCLE + WITHOUT_X,
            {None},
        ),
        (sequence('<xs:element name="shape" type="tns:Shape" block="#all"/>'), POINT + CIRCLE, {None}),
        (SHAPE, POINT + CIRCLE + derived_type("Link", "tns:Shape", REFERENCE), {None, "Circle"}),
        (SHAPE, POINT + derived_type("Link", "tns:Shape", REFERENCE), {None}),
        # `Outer` needs `Inner`, which refers back to it and needs a type that cannot be generated.
        (
            SHAPE,
            POINT
            + CIRCLE
            + derived_type("Outer", "tns:Shape", sequence('<xs:element name="inner" type="tns:Inner"/>'))
            + derived_type(
                "Inner",
                "tns:Shape",
                sequence(
                    '<xs:element name="outer" type="tns:Outer" minOccurs="0"/>'
                    '<xs:element name="reference" type="xs:IDREF"/>'
                ),
            ),
            {None, "Circle"},
        ),
        # The declared type cannot be generated, a type that restricts it can.
        (
            SHAPE,
            complex_type("Shape", '<xs:element name="x" type="tns:Late"/>')
            + simple_type("Late", restriction("xs:date", ("minInclusive", "2020-01-01")))
            + simple_type("Listed", restriction("tns:Late", ("enumeration", "2020-01-02")))
            + derived_type("Circle", "tns:Shape", sequence('<xs:element name="x" type="tns:Listed"/>'), "restriction"),
            {"Circle"},
        ),
        # A value of the abstract type needs another one inside, so only one of the types ends.
        (
            SHAPE,
            ABSTRACT + CIRCLE + derived_type("Frame", "tns:Shape", sequence(ELEMENT_OF_AN_ABSTRACT_TYPE)),
            {"Circle", "Frame"},
        ),
        (
            SHAPE,
            simple_content("Shape", "extension", "xs:int")
            + simple_content("Circle", "extension", "tns:Shape", '<xs:attribute name="unit" use="required"/>'),
            {None, "Circle"},
        ),
        # An element is nil as the type it declares, which an abstract one does not allow.
        (sequence('<xs:element name="shape" type="tns:Shape" nillable="true"/>'), ABSTRACT + CIRCLE, {"Circle"}),
        (sequence('<xs:element name="shape" type="tns:Shape" nillable="true"/>'), POINT + CIRCLE, {None, "Circle"}),
        (
            sequence('<xs:element name="shape" type="tns:Shape" fixed="a"/>'),
            simple_content("Shape", "extension", "xs:string")
            + simple_content("Circle", "extension", "tns:Shape", '<xs:attribute name="unit" use="required"/>'),
            {None},
        ),
    ],
    ids=[
        "concrete",
        "abstract",
        "single",
        "restriction",
        "blocked-extension",
        "blocked-by-element-and-type",
        "blocked",
        "unsupported",
        "only-unsupported",
        "unsupported-behind-linked-types",
        "unsupported-declared-type",
        "recursive",
        "simple-content",
        "nillable-abstract",
        "nillable",
        "fixed",
    ],
)
def test_elements_are_sent_with_derived_types(content, types, expected):
    operation = load_operation(request_with(content, types))
    # Every type is expected.
    assert types_of(generate_many(operation.as_strategy(), 50)) == expected
    payloads = valid_payloads(operation, 30)
    assert any(payload[0].get(XSI_TYPE) for payload in payloads) is (expected != {None})


def test_declared_type_is_as_frequent_as_all_types_derived_from_it():
    types = "".join(derived_type(f"Type{index}", "tns:Shape", sequence(DATE)) for index in range(200))
    # Hypothesis repeats cases with similar fields more often, so the declared type has two of them as well.
    shape = complex_type("Shape", NUMBER, '<xs:element name="z" type="xs:int"/>')
    operation = load_operation(request_with(SHAPE, shape + types))
    declared = [case for case in generate_many(operation.as_strategy(), 100) if "@xsi:type" not in case.body["shape"]]
    assert 10 < len(declared) < 80


def test_types_that_contain_each_other():
    # Each of the types can have a value of any other in it, twice.
    children = '<xs:element name="child" type="tns:Shape" minOccurs="0" maxOccurs="unbounded"/>'
    types = "".join(derived_type(f"Type{index}", "tns:Shape", sequence(children)) for index in range(20))
    operation = load_operation(request_with(SHAPE, complex_type("Shape", children) + types))
    cases = generate_many(operation.as_strategy(), 50)
    assert len(cases) == 50
    assert any(child for case in cases for child in case.body["shape"].get("child", ()))
    valid_payloads(operation, 30)


@pytest.mark.parametrize(
    ("namespace", "other"), [("urn:other", "{urn:other}Circle"), ("", "Circle")], ids=["namespace", "no-namespace"]
)
def test_derived_types_with_the_same_name(namespace, other):
    target = f' targetNamespace="{namespace}"' if namespace else ""
    circle = derived_type("Circle", "tns:Shape", sequence(numbers("y")))
    document = wsdl_with(request_with(SHAPE, POINT + CIRCLE)).replace(
        "</wsdl:types>", f'<xs:schema{target}><xs:import namespace="urn:probe"/>{circle}</xs:schema></wsdl:types>'
    )
    operation = schemathesis.soap.from_file(document)["Probe"]["Call"]
    assert types_of(generate_many(operation.as_strategy(), 50)) == {None, other, "{urn:probe}Circle"}
    valid_payloads(operation, 30)


@pytest.mark.parametrize(
    ("names", "expected"), [(["Link"], ""), (["Link", "Hint", "Mark"], " (and 2 more)")], ids=["one", "several"]
)
def test_unsupported_derived_types_are_one_warning(names, expected):
    links = "".join(derived_type(name, "tns:Shape", REFERENCE) for name in names)
    schema = load_operation(request_with(SHAPE, POINT + CIRCLE + links)).schema
    assert [warning.message for warning in schema.iter_schema_warnings()] == [
        f"`Shape.@xsi:type` - `xs:IDREF` in type `Link`{expected} is not supported"
    ]


def test_derived_type_given_by_the_user():
    operation = load_operation(request_with(SHAPE, ABSTRACT + CIRCLE + ROUND))
    (shape,) = sent_payload(operation.Case(body={"shape": {"y": "2026-01-01", "@xsi:type": "Circle"}}))
    assert shape.get(XSI_TYPE) == "type:Circle"
    assert [(child.tag, child.text) for child in shape] == [("{urn:probe}y", "2026-01-01")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"@xsi:type": "Circel"}, "`Circel` type not found. Did you mean `Circle`?"),
        # A value cannot have an abstract type.
        ({"@xsi:type": "Round"}, "`Round` type not found"),
        ({"@xsi:type": 1}, "`1` type not found"),
        ({"@xsi:type": "Circle", "z": 1}, "`z` is not a member of `shape`, which has ['y']"),
    ],
    ids=["unknown", "abstract", "not-a-name", "unknown-member"],
)
def test_derived_type_that_does_not_fit(body, message):
    case = load_operation(request_with(SHAPE, ABSTRACT + CIRCLE + ROUND)).Case(body={"shape": body})
    with pytest.raises(SerializationError) as exc:
        case.as_transport_kwargs()
    assert str(exc.value) == f"Cannot write the request body of `Probe.Call`: {message}"


def test_message_part_with_a_derived_type():
    named = derived_type("Named", "tns:Pair", sequence('<xs:element name="name" type="xs:string"/>'))
    document = calculator_wsdl(ADDRESS).replace("</xs:schema>", f"{named}</xs:schema>")
    operation = schemathesis.soap.from_file(document)["Calculator"]["Add"]
    cases = generate_many(operation.as_strategy(), 30)
    assert types_of(cases, "pair") == {None, "Named"}
    for case in cases:
        pair = sent_payload(case).find("pair")
        assert (pair.get(XSI_TYPE), len(pair)) == (("type:Named", 3) if "@xsi:type" in case.body["pair"] else (None, 2))


def test_message_with_a_derived_type():
    # Linked values and hooks set elements of the declared type, which a restricted one may not have.
    types = OPTIONAL_POINT + CIRCLE + WITHOUT_X + '<xs:element name="Request" type="tns:Shape"/>'
    operation = load_operation(types)
    assert {case.body.get("@xsi:type") for case in generate_many(operation.as_strategy(), 50)} == {None, "Circle"}
    valid_payloads(operation)


def test_operation_with_an_empty_body():
    document = wsdl_with("").replace('<wsdl:part name="parameters" element="tns:Request"/>', "")
    (case,) = generate_many(schemathesis.soap.from_file(document)["Probe"]["Call"].as_strategy(), 1)
    assert b"<soap:Body></soap:Body>" in case.as_transport_kwargs()["data"]


def test_rpc_request_without_a_namespace():
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS).replace(' namespace="urn:calculator"/>', "/>"))
    payload = sent_payload(schema["Calculator"]["Add"].Case(body={"scale": 2}))
    assert payload.tag == "Add"
    assert [child.tag for child in payload] == ["scale"]


def encoded_wsdl(parts, types=tickets.ENCODED_TYPES):
    return tickets.tickets_wsdl(operations={"Open": (parts, "")}, types=types, style="rpc", use="encoded")


def load_encoded(parts, types=tickets.ENCODED_TYPES, old="", new=""):
    document = encoded_wsdl(parts, types)
    assert old in document
    return schemathesis.soap.from_file(document.replace(old, new))["Tickets"]["Open"]


def test_encoded_requests_are_decoded_by_a_service(ctx):
    service = tickets.encoded_tickets()
    schema = schemathesis.soap.from_url(ctx.soap.serve(service).wsdl_url)
    for name in tickets.ENCODED_OPERATIONS:
        for case in generate_many(schema["Tickets"][name].as_strategy(), 30):
            response = case.call()
            assert response.status_code == 200, response.text
            assert service.server.config["received"].pop() == case.body


XS = "http://www.w3.org/2001/XMLSchema"
XSI = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
STRING = f'{XSI} xmlns:type="{XS}" xsi:type="type:string"'


def ticket_type(name):
    return f'{XSI} xmlns:type="urn:tickets" xsi:type="type:{name}"'


def array_of(items, size):
    return (
        f'{XSI} xmlns:enc="{tickets.ENCODING}" xsi:type="enc:Array" xmlns:item="{items[0]}" '
        f'enc:arrayType="item:{items[1]}[{size}]"'
    )


def part(type_, name="value"):
    return f'<xs:element name="{name}" type="{type_}"/>'


POINTS = """<xs:complexType name="Point"><xs:sequence><xs:element name="x" type="xs:int" maxOccurs="2"/></xs:sequence>
  </xs:complexType><xs:complexType name="Pixel"><xs:complexContent><xs:extension base="tns:Point"><xs:sequence>
    <xs:element name="color" type="xs:string"/></xs:sequence></xs:extension></xs:complexContent></xs:complexType>
  <xs:element name="note" type="xs:string"/>
  <xs:complexType name="Linked"><xs:sequence><xs:element ref="tns:note"/></xs:sequence></xs:complexType>
  <xs:element name="tags" type="tns:Labels"/>
  <xs:complexType name="Tagged"><xs:sequence><xs:element ref="tns:tags"/></xs:sequence></xs:complexType>
  <xs:complexType name="Anonymous"><xs:sequence><xs:element name="size"><xs:simpleType>
    <xs:restriction base="xs:int"/></xs:simpleType></xs:element></xs:sequence></xs:complexType>"""
INT = f'{XSI} xmlns:type="{XS}" xsi:type="type:int"'


@pytest.mark.parametrize(
    ("type_", "value", "expected"),
    [
        ("xs:boolean", True, f'<value {XSI} xmlns:type="{XS}" xsi:type="type:boolean">true</value>'),
        ("xs:string", None, f'<value {XSI} xsi:nil="true"/>'),
        ("xs:anyType", {}, "<value/>"),
        (
            "tns:Contact",
            {"email": "<a>", "active": False},
            f"<value {ticket_type('Contact')}><email {STRING}>&lt;a&gt;</email>"
            f'<active {XSI} xmlns:type="{XS}" xsi:type="type:boolean">false</active></value>',
        ),
        ("tns:Labels", [], f"<value {array_of((XS, 'string'), 0)}></value>"),
        (
            "tns:Labels",
            ["a", None],
            f'<value {array_of((XS, "string"), 2)}><item {STRING}>a</item><item {XSI} xsi:nil="true"/></value>',
        ),
        (
            "tns:Tickets",
            [{"ticket": "T-1", "queue": 1}],
            f"<value {array_of(('urn:tickets', 'Ticket'), 1)}><item {ticket_type('Ticket')}>"
            f"<ticket {ticket_type('Code')}>T-1</ticket><queue {INT}>1</queue></item></value>",
        ),
        (
            "tns:Point",
            {"@xsi:type": "Pixel", "x": [1, 2], "color": "red"},
            f"<value {ticket_type('Pixel')}><x {INT}>1</x><x {INT}>2</x><color {STRING}>red</color></value>",
        ),
        (
            "tns:Linked",
            {"note": "a"},
            f'<value {ticket_type("Linked")}><note xmlns="urn:tickets" {STRING}>a</note></value>',
        ),
        (
            "tns:Tagged",
            {"tags": ["a"]},
            f'<value {ticket_type("Tagged")}><tags xmlns="urn:tickets" {array_of((XS, "string"), 1)}>'
            f'<item xmlns="" {STRING}>a</item></tags></value>',
        ),
        ("tns:Anonymous", {"size": 1}, f"<value {ticket_type('Anonymous')}><size>1</size></value>"),
    ],
    ids=[
        "boolean",
        "nil",
        "any-type",
        "struct",
        "empty-array",
        "array",
        "array-of-structs",
        "derived-type-with-a-repeated-element",
        "global-element",
        "global-array",
        "type-without-a-name",
    ],
)
def test_encoded_values(type_, value, expected):
    operation = load_encoded(part(type_), tickets.ENCODED_TYPES + POINTS)
    assert operation.Case(body={"value": value}).as_transport_kwargs()["data"].decode() == (
        f'<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="{ENVELOPES["1.1"]}"><soap:Body>'
        f'<rpc:Open xmlns:rpc="urn:tickets" soap:encodingStyle="{tickets.ENCODING}">{expected}</rpc:Open>'
        "</soap:Body></soap:Envelope>"
    )


def test_encoded_array_of_a_type_without_a_namespace():
    document = tickets.tickets_wsdl(
        operations={"Open": (part("Points"), "")},
        types=tickets.array_type("Points", "Point[]") + tickets.array_type("Labels", "xs:string[]") + POINTS,
        style="rpc",
        use="encoded",
    )
    document = document.replace('<xs:schema targetNamespace="urn:tickets"', "<xs:schema").replace('"tns:Po', '"Po')
    document = document.replace('"tns:Labels"', '"Labels"').replace('ref="tns:tags"', 'ref="tags"')
    document = document.replace('ref="tns:note"', 'ref="note"')
    case = schemathesis.soap.from_file(document)["Tickets"]["Open"].Case(body={"value": [{"x": [1]}]})
    assert (
        f'<value {XSI} xmlns:enc="{tickets.ENCODING}" xsi:type="enc:Array" enc:arrayType="Point[1]"><item><x {INT}>1</x>'
        in case.as_transport_kwargs()["data"].decode()
    )


def test_encoded_array_that_is_not_a_list():
    case = load_encoded(part("tns:Labels")).Case(body={"value": "a"})
    with pytest.raises(SerializationError) as exc:
        case.as_transport_kwargs()
    assert str(exc.value) == "Cannot write the request body of `Tickets.Open`: `value` takes a list, not 'a'"


@pytest.mark.parametrize(
    "types",
    [
        tickets.array_type("Values", "tns:Rows[]") + tickets.array_type("Rows", "xs:int[]"),
        tickets.array_type("Rows", "xs:int[]")
        + '<xs:complexType name="Values"><xs:complexContent><xs:restriction base="tns:Rows"/></xs:complexContent>'
        "</xs:complexType>",
        tickets.array_type("Values", "xs:int[]")
        + '<xs:complexType name="Rows"><xs:complexContent><xs:restriction base="tns:Values"/></xs:complexContent>'
        "</xs:complexType>",
        f'<xs:import namespace="{tickets.ENCODING}"/>{tickets.array_type("Values", "xs:int[]")}',
        tickets.array_type("Values", " xs:int[] "),
    ],
    ids=[
        "array-of-arrays",
        "derived-from-another-array",
        "base-of-another-array",
        "imported-encoding",
        "whitespace-around-the-type-of-items",
    ],
)
def test_encoded_arrays_are_generated(types):
    cases = generate_many(load_encoded(part("tns:Values"), types).as_strategy(), 20)
    values = [case.body["value"] for case in cases]
    assert any(values)
    for case, value in zip(cases, values, strict=True):
        _, arguments = tickets.decode(case.as_transport_kwargs()["data"])
        assert arguments == {"value": value}


# The part of the schema of the encoding that arrays need.
OWN_ENCODING = f"""<xs:schema targetNamespace="{tickets.ENCODING}" xmlns:enc="{tickets.ENCODING}">
  <xs:attribute name="arrayType" type="xs:string"/>
  <xs:complexType name="Array"><xs:attribute ref="enc:arrayType"/></xs:complexType></xs:schema>"""


def test_encoding_declared_in_the_document():
    types = tickets.array_type("Labels", "xs:string[]")
    operation = load_encoded(part("tns:Labels"), types, "<wsdl:types>", f"<wsdl:types>{OWN_ENCODING}")
    assert any(case.body["value"] for case in generate_many(operation.as_strategy(), 10))


def test_type_of_the_encoding():
    size = f'<xs:element xmlns:enc="{tickets.ENCODING}" name="size" type="enc:int"/>'
    types = f'<xs:complexType name="Box"><xs:sequence>{size}</xs:sequence></xs:complexType>'
    for case in generate_many(load_encoded(part("tns:Box"), types).as_strategy(), 10):
        ((size,),) = sent_payload(case)
        assert (int(size.text), size.attrib) == (case.body["value"]["size"]["$value"], {XSI_TYPE: "type:int"})


def test_literal_message_with_a_type_of_the_encoding():
    operation = load_encoded(part("tns:Labels"), old='use="encoded"', new='use="literal"')
    for case in generate_many(operation.as_strategy(), 10):
        (value,) = sent_payload(case)
        assert (len(value), value.get(XSI_TYPE)) == (0, None)


def test_literal_headers_of_an_encoded_message():
    session = """<xs:element name="Session"><xs:complexType><xs:sequence><xs:element name="tags" type="tns:Labels"/>
      </xs:sequence><xs:attribute name="kind" type="xs:string"/></xs:complexType></xs:element>"""
    message = '<wsdl:message name="Session"><wsdl:part name="session" element="tns:Session"/></wsdl:message>'
    document = tickets.tickets_wsdl(
        operations={"Open": (part("tns:Labels"), "")}, types=tickets.ENCODED_TYPES + session, style="rpc", use="encoded"
    )
    document = document.replace("<wsdl:portType", f"{message}<wsdl:portType").replace(
        "<wsdl:input><soap:body",
        '<wsdl:input><soap:header message="tns:Session" part="session" use="literal"/><soap:body',
    )
    schema = schemathesis.soap.from_file(document)
    cases = generate_many(schema["Tickets"]["Open"].as_strategy(), 30)
    headers = [header for case in cases if "$header" in case.body for header in sent_headers(case)]
    assert any("kind" in header.attrib for header in headers)
    assert {len(header[0]) for header in headers} == {0}


def test_encoded_array_that_contains_itself():
    node = '<xs:complexType name="Node"><xs:sequence><xs:element name="nodes" type="tns:Nodes"/></xs:sequence>'
    types = f"{node}</xs:complexType>{tickets.array_type('Nodes', 'tns:Node[]')}"
    cases = generate_many(load_encoded(part("tns:Nodes"), types).as_strategy(), 30)
    assert any(node["nodes"] for case in cases for node in case.body["value"])


UNTYPED = f"""<xs:complexType name="Values"><xs:complexContent>
    <xs:extension xmlns:enc="{tickets.ENCODING}" base="enc:Array"/></xs:complexContent></xs:complexType>"""
SIZED = '<xs:complexType name="Values"><xs:sequence><xs:element name="size" type="xs:int"/></xs:sequence>'


@pytest.mark.parametrize(
    ("types", "reason"),
    [
        (tickets.array_type("Values", "xs:int[,]"), "array of `xs:int[,]`"),
        (tickets.array_type("Values", "xs:int[][]"), "array of `xs:int[][]`"),
        (tickets.array_type("Values", "xs:int[5]"), "array of `xs:int[5]`"),
        (tickets.array_type("Values", "tns:Missing[]"), "array of `tns:Missing[]`"),
        (tickets.array_type("Values", "tns:Dates[]") + tickets.array_type("Dates", "xs:IDREF[]"), "`xs:IDREF`"),
        (UNTYPED, "array that does not say what its items are"),
        (
            f'{SIZED}<xs:attribute name="unit" type="xs:string" use="required"/></xs:complexType>',
            'attribute in a message with `use="encoded"`',
        ),
    ],
    ids=["two-dimensions", "nested", "fixed-size", "undeclared-items", "unsupported-items", "untyped", "attribute"],
)
def test_unsupported_encoded_type_is_an_operation_error(types, reason):
    schema = load_encoded(part("tns:Values"), types).schema
    (result,) = schema.get_all_operations()
    assert result.err().message == f"Schemathesis cannot generate requests for `Tickets.Open`: unsupported {reason}"
    assert schema.links == []


def test_unsupported_optional_parts_of_encoded_types_are_left_out():
    types = f"""{UNTYPED}<xs:complexType name="Size"><xs:sequence>
        <xs:element name="value" type="xs:int"/><xs:element name="other" type="tns:Values" minOccurs="0"/></xs:sequence>
      <xs:attribute name="unit" type="xs:string"/></xs:complexType>"""
    operation = load_encoded(part("tns:Size"), types)
    assert {key for case in generate_many(operation.as_strategy(), 20) for key in case.body["value"]} == {"value"}
    assert [warning.message for warning in operation.schema.iter_schema_warnings()] == [
        '`Size.@unit` - attribute in a message with `use="encoded"` is not supported',
        "`Size.other` - array that does not say what its items are is not supported",
    ]


TEXT = " a\t\r\n<&>\"'\u8ba1 "


def test_characters_not_allowed_in_xml_are_removed():
    operation = load_operation('<xs:element name="Request" type="xs:string"/>')
    assert sent_payload(operation.Case(body="a\x00\x0bb")).text == "ab"


def test_configured_encoding_limits_every_string_type():
    types = request_with(
        sequence(
            *(f'<xs:element name="{name}" type="xs:{name}"/>' for name in ("string", "token", "anySimpleType")),
            '<xs:element name="limited" type="tns:Limited"/>',
        ),
        simple_type("Limited", restriction("xs:token", ("maxLength", 30))),
    )
    config = schemathesis.Config.from_dict({"generation": {"codec": "ascii"}})
    operation = schemathesis.soap.from_file(wsdl_with(types), config=config)["Probe"]["Call"]
    assert all(value.isascii() for case in generate_many(operation.as_strategy(), 10) for value in case.body.values())


def test_text_is_received_as_given():
    content = sequence('<xs:element name="value" type="xs:string"/>') + '<xs:attribute name="unit" type="xs:string"/>'
    payload = sent_payload(load_operation(request_with(content)).Case(body={"value": TEXT, "@unit": TEXT}))
    assert (payload[0].text, payload.get("unit")) == (TEXT, TEXT)


@pytest.mark.parametrize(
    ("type_", "value", "expected"),
    [
        ("decimal", 1e-07, "0.0000001"),
        ("decimal", 10, "10"),
        ("double", 1e-07, "1e-07"),
        ("boolean", True, "true"),
        ("boolean", False, "false"),
    ],
    ids=["small-decimal", "whole-decimal", "small-double", "true", "false"],
)
def test_values_are_written_as_their_type_requires(type_, value, expected):
    operation = load_operation(f'<xs:element name="Request" type="xs:{type_}"/>')
    assert sent_payload(operation.Case(body=value)).text == expected


def test_request_body_given_by_the_user():
    operation = load_operation(request_with(sequence(NUMBER)))
    assert operation.Case(body=b"<raw/>").as_transport_kwargs()["data"] == b"<raw/>"
    assert "data" not in operation.Case().as_transport_kwargs()
    (case,) = generate_many(operation.as_strategy(body={"x": 7}), 1)
    assert sent_payload(case)[0].text == "7"
    with pytest.raises(IncorrectUsage, match="`query` is not supported for SOAP operations"):
        operation.as_strategy(query={"a": "1"})


QUALIFIED_ID, PLAIN_ID = '<xs:attribute name="id" form="qualified"/>', '<xs:attribute name="id"/>'


@pytest.mark.parametrize(
    ("declared", "added", "shape", "attributes"),
    [
        (QUALIFIED_ID, "", {"@id": "1"}, {"{urn:probe}id": "1"}),
        ('<xs:attribute ref="xml:lang"/>', "", {"@lang": "cs"}, {"{http://www.w3.org/XML/1998/namespace}lang": "cs"}),
        (QUALIFIED_ID + PLAIN_ID, "", {"@id": "1", "@id#2": "2"}, {"id": "1", "{urn:probe}id": "2"}),
        (
            QUALIFIED_ID,
            PLAIN_ID,
            {"@xsi:type": "Circle", "@id": "1", "@id#2": "2"},
            {XSI_TYPE: "type:Circle", "{urn:probe}id": "1", "id": "2"},
        ),
    ],
    ids=["with-a-namespace", "from-the-xml-namespace", "repeated-name", "repeated-name-in-a-derived-type"],
)
def test_attributes_in_request_bodies_go_by_their_local_names(declared, added, shape, attributes):
    types = (
        '<xs:import namespace="http://www.w3.org/XML/1998/namespace"/>'
        f'<xs:complexType name="Shape">{declared}</xs:complexType>{derived_type("Circle", "tns:Shape", added)}'
    )
    operation = load_operation(request_with(SHAPE, types))
    valid_payloads(operation)

    @operation.schema.hook
    def map_body(context, body):
        return {"shape": shape}

    (case,) = generate_many(operation.as_strategy(), 1)
    assert sent_payload(case)[0].attrib == attributes


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ([], "`Request` takes an object, not []"),
        ({"z": 1}, "`z` is not a member of `Request`, which has ['@unit', 'tag']"),
        ({"tag": 1}, "`tag` takes a list, not 1"),
    ],
    ids=["not-an-object", "unknown-member", "not-a-list"],
)
def test_request_body_that_does_not_fit_the_message(body, message):
    content = sequence('<xs:element name="tag" type="xs:int" maxOccurs="2"/>') + '<xs:attribute name="unit"/>'
    case = load_operation(request_with(content)).Case(body=body)
    with pytest.raises(SerializationError) as exc:
        case.as_transport_kwargs()
    assert str(exc.value) == f"Cannot write the request body of `Probe.Call`: {message}"


@pytest.mark.parametrize(
    ("config", "kwargs", "expected"),
    [
        ({}, {"base_url": "http://127.0.0.1:1"}, "http://127.0.0.1:1/soap?v=1"),
        ({}, {"base_url": "http://127.0.0.1:2"}, "http://127.0.0.1:2/soap?v=1"),
        ({}, {"base_url": "http://127.0.0.1:2/other"}, "http://127.0.0.1:2/other"),
        ({"base-url": "http://127.0.0.1:2/other/?w=2"}, {}, "http://127.0.0.1:2/other/?w=2"),
        (
            {"base-url": "http://127.0.0.1:2/other?w=2"},
            {"base_url": "http://127.0.0.1:3"},
            "http://127.0.0.1:3/other?w=2",
        ),
    ],
    ids=[
        "declared",
        "origin-of-one-request",
        "address-of-one-request",
        "configured",
        "configured-with-origin-of-one-request",
    ],
)
def test_request_url(config, kwargs, expected):
    schema = schemathesis.soap.from_file(
        calculator_wsdl("http://127.0.0.1:1/soap?v=1"), config=schemathesis.Config.from_dict(config)
    )
    case = schema["Calculator"]["Add"].Case(body={})
    assert case.as_transport_kwargs(**kwargs)["url"] == expected


def test_hooks_for_request_parameters():
    config = schemathesis.Config.from_dict({"base-url": ADDRESS})
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS), config=config)

    @schema.hook
    def map_query(ctx, query):
        return {"tenant": "a"}

    @schema.hook
    def map_cookies(ctx, cookies):
        return {"session": "b"}

    @schema.hook
    def map_headers(ctx, headers):
        return {**(headers or {}), "X-Tenant": "a"}

    for case in generate_many(schema["Calculator"]["Add"].as_strategy(), 3):
        kwargs = case.as_transport_kwargs()
        assert (kwargs["url"], kwargs["params"], kwargs["cookies"]) == (ADDRESS, {"tenant": "a"}, {"session": "b"})
        assert kwargs["headers"]["X-Tenant"] == "a"


@pytest.fixture
def wfc_config(tmp_path):
    def write(content):
        path = tmp_path / "auth.json"
        path.write_text(json.dumps(content))
        return schemathesis.Config.from_dict({"auth": {"wfc": {"path": str(path)}}})

    return write


def test_web_fuzzing_commons_auth(wfc_config):
    config = wfc_config({"auth": [{"name": "user", "fixedHeaders": [{"name": "X-Token", "value": "secret"}]}]})
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS), config=config)
    for case in generate_many(schema["Calculator"]["Add"].as_strategy(), 3):
        assert case.headers["X-Token"] == "secret"


def test_invalid_web_fuzzing_commons_auth(wfc_config):
    with pytest.raises(schemathesis.errors.LoaderError, match="Failed to load Web Fuzzing Commons authentication"):
        schemathesis.soap.from_file(calculator_wsdl(ADDRESS), config=wfc_config({}))


def negative_cases(operation, count=10, **kwargs):
    cases = generate_many(operation.as_strategy(generation_mode=GenerationMode.NEGATIVE, **kwargs), count)
    assert cases
    return cases


# Definitions that all refer to each other have more paths between them than can be listed.
CONNECTED = "".join(
    complex_type(
        f"Node{source}",
        *(f'<xs:element name="to{target}" type="tns:Node{target}" minOccurs="0"/>' for target in range(14)),
        VALUE.format(restriction("xs:int", ("minInclusive", source))),
    )
    for source in range(14)
)


@pytest.mark.parametrize(
    ("types", "version"),
    [
        (request_with(sequence(NUMBER, DATE)), "1.1"),
        (request_with(sequence(NUMBER, DATE)), "1.2"),
        ('<xs:element name="Request" type="xs:int"/>', "1.1"),
        (
            simple_content("Tag", "extension", "xs:date")
            + request_with('<xs:sequence><xs:element name="t" type="tns:Tag"/></xs:sequence>'),
            "1.1",
        ),
        (
            request_with(
                sequence(NUMBER.replace("/>", ' maxOccurs="3"/>')) + '<xs:attribute name="on" type="xs:boolean"/>'
            ),
            "1.1",
        ),
        (request_with(choice(NUMBER, DATE)), "1.1"),
        (request_with(sequence(NUMBER)).replace("<xs:complexType>", '<xs:complexType mixed="true">'), "1.1"),
        (
            complex_type("Gr\xf6\xdfe", NUMBER)
            + request_with(sequence('<xs:element name="size" type="tns:Gr\xf6\xdfe"/>')),
            "1.1",
        ),
        (CONNECTED + request_with(sequence('<xs:element name="node" type="tns:Node0"/>')), "1.1"),
    ],
    ids=[
        "elements",
        "soap-1.2",
        "simple-element",
        "simple-content",
        "list-and-attribute",
        "choice",
        "mixed",
        "non-ascii-type-name",
        "connected-types",
    ],
)
def test_negative_requests_break_the_declared_types(types, version):
    operation = load_operation(types, version=version)
    declaration = operation.definition.raw.input.parts[0].element
    for case in negative_cases(operation, 20):
        assert isinstance(case.body, dict)
        assert case.meta.generation.mode.is_negative
        assert not declaration.is_valid(sent_payload(case, version)), case.body


def test_negative_requests_break_every_kind_of_rule():
    code = restriction("xs:string", ("pattern", "[A-Z]{2}"))
    color = restriction("xs:string", ("enumeration", "red"))
    types = request_with(sequence(NUMBER, VALUE.format(code), VALUE.format(color).replace('"value"', '"color"', 1)))
    # Each case breaks one or two rules, and some rules are broken rarely.
    text = "\n".join(case.meta.phase.data.description for case in negative_cases(load_operation(types), 200))
    for expected in (
        r"- /Request: Unexpected child with tag '\{urn:probe\}\w+'",
        "- /Request: .* Tag 'tns:x' expected",
        "- /Request: character data between child elements not allowed",
        "- /Request/x: element is not nillable",
        "- /Request/x: invalid value .* for xs:int",
        "- /Request/value: value doesn't match any pattern of",
        r"- /Request/color: value must be one of \['red'\]",
    ):
        assert re.search(expected, text), text


def test_negative_rpc_requests_break_the_declared_parts():
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS))
    cases = negative_cases(schema["Calculator"]["Add"], 50)
    text = "\n".join(case.meta.phase.data.description for case in cases)
    for expected in (
        "- /scale: value must be -2^15 <= x < 2^15",
        "- /pair: The part is missing",
        ": The message has no such part",
        "- /pair: Unexpected child with tag 'right'",
    ):
        assert expected in text, text


@pytest.mark.parametrize(
    ("scale", "expected"),
    [
        (3, None),
        (
            {"unit": 3},
            "- /scale: a simple content element can't have child elements\n- /scale: invalid value '' for xs:short",
        ),
    ],
    ids=["text", "elements"],
)
def test_validity_of_a_simple_part_in_an_rpc_request(scale, expected):
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS))
    (case,) = negative_cases(schema["Calculator"]["Add"], 1)
    case.body = {"pair": {"left": 1, "right": 2}, "scale": scale}
    assert case.meta.generation.mode.is_negative is (expected is not None)
    if expected is not None:
        assert case.meta.phase.data.description == expected


@pytest.mark.parametrize(
    "type_",
    ["xs:int", "xs:string", "tns:Contact", "tns:Labels", "tns:Tickets", "tns:Request", "tns:Animal"],
    ids=["int", "string", "struct", "array", "array-of-structs", "nested-array", "derived-type"],
)
def test_negative_encoded_requests_are_refused_by_a_service_that_reads_them(type_):
    animals = complex_type("Animal", sequence(NUMBER.replace("/>", ' minOccurs="0"/>'))) + derived_type(
        "Cat", "tns:Animal", sequence('<xs:element name="labels" type="tns:Labels"/>')
    )
    for case in negative_cases(load_encoded(part(type_), tickets.ENCODED_TYPES + animals), 20):
        assert case.meta.generation.mode.is_negative
        assert case.meta.phase.data.description.startswith("- /value")
        with pytest.raises((AssertionError, KeyError, ValueError)):
            tickets.decode(case.as_transport_kwargs()["data"])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"queue": "one"}, "- /queue: invalid value 'one' for xs:int"),
        (
            {"request": {"labels": {"other": {"name": "a"}}}},
            "- /request/labels/other[1]: The element has other elements inside, its type allows only text",
        ),
        ({"request": {"labels": 5}}, "- /request/labels: The element has the text `5`, its type allows only elements"),
        (
            {"request": {"@xsi:type": "Other", "contact": {"active": "no"}, "related": [{"queue": "a"}]}},
            None,
        ),
        (
            {"request": {"contact": "a"}},
            "- /request/contact: The element has the text `a`, its type allows only elements",
        ),
        # Written the same way as a valid value.
        ({"queue": "1", "request": {"labels": [1, True, []], "contact": {"active": 1}}}, None),
        # The encoding lets a message leave out a value or say that it is null.
        ({}, None),
        ({"queue": None, "request": {"labels": [None], "contact": None}}, None),
        ({"other": 1, "queue": 1, "request": {"other": 1, "contact": {}}}, None),
        ({"$value": "a"}, None),
    ],
    ids=[
        "text",
        "elements-in-an-item",
        "text-in-an-array",
        "undeclared-type",
        "text-in-a-struct",
        "same-xml",
        "missing",
        "nil",
        "undeclared-members",
        "text-of-the-message",
    ],
)
def test_validity_of_an_encoded_request(body, expected):
    (case,) = negative_cases(load_encoded(part("xs:int", "queue") + part("tns:Request", "request")), 1)
    case.body = body
    assert case.meta.generation.mode.is_negative is (expected is not None)
    if expected is not None:
        assert case.meta.phase.data.description == expected


# Only XML Schema 1.1 has assertions.
CHECKED = '<xs:complexType name="Checked"><xs:sequence/><xs:assert test="true()"/></xs:complexType>'


@pytest.mark.parametrize(
    ("content", "text", "expected"),
    [
        (restriction("xs:float", ("maxExclusive", 1)), "NaN", "`NaN` is outside of every limit"),
        (restriction("xs:decimal", ("minInclusive", LARGE)), f"{LARGE}.5", None),
        (restriction("xs:decimal", ("enumeration", LARGE)), LARGE, None),
        (restriction("xs:date", ("enumeration", "99999999999-01-01")), "99999999999-01-01", None),
        (restriction("xs:date", ("enumeration", "-99999999999-01-01")), "99999999999-01-01", "value must be one of"),
        (restriction("xs:duration", ("maxInclusive", "P99999999999Y")), "P3000000Y", None),
        (restriction("xs:duration", ("minInclusive", "-P99999999999Y")), "-P3000000Y", None),
        (restriction("xs:duration", ("minInclusive", "-P3000000Y"), ("maxInclusive", "P3000000Y")), "P9999Y", None),
        (restriction("xs:duration", ("maxExclusive", "P4000000Y")), "P3000000Y", None),
        (restriction("xs:duration", ("maxInclusive", "P9999Y")), "-P99999999999Y", None),
        (restriction("xs:duration", ("enumeration", "P3000000Y")), "P4000000Y", "value must be one of"),
    ],
    ids=[
        "not-a-number",
        "decimal-limit",
        "listed-decimal",
        "listed-date",
        "date-that-is-not-listed",
        "duration-in-its-limit",
        "negative-duration-in-its-limit",
        "duration-between-long-limits",
        "duration-in-a-limit-of-the-same-size",
        "negative-duration",
        "duration-that-is-not-listed",
    ],
)
@pytest.mark.parametrize("types", ["", CHECKED], ids=["xml-schema-1.0", "xml-schema-1.1"])
def test_validity_of_an_extreme_value(content, text, expected, types):
    (case,) = negative_cases(load_operation(request_with_value(content, types)), 1)
    case.body = {"value": text}
    assert case.meta.generation.mode.is_negative is (expected is not None)
    if expected is not None:
        assert f"- /Request/value: {expected}" in case.meta.phase.data.description


def test_valid_encoded_requests_are_not_negative():
    operation = load_encoded(
        part("tns:Request", "request") + part("tns:Point", "point"), tickets.ENCODED_TYPES + POINTS
    )
    for case, valid in zip(negative_cases(operation, 30), generate_many(operation.as_strategy(), 30), strict=False):
        case.body = valid.body
        assert case.meta.generation.mode.is_positive, case.body


@pytest.mark.parametrize("type_", ["string", "boolean"])
@pytest.mark.parametrize("attempt", range(6))
def test_negative_encoded_requests_take_few_attempts(type_, attempt):
    # The default limit on discarded examples applies.
    @seed(attempt)
    @settings(
        max_examples=10,
        database=None,
        deadline=None,
        phases=[Phase.generate],
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(load_encoded(part(f"xs:{type_}")).as_strategy(generation_mode=GenerationMode.NEGATIVE))
    def test(case):
        assert case.meta.generation.mode.is_negative

    test()


def test_negative_requests_keep_declared_headers_valid():
    document = wsdl_with_headers(request_with(sequence(NUMBER)) + SESSION, 'element="tns:Session"')
    operation = schemathesis.soap.from_file(document)["Probe"]["Call"]
    headers = [header for case in negative_cases(operation, 20) for header in sent_headers(case)]
    assert headers
    for header in headers:
        assert re.fullmatch(r"-?\d+", header.findtext("{urn:probe}x"))


@pytest.mark.parametrize("mode", ["negative", "all"])
@pytest.mark.parametrize(
    ("document", "kwargs"),
    [
        (wsdl_with("").replace('<wsdl:part name="parameters" element="tns:Request"/>', ""), {}),
        (wsdl_with(request_with(sequence(NUMBER))), {"body": {"x": 1}}),
        (encoded_wsdl(""), {}),
        (encoded_wsdl(part("xs:anyType")), {}),
        (encoded_wsdl(part("xs:string", "name") + part("xs:int", "queue")), {}),
    ],
    ids=[
        "empty-message",
        "explicit-body",
        "encoded-message-without-parts",
        "encoded-part-of-any-type",
        "encoded-message-with-configured-parts",
    ],
)
def test_nothing_to_negate(mode, document, kwargs):
    config = schemathesis.Config.from_dict(
        {"generation": {"mode": mode}, "parameters": {"body.name": "admin", "body.queue": 1}}
    )
    (result,) = schemathesis.soap.from_file(document, config=config).get_all_operations()
    operation = result.ok()
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE, **kwargs)
    error, message = {
        "negative": (SkipTest, "Impossible to generate negative test cases"),
        "all": (Unsatisfiable, "Unable to satisfy assumptions"),
    }[mode]
    with pytest.raises(error, match=message):
        generate_many(strategy, 1)


def test_negative_requests_name_unknown_derived_types():
    types = POINT + derived_type("Circle", "tns:Shape", sequence(DATE))
    # Most cases break something else.
    cases = negative_cases(load_operation(request_with(SHAPE, types)), 100)
    text = "\n".join(case.meta.phase.data.description for case in cases)
    assert re.search("global component '.*' not found", text), text


@pytest.mark.parametrize(
    ("key", "read"),
    [
        ("customer", lambda body: [body["customer"]]),
        ("amount.@currency", lambda body: [body["amount"]["@currency"]]),
        ("title.@lang", lambda body: [body["title"]["@lang"]]),
        ("item[*].sku", lambda body: [item["sku"] for item in body.get("item") or () if isinstance(item, dict)]),
    ],
    ids=["element", "attribute", "attribute-with-a-namespace", "list-item"],
)
def test_configured_values_are_sent_in_negative_requests(key, read):
    operation = load_with_parameters(wsdl_with(CONFIGURED_TYPES), {f"body.{key}": "EUR", "body.absent": 1})
    for case in negative_cases(operation, 20):
        values = read(case.body)
        assert values == ["EUR"] * len(values)
        assert "absent" not in case.body


@pytest.mark.parametrize(
    "parameters",
    [
        {"body.shape.@xsi:type": "Circle"},
        {"body.shape.@xsi:type": "Circle", "body.shape.side": 5},
        {"body.shape.side": 5, "body.shape.@xsi:type": "Circle"},
    ],
    ids=["type", "type-and-member-of-another", "member-of-another-and-type"],
)
def test_negative_requests_break_the_configured_type(parameters):
    operation = load_with_parameters(wsdl_with(request_with(SHAPE, SHAPES)), parameters)
    for case in negative_cases(operation, 30):
        shape = case.body.get("shape", {})
        assert shape.get("@xsi:type", "Circle") == "Circle"
        assert "side" not in shape
        assert case.meta.phase.data.description


def test_configured_header_is_sent_in_negative_requests():
    document = wsdl_with_headers(request_with(sequence(NUMBER)) + SESSION, 'element="tns:Session"')
    operation = load_with_parameters(document, {"body.$header.Session": {"x": 7}})
    for case in negative_cases(operation):
        (session,) = sent_headers(case)
        assert session.findtext("{urn:probe}x") == "7"


def test_hooks_see_negative_bodies():
    operation = load_operation(request_with(sequence(NUMBER, OPTIONAL_NUMBER.replace('"x"', '"y"'))))

    @operation.schema.hook
    def map_body(context, body):
        return {**body, "x": 1}

    cases = negative_cases(operation)
    # What the hook repaired is not sent.
    assert {case.body["x"] for case in cases} == {1}
    assert not any("/Request/x" in case.meta.phase.data.description for case in cases)


def test_negative_case_changed_after_generation():
    repeated = '<xs:element name="tag" type="xs:int" minOccurs="0" maxOccurs="2"/>'
    operation = load_operation(request_with(sequence(NUMBER, repeated)))
    (case, *_) = negative_cases(operation)
    case.body = {"x": "word", "y": [{"z": 1}, None]}
    assert case.meta.phase.data.description == (
        "- /Request/x: invalid value 'word' for xs:int\n"
        "- /Request: Unexpected child with tag '{urn:probe}y' at position 2."
    )
    assert sent_payload(case).findtext("{urn:probe}y/{urn:probe}z") == "1"
    # A list in place of one element and one value in place of a list, which XML does not tell apart.
    case.body = {"x": [1], "tag": 2}
    assert case.meta.generation.mode.is_positive
    payload = sent_payload(case)
    assert (payload.findtext("{urn:probe}x"), payload.findtext("{urn:probe}tag")) == ("1", "2")


def test_negative_case_with_a_serialized_body():
    operation = load_operation(request_with(sequence(NUMBER)))
    (case, *_) = negative_cases(operation)
    case.body = b"not XML"
    assert case.meta.generation.mode.is_positive
    assert case.as_transport_kwargs()["data"] == b"not XML"


def test_negative_case_without_a_body():
    (case, *_) = negative_cases(load_operation(request_with(sequence(NUMBER))))
    case.body = NOT_SET
    assert case.meta.generation.mode.is_positive


@pytest.mark.parametrize("headers", [(), ('element="tns:Session"',)], ids=["body", "body-and-header"])
def test_message_that_contains_itself(headers):
    operation = load_with_headers(request_with(sequence('<xs:element ref="tns:Request"/>', DATE)) + SESSION, *headers)
    with pytest.raises(Unsatisfiable, match="No value satisfies the schema of its request message"):
        generate_many(operation.as_strategy(), 1)


WORDS = simple_type("Words", restriction("xs:string", ("enumeration", "one")))


@pytest.mark.parametrize(
    ("types", "reason"),
    [
        (request_with("<xs:choice/>"), "`xs:choice` without elements"),
        (request_with(choice('<xs:any namespace="##other"/>')), "required `xs:any`"),
        (request_with(choice('<xs:element name="value" type="xs:ENTITY"/>')), "`xs:ENTITY`"),
        (request_with(choice('<xs:element name="value" type="xs:ENTITY"/>', maxOccurs="unbounded")), "`xs:ENTITY`"),
        (
            request_with(f'<xs:sequence minOccurs="2" maxOccurs="3">{numbers("a", "b")}</xs:sequence>'),
            "`xs:sequence` group that occurs at least 2 times",
        ),
        (
            request_with(choice(sequence(numbers("a", "b")), numbers("c"), minOccurs=2, maxOccurs=2)),
            "`xs:choice` group that occurs at least 2 times",
        ),
        (request_with(sequence("<xs:any/>")), "required `xs:any`"),
        (ABSTRACT + '<xs:element name="Request" type="tns:Shape"/>', "abstract type"),
        ('<xs:element name="Request" type="xs:string" abstract="true"/>', "abstract element"),
        (request_with('<xs:sequence/><xs:assert test="true()"/>'), "type with assertions"),
        (request_with('<xs:attribute name="value" type="xs:IDREF" use="required"/>'), "`xs:IDREF`"),
        (request_with(sequence('<xs:element name="value" type="xs:IDREFS"/>')), "`xs:IDREF`"),
        (request_with_value(restriction("xs:IDREF", ("enumeration", "a"))), "`enumeration` on `xs:IDREF`"),
        (request_with_value(restriction("xs:IDREFS", ("enumeration", "a"))), "`enumeration` on `xs:IDREF`"),
        (
            request_with_value(restriction("tns:Position", ("enumeration", "a")), POSITION),
            "`enumeration` on `xs:IDREF`",
        ),
        (request_with_value(restriction("xs:IDREF", ("pattern", "a+"))), "`pattern` on `xs:IDREF`"),
        (request_with_value(restriction("xs:ID", ("enumeration", "a"))), "`enumeration` on `xs:ID`"),
        (request_with_value(restriction("xs:QName", ("enumeration", "xs:int"))), "`enumeration` on `xs:QName`"),
        (request_with_value(restriction("xs:date", ("minInclusive", "2020-01-01"))), "`minInclusive` on `xs:date`"),
        (request_with_value(restriction("xs:duration", ("maxInclusive", "P1D"))), "`maxInclusive` on `xs:duration`"),
        (request_with_value(restriction("xs:ID", ("maxLength", "20"))), "`maxLength` on `xs:ID`"),
        (
            request_with(
                sequence('<xs:element name="value" type="tns:Alias"/>'),
                simple_type("Late", restriction("xs:date", ("minInclusive", "2020-01-01")))
                + simple_type("Alias", restriction("tns:Late")),
            ),
            "`minInclusive` on `xs:date`",
        ),
        (request_with_value(restriction("xs:NMTOKENS", ("pattern", "a b"))), "`pattern` on a list type"),
        (request_with_value(restriction("tns:Either", ("pattern", "[0-9]")), EITHER), "`pattern` on a union type"),
        (request_with_value('<xs:union memberTypes="xs:IDREF xs:ENTITY"/>'), "`xs:ENTITY`"),
        (
            request_with_value('<xs:union memberTypes="xs:IDREF xs:boolean"/>'),
            "`xs:IDREF`",
        ),
        (
            request_with_value('<xs:union memberTypes="xs:IDREF xs:language"/>'),
            "`xs:IDREF`",
        ),
        (
            request_with_value(
                '<xs:union memberTypes="xs:IDREF tns:Flags"/>',
                simple_type("Flags", '<xs:list itemType="tns:Flag"/>')
                + simple_type("Flag", '<xs:union memberTypes="xs:boolean xs:language"/>'),
            ),
            "`xs:IDREF`",
        ),
        (
            request_with_value('<xs:union memberTypes="xs:IDREF tns:Words"/>', WORDS),
            "`xs:IDREF`",
        ),
        (
            request_with_value(
                '<xs:union memberTypes="xs:IDREF tns:Code"/>',
                simple_type("Code", restriction("xs:string", ("pattern", "[a-z]{2}"))),
            ),
            "`xs:IDREF`",
        ),
        (
            request_with_value(restriction("xs:string", ("enumeration", "long"), ("maxLength", 1))),
            "enumeration without a valid value",
        ),
        (
            request_with_value('<xs:list itemType="tns:Words"/>', WORDS.replace('"one"', '"one two"')),
            "list of values with whitespace",
        ),
        (request_with_value(restriction("xs:NCName", ("maxLength", 0))), "length limits without a valid value"),
        (
            request_with_value(
                restriction("xs:decimal", ("fractionDigits", 1), ("minExclusive", "0.1"), ("maxExclusive", "0.2"))
            ),
            "number limits without a valid value",
        ),
        (
            request_with(sequence('<xs:element name="tag" type="xs:int" maxOccurs="9"/>')).replace(
                "</xs:element>",
                '<xs:unique name="tags"><xs:selector xpath="tns:tag"/><xs:field xpath="."/></xs:unique></xs:element>',
            ),
            "identity constraint",
        ),
        (
            request_with(
                sequence(
                    '<xs:element name="value" type="tns:Base"><xs:alternative test="@kind" type="tns:Base"/></xs:element>'
                ),
                '<xs:complexType name="Base"><xs:attribute name="kind"/></xs:complexType>',
            ),
            "type alternatives",
        ),
        (
            request_with(
                sequence(
                    f'<xs:element name="value" fixed="a"><xs:complexType mixed="true">{sequence(OPTIONAL_NUMBER)}'
                    "</xs:complexType></xs:element>"
                )
            ),
            "fixed value of mixed content",
        ),
        (
            request_with(sequence('<xs:element name="value" type="xs:QName" fixed="tns:a"/>')),
            "fixed value of `xs:QName`",
        ),
        (
            request_with(
                sequence('<xs:element name="value" type="tns:Name" fixed="tns:a"/>'),
                simple_type("Either", '<xs:union memberTypes="xs:int xs:QName"/>')
                + simple_content("Name", "extension", "tns:Either"),
            ),
            "fixed value of `xs:QName`",
        ),
        (
            request_with('<xs:attribute name="value" type="xs:IDREFS" fixed="a" use="required"/>'),
            "fixed value of `xs:IDREF`",
        ),
        # `Outer` needs `Inner`, which refers back to it and needs a type that cannot be generated.
        (
            request_with(
                sequence('<xs:element name="value" type="tns:Outer"/>'),
                ABSTRACT
                + complex_type("Outer", '<xs:element name="inner" type="tns:Inner"/>')
                + complex_type(
                    "Inner",
                    '<xs:element name="outer" type="tns:Outer" minOccurs="0"/><xs:element name="shape" type="tns:Shape"/>',
                ),
            ),
            "abstract type",
        ),
        (
            request_with(
                SHAPE,
                ABSTRACT
                + derived_type("Link", "tns:Shape", REFERENCE)
                + derived_type("Round", "tns:Shape", abstract="true"),
            ),
            "abstract type",
        ),
    ],
    ids=[
        "empty-choice",
        "choice-of-wildcards",
        "choice-of-unsupported",
        "repeated-choice-of-unsupported",
        "repeated-sequence",
        "repeated-choice-of-sequences",
        "wildcard",
        "abstract-type",
        "abstract-element",
        "assertions",
        "reference",
        "references",
        "reference-enumeration",
        "references-enumeration",
        "union-enumeration-of-references",
        "reference-pattern",
        "identifier-enumeration",
        "qualified-name-enumeration",
        "date-range",
        "duration-range",
        "identifier-length",
        "inherited-restriction",
        "list-pattern",
        "union-pattern",
        "union-of-unsupported",
        "union-of-references-and-booleans",
        "union-of-references-and-languages",
        "union-of-references-and-lists-of-names",
        "union-of-references-and-enumerated-names",
        "union-of-references-and-patterns-of-names",
        "contradicting-enumeration",
        "words-in-a-list",
        "contradicting-length",
        "contradicting-decimal-limits",
        "identity-constraint",
        "type-alternatives",
        "fixed-mixed-content",
        "fixed-qualified-name",
        "fixed-union-with-qualified-names",
        "fixed-references",
        "behind-linked-types",
        "abstract-type-without-a-supported-derived-one",
    ],
)
def test_unsupported_message_is_an_operation_error(types, reason):
    schema = schemathesis.soap.from_file(wsdl_with(types))
    (result,) = schema.get_all_operations()
    message = f"Schemathesis cannot generate requests for `Probe.Call`: unsupported {reason}"
    assert (result.err().label, result.err().message) == ("Probe.Call", message)
    assert schema.iter_schema_warnings() == []
    operation = schema["Probe"]["Call"]
    for use in (operation.as_strategy, operation.Case(body={}).as_transport_kwargs):
        with pytest.raises(InvalidSchema) as exc:
            use()
        assert exc.value.message == message


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('style="document"', 'style="rpc"', "rpc message part `parameters` declared with `element`"),
        (
            'element="tns:Request"/>',
            'element="tns:Request"/><wsdl:part name="second" element="tns:Request"/>',
            "document-style message with several body parts",
        ),
        ('element="tns:Request"', 'type="xs:int"', "document-style message part declared with `type`"),
    ],
    ids=["rpc-element", "several-parts", "document-type"],
)
def test_unsupported_message_parts_are_an_operation_error(old, new, reason):
    document = wsdl_with('<xs:element name="Request" type="xs:int"/>')
    assert old in document
    (result,) = schemathesis.soap.from_file(document.replace(old, new)).get_all_operations()
    assert result.err().message == f"Schemathesis cannot generate requests for `Probe.Call`: unsupported {reason}"


def test_optional_parts_that_are_never_generated_are_reported():
    types = request_with(
        sequence(
            '<xs:element name="item" type="tns:Item" maxOccurs="2"/>',
            '<xs:element name="broken" type="tns:Broken" minOccurs="0"/>',
            f'<xs:sequence minOccurs="0">{numbers("b")}<xs:any/></xs:sequence>',
            choice(ELEMENT_OF_AN_ABSTRACT_TYPE, numbers("c")),
        ),
        ABSTRACT
        + '<xs:complexType name="Item"><xs:attribute name="target" type="xs:IDREF"/></xs:complexType>'
        + complex_type(
            "Broken",
            '<xs:element name="hint" type="tns:Shape" minOccurs="0"/><xs:element name="shape" type="tns:Shape"/>',
        ),
    )
    schema = schemathesis.soap.from_file(wsdl_with(types))
    assert [(warning.operation_label, warning.message) for warning in schema.iter_schema_warnings()] == [
        ("Probe.Call", "`Item.@target` - `xs:IDREF` is not supported"),
        ("Probe.Call", "`Request.b` - required `xs:any` is not supported"),
        ("Probe.Call", "`Request.broken` - abstract type is not supported"),
        ("Probe.Call", "`Request.shape` - abstract type is not supported"),
    ]
    assert {tuple(sorted(case.body)) for case in generate_many(schema["Probe"]["Call"].as_strategy(), 10)} == {
        ("c", "item")
    }


SESSION = f'<xs:element name="Session"><xs:complexType>{sequence(NUMBER)}</xs:complexType></xs:element>'
LIMIT = '<xs:element name="Limit" type="xs:int"/>'
INPUT_BODY = '<wsdl:input><soap:body use="literal"/>'


def wsdl_with_headers(types, *parts, version="1.1", header='<soap:header message="tns:{message}" part="{part}"/>'):
    message = "".join(f'<wsdl:part name="part{index}" {part}/>' for index, part in enumerate(parts))
    headers = "".join(header.format(message="Headers", part=f"part{index}") for index in range(len(parts)))
    document = wsdl_with(types, version)
    for old, new in (
        ('<wsdl:message name="In">', f'<wsdl:message name="Headers">{message}</wsdl:message><wsdl:message name="In">'),
        (INPUT_BODY, INPUT_BODY.replace("<soap:body", f"{headers}<soap:body")),
    ):
        assert old in document
        document = document.replace(old, new)
    return document


def load_with_headers(types, *parts, **kwargs):
    return schemathesis.soap.from_file(wsdl_with_headers(types, *parts, **kwargs))["Probe"]["Call"]


def sent_headers(case, version="1.1"):
    envelope = ElementTree.fromstring(case.as_transport_kwargs()["data"])
    assert [child.tag for child in envelope][-1] == f"{{{ENVELOPES[version]}}}Body"
    return [child for header in envelope[:-1] for child in header]


@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_generated_headers_are_valid_for_the_schema(version):
    types = request_with(sequence(NUMBER)) + SESSION + LIMIT
    operation = load_with_headers(types, 'element="tns:Session"', 'element="tns:Limit"', version=version)
    elements = operation.definition.raw.input.parts[0].element.maps.elements
    seen = set()
    for case in generate_many(operation.as_strategy(), 50):
        headers = sent_headers(case, version)
        assert [error for header in headers for error in elements[header.tag].iter_errors(header)] == []
        assert {f"{{urn:probe}}{name}" for name in case.body.get("$header", {})} == {header.tag for header in headers}
        seen.add(tuple(header.tag.removeprefix("{urn:probe}") for header in headers))
    assert seen == {(), ("Session",), ("Limit",), ("Session", "Limit")}


@pytest.mark.parametrize(
    ("request_type", "body", "is_expected"),
    [
        (request_with(sequence(NUMBER)), {"x": 5}, lambda payload: payload[0].text == "5"),
        ('<xs:element name="Request" type="xs:int"/>', {"$value": 5}, lambda payload: payload.text == "5"),
        (
            '<xs:element name="Request" nillable="true"><xs:complexType/></xs:element>',
            {"$value": None},
            lambda payload: payload.get(XSI_NIL) == "true",
        ),
        (
            simple_content("Amount", "extension", "xs:int") + '<xs:element name="Request" type="tns:Amount"/>',
            {"$value": 5},
            lambda payload: payload.text == "5",
        ),
    ],
    ids=["object", "simple-type", "nil", "simple-content"],
)
def test_headers_are_sent_with_any_kind_of_body(request_type, body, is_expected):
    operation = load_with_headers(request_type + SESSION, 'element="tns:Session"')
    case = operation.Case(body={"$header": {"Session": {"x": 7}}, **body})
    ((number,),) = sent_headers(case)
    assert number.text == "7"
    assert is_expected(ElementTree.fromstring(case.as_transport_kwargs()["data"])[1][0])
    # The same body after a hook removes the headers.
    del case.body["$header"]
    assert sent_headers(case) == []
    assert is_expected(sent_payload(case))
    cases = generate_many(operation.as_strategy(), 30)
    assert {len(sent_headers(case)) for case in cases} == {0, 1}


def test_header_of_an_operation_with_an_empty_body():
    document = wsdl_with_headers(SESSION, 'element="tns:Session"')
    document = document.replace('<wsdl:part name="parameters" element="tns:Request"/>', "")
    operation = schemathesis.soap.from_file(document)["Probe"]["Call"]
    assert {len(sent_headers(case)) for case in generate_many(operation.as_strategy(), 30)} == {0, 1}


def test_header_from_the_message_of_the_body():
    # The body has only the other part.
    document = wsdl_with(request_with(sequence(NUMBER)) + SESSION)
    document = document.replace(
        'element="tns:Request"/>', 'element="tns:Request"/><wsdl:part name="session" element="tns:Session"/>'
    ).replace(INPUT_BODY, INPUT_BODY + '<soap:header message="tns:In" part="session"/>')
    operation = schemathesis.soap.from_file(document)["Probe"]["Call"]
    assert (
        operation.Case(body={"$header": {"Session": {"x": 7}}, "x": 5}).as_transport_kwargs()["data"].count(b"<x>") == 2
    )
    assert {len(sent_headers(case)) for case in generate_many(operation.as_strategy(), 30)} == {0, 1}


def test_header_of_a_binding_in_its_own_document(tmp_path):
    document = wsdl_with_headers(request_with(sequence(NUMBER)) + SESSION, 'element="tns:Session"')
    start, end = document.index("<wsdl:binding"), document.index("</wsdl:definitions>")
    root = document[: document.index("<wsdl:types>")]
    # Prefixes mean something only in the document that declares them.
    binding = document[start:end].replace("tns:", "p:")
    (tmp_path / "types.wsdl").write_text(document[:start] + document[end:])
    (tmp_path / "service.wsdl").write_text(
        root.replace("xmlns:tns=", "xmlns:p=")
        + f'<wsdl:import namespace="urn:probe" location="types.wsdl"/>{binding}</wsdl:definitions>'
    )
    operation = schemathesis.soap.from_path(tmp_path / "service.wsdl")["Probe"]["Call"]
    assert {len(sent_headers(case)) for case in generate_many(operation.as_strategy(), 30)} == {0, 1}


def test_headers_with_the_same_name():
    document = wsdl_with_headers(
        request_with(sequence(NUMBER)) + SESSION,
        'element="tns:Session"',
        'element="tns:Session"',
        'element="o:Session"',
    ).replace(
        "<wsdl:types>",
        '<wsdl:types><xs:schema targetNamespace="urn:other"><xs:element name="Session" type="xs:int"/></xs:schema>',
    )
    document = document.replace("<wsdl:definitions ", '<wsdl:definitions xmlns:o="urn:other" ')
    operation = schemathesis.soap.from_file(document)["Probe"]["Call"]
    headers = {tuple(sorted(case.body.get("$header", {}))) for case in generate_many(operation.as_strategy(), 30)}
    assert headers == {(), ("Session",), ("Session#2",), ("Session", "Session#2")}
    case = operation.Case(body={"$header": {"Session#2": 1, "Session": {"x": 2}}, "x": 3})
    assert [header.tag for header in sent_headers(case)] == ["{urn:probe}Session", "{urn:other}Session"]


def test_credentials_for_a_declared_header():
    operation = load_with_headers(request_with(sequence(NUMBER)) + SESSION, 'element="tns:Session"')

    @operation.schema.auth()
    class Session:
        def get(self, case, context):
            return 42

        def set(self, case, data, context):
            case.body["$header"] = {"Session": {"x": data}}

    for case in generate_many(operation.as_strategy(), 5):
        ((number,),) = sent_headers(case)
        assert number.text == "42"


def test_undeclared_header_is_an_error():
    case = load_with_headers(request_with(sequence(NUMBER)) + SESSION, 'element="tns:Session"').Case(
        body={"$header": {"Token": 1}, "x": 5}
    )
    with pytest.raises(SerializationError) as exc:
        case.as_transport_kwargs()
    assert str(exc.value) == (
        "Cannot write the request body of `Probe.Call`: `Token` is not a member of `$header`, which has ['Session']"
    )


@pytest.mark.parametrize(
    ("part", "header", "name", "reason"),
    [
        ('element="tns:Target"', {}, "Target", "abstract type"),
        ('type="xs:int"', {}, "part0", "header declared with `type`"),
        ('element="tns:Absent"', {}, "part0", "header with an undeclared element"),
        (
            'element="tns:Session"',
            {"header": '<soap:header message="tns:{message}" part="{part}" use="encoded"/>'},
            "Session",
            '`use="encoded"`',
        ),
        (
            'element="tns:Session"',
            {"header": '<soap:header message="tns:{message}" part="absent"/>'},
            "absent",
            "header with an undeclared part",
        ),
        (
            'element="tns:Session"',
            {"header": '<soap:header message="tns:Absent" part="{part}"/>'},
            "part0",
            "header with an undeclared part",
        ),
    ],
    ids=["type", "part-type", "element", "encoded", "part", "message"],
)
def test_unsupported_headers_are_left_out_and_reported(part, header, name, reason):
    types = request_with(sequence(NUMBER), ABSTRACT) + SESSION + '<xs:element name="Target" type="tns:Shape"/>'
    operation = load_with_headers(types, part, **header)
    assert [warning.message for warning in operation.schema.iter_schema_warnings()] == [
        f"`$header.{name}` - {reason} is not supported"
    ]
    assert {tuple(case.body) for case in generate_many(operation.as_strategy(), 10)} == {("x",)}


CONFIGURED_TYPES = request_with(
    sequence(
        '<xs:element name="customer" type="xs:string"/>',
        '<xs:element name="note" type="xs:string" minOccurs="0"/>',
        '<xs:element name="amount" type="tns:Amount"/>',
        '<xs:element name="item" type="tns:Item" maxOccurs="3"/>',
        '<xs:element name="extra" type="tns:Item" minOccurs="0" maxOccurs="3"/>',
        '<xs:element name="address" type="tns:Address\u8ba1" minOccurs="0" nillable="true"/>',
        '<xs:element name="unit" type="tns:Unit" fixed="kg"/>',
        '<xs:element name="title" type="tns:Title"/>',
        f'<xs:sequence minOccurs="0">{numbers("low", "high")}</xs:sequence>',
        choice(
            '<xs:element name="card" type="xs:string"/>',
            f"<xs:sequence>{numbers('bank', 'account')}</xs:sequence>",
            f'<xs:sequence>{numbers("voucher")}<xs:element name="code" type="xs:int" maxOccurs="2"/></xs:sequence>',
        ),
    ),
    '<xs:import namespace="http://www.w3.org/XML/1998/namespace"/>'
    + complex_type(
        "Item", '<xs:element name="sku" type="xs:string"/>', '<xs:element name="parent" type="tns:Item" minOccurs="0"/>'
    )
    + complex_type("Address\u8ba1", numbers("house"), '<xs:element name="city" type="xs:string"/>')
    + simple_content("Amount", "extension", "xs:int", '<xs:attribute name="currency" type="xs:string"/>')
    + simple_content("Unit", "extension", "xs:string", '<xs:attribute name="system" type="xs:string"/>')
    + '<xs:complexType name="Title"><xs:attribute name="kind" form="qualified"/><xs:attribute name="kind"/>'
    '<xs:attribute ref="xml:lang"/><xs:attribute name="lang" form="qualified" type="xs:language"/></xs:complexType>',
)


def load_with_parameters(document, parameters, **config):
    return schemathesis.soap.from_file(
        document, config=schemathesis.Config.from_dict({"parameters": parameters, **config})
    )["Probe"]["Call"]


def sent_bodies(operation):
    bodies = []
    for case in generate_many(operation.as_strategy(), 5):
        if case.body not in bodies:
            bodies.append(case.body)
    return bodies


@pytest.mark.parametrize(
    ("key", "value", "read"),
    [
        ("customer", "C-1001", lambda body: [body["customer"]]),
        ("note", "fixed", lambda body: [body["note"]]),
        ("amount.$value", 7, lambda body: [body["amount"]["$value"]]),
        ("amount.@currency", "EUR", lambda body: [body["amount"]["@currency"]]),
        ("item[*].sku", "S-1", lambda body: [item["sku"] for item in body["item"]]),
        ("item[*].parent.sku", "S-1", lambda body: [item["parent"]["sku"] for item in body["item"]]),
        ("item", [{"sku": "S-1"}, {"sku": "S-2"}], lambda body: [body["item"]]),
        ("address.city", "Brno", lambda body: [body["address"]["city"]]),
        ("unit.@system", "SI", lambda body: [body["unit"]["@system"]]),
        ("title.@kind", "short", lambda body: [body["title"]["@kind"]]),
        ("title.@kind#2", "long", lambda body: [body["title"]["@kind#2"]]),
        ("title.@lang", "cs", lambda body: [body["title"]["@lang"]]),
        ("low", 3, lambda body: [body["low"]]),
        ("card", "4111", lambda body: [body["card"]]),
        ("account", 5, lambda body: [body["account"]]),
        ("voucher", 5, lambda body: [body["voucher"]]),
    ],
)
def test_configured_values_are_sent_in_valid_messages(key, value, read):
    operation = load_with_parameters(wsdl_with(CONFIGURED_TYPES), {f"body.{key}": value})
    for case in generate_many(operation.as_strategy(), 10):
        values = read(case.body)
        assert values == [value] * len(values)
    valid_payloads(operation)


@pytest.mark.parametrize("name", ["extra[*].sku", "code[*]"], ids=["optional-list", "list-in-a-choice"])
def test_configured_list_items_do_not_add_the_list(name):
    key = name.partition("[")[0]
    operation = load_with_parameters(wsdl_with(CONFIGURED_TYPES), {f"body.{name}": 5})
    bodies = [case.body for case in generate_many(operation.as_strategy(), 40)]
    assert {key in body for body in bodies} == {True, False}
    items = [item for body in bodies for item in body.get(key, [])]
    assert items == [5 if key == "code" else {**item, "sku": 5} for item in items]


@pytest.mark.parametrize(
    "key", ["absent", "customer.name", "customer[*]", "amount.absent", "item.sku", "$group7", "$header.Session.x"]
)
def test_configured_value_without_a_place_in_the_message_is_not_sent(key):
    operation = load_with_parameters(wsdl_with(CONFIGURED_TYPES), {f"body.{key}": "fixed"})
    valid_payloads(operation)
    assert not any(b"fixed" in case.as_transport_kwargs()["data"] for case in generate_many(operation.as_strategy(), 5))


SHAPES = (
    POINT
    + derived_type("Circle", "tns:Shape", sequence(numbers("radius")))
    + derived_type("Square", "tns:Shape", sequence(numbers("side")))
)


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ({"@xsi:type": "Circle"}, ("Circle", None)),
        ({"@xsi:type": "Circle", "radius": 5}, ("Circle", "5")),
        ({"radius": 5, "@xsi:type": "Circle"}, ("Circle", "5")),
        # A type decides which members have a place.
        ({"@xsi:type": "Circle", "side": 5}, ("Circle", None)),
        ({"side": 5, "@xsi:type": "Circle"}, ("Circle", None)),
    ],
    ids=["type", "type-first", "member-first", "type-and-member-of-another", "member-of-another-and-type"],
)
@pytest.mark.parametrize(
    "types",
    [SHAPES, SHAPES.replace("<xs:complexType", '<xs:complexType abstract="true"', 1)],
    ids=["concrete", "abstract"],
)
@pytest.mark.parametrize("name", ["shape", "shape[*]"], ids=["element", "list"])
def test_configured_type_is_the_only_one_sent(name, types, parameters, expected):
    content = SHAPE if name == "shape" else sequence('<xs:element name="shape" type="tns:Shape" maxOccurs="3"/>')
    operation = load_with_parameters(
        wsdl_with(request_with(content, types)), {f"body.{name}.{key}": value for key, value in parameters.items()}
    )
    type_name, radius = expected
    for payload in valid_payloads(operation, 20):
        for shape in payload:
            assert shape.get(XSI_TYPE) == f"type:{type_name}"
            assert radius in (None, shape.findtext("{urn:probe}radius"))


@pytest.mark.parametrize("keys", [("@xsi:type", "shape.@xsi:type"), ("shape.@xsi:type", "@xsi:type")])
def test_configured_type_of_an_element_goes_before_types_inside_it(keys):
    types = SHAPES + derived_type("Frame", "tns:Shape", SHAPE)
    parameters = {f"body.shape.{key}": "Circle" for key in keys}
    operation = load_with_parameters(wsdl_with(request_with(SHAPE, types)), parameters)
    assert types_of(generate_many(operation.as_strategy(), 10)) == {"Circle"}


@pytest.mark.parametrize("name", ["Triangle", "Shape", 5], ids=["unknown", "declared", "not-a-name"])
def test_configured_type_that_the_element_cannot_name_is_not_sent(name):
    operation = load_with_parameters(wsdl_with(request_with(SHAPE, SHAPES)), {"body.shape.@xsi:type": name})
    assert types_of(generate_many(operation.as_strategy(), 50)) == {None, "Circle", "Square"}


def test_configured_value_is_sent_even_if_its_type_does_not_allow_it():
    operation = load_with_parameters(wsdl_with(request_with(sequence(NUMBER))), {"body.x": "many"})
    assert {sent_payload(case)[0].text for case in generate_many(operation.as_strategy(), 3)} == {"many"}


@pytest.mark.parametrize(
    ("key", "read"),
    [
        ("unit", lambda payload: payload.findtext("{urn:probe}unit")),
        ("size.$value", lambda payload: payload.findtext("{urn:probe}size")),
        ("size.@system", lambda payload: payload.find("{urn:probe}size").get("system")),
    ],
    ids=["element", "text", "attribute"],
)
def test_configured_value_replaces_a_fixed_one(key, read):
    system = '<xs:attribute name="system" type="xs:string" fixed="SI"/>'
    types = simple_content("Size", "extension", "xs:string", system)
    content = sequence(
        '<xs:element name="unit" type="xs:string" fixed="kg"/>', '<xs:element name="size" type="tns:Size" fixed="big"/>'
    )
    operation = load_with_parameters(wsdl_with(request_with(content, types)), {f"body.{key}": "other"})
    assert {read(sent_payload(case)) for case in generate_many(operation.as_strategy(), 5)} == {"other"}


def test_configured_value_of_an_operation_wins_over_the_global_one():
    operation = load_with_parameters(
        wsdl_with(request_with(sequence(NUMBER, OPTIONAL_NUMBER.replace('"x"', '"z"')))),
        {"body.x": 1, "body.z": 2},
        operations=[{"include-name": "Probe.Call", "parameters": {"body.x": 3}}],
    )
    assert sent_bodies(operation) == [{"x": 3, "z": 2}]


def test_hooks_receive_configured_values():
    operation = load_with_parameters(wsdl_with(request_with(sequence(NUMBER))), {"body.x": 1})

    @operation.schema.hook
    def map_body(context, body):
        return {"x": body["x"] + 1}

    assert sent_bodies(operation) == [{"x": 2}]


@pytest.mark.parametrize(
    "request_type",
    [
        request_with(sequence(NUMBER)),
        '<xs:element name="Request" type="xs:int"/>',
        '<xs:element name="Request" nillable="true"><xs:complexType/></xs:element>',
        simple_content("Amount", "extension", "xs:int") + '<xs:element name="Request" type="tns:Amount"/>',
    ],
    ids=["object", "simple-type", "nil", "simple-content"],
)
def test_configured_header_is_sent_with_any_kind_of_body(request_type):
    session = f'<xs:element name="Session"><xs:complexType>{sequence(NUMBER, DATE)}</xs:complexType></xs:element>'
    document = wsdl_with_headers(request_type + session + LIMIT, 'element="tns:Session"', 'element="tns:Limit"')
    operation = load_with_parameters(document, {"body.$header.Session.x": 7})
    declarations = operation.definition.raw.input.parts[0].element.maps.elements
    for case in generate_many(operation.as_strategy(), 10):
        session, *_ = sent_headers(case)
        assert session[0].text == "7"
        payload = ElementTree.fromstring(case.as_transport_kwargs()["data"])[1][0]
        for element in (session, payload):
            assert [str(error.reason) for error in declarations[element.tag].iter_errors(element)] == []


def test_configured_values_for_an_operation_with_an_empty_body():
    document = wsdl_with_headers(SESSION, 'element="tns:Session"')
    document = document.replace('<wsdl:part name="parameters" element="tns:Request"/>', "")
    # Values for the whole service also name elements that only its other operations have.
    operation = load_with_parameters(document, {"body.$header.Session": {"x": 7}, "body.customer": 1})
    assert sent_bodies(operation) == [{"$header": {"Session": {"x": 7}}}]


HEADERS_HINT = "Set message values with `body.<path>` keys and HTTP headers with `headers`"
TYPE_DICTIONARY = {"generation": {"dictionaries": {"string": {"dictionary": "names", "probability": 0.5}}}}


@pytest.mark.parametrize("is_operation", [False, True], ids=["project", "operation"])
@pytest.mark.parametrize(
    ("settings", "message"),
    [
        *(
            ({"parameters": {key: 1}}, f"`{key}` in `[parameters]` has no effect on SOAP operations. {HEADERS_HINT}")
            for key in ("path.id", "query.limit", "cookie.sid", "header.X-Tenant", "customer")
        ),
        (
            {"parameters": {"body.x": {"dictionary": "names"}}},
            "Dictionaries have no effect on SOAP operations. Set `body.x` to a fixed value",
        ),
        *(
            (settings, "Dictionaries have no effect on SOAP operations. Remove `generation.dictionaries`")
            for settings in (
                TYPE_DICTIONARY,
                {"phases": {"fuzzing": TYPE_DICTIONARY}},
                {"phases": {"stateful": TYPE_DICTIONARY}},
            )
        ),
    ],
    ids=[
        "path",
        "query",
        "cookie",
        "header",
        "bare",
        "dictionary",
        "type-wide",
        "type-wide-fuzzing",
        "type-wide-stateful",
    ],
)
def test_settings_without_effect_are_an_error(settings, message, is_operation):
    if is_operation:
        settings = {"operations": [{"include-name": "Probe.Call", **settings}]}
    config = schemathesis.Config.from_dict({"dictionaries": {"names": {"values": ["a"]}}, **settings})
    with pytest.raises(IncorrectUsage) as exc:
        schemathesis.soap.from_file(wsdl_with(request_with(sequence(NUMBER))), config=config)
    assert str(exc.value) == message


OPENAPI_AUTH = {"openapi": {"Token": {"bearer": "secret"}}}
DYNAMIC_AUTH = {"dynamic": {"openapi": {"Token": {"path": "/login", "extract_selector": "/token"}}}}


@pytest.mark.parametrize("auth", [OPENAPI_AUTH, DYNAMIC_AUTH], ids=["static", "dynamic"])
def test_open_api_credentials_are_an_error(auth):
    with pytest.raises(IncorrectUsage) as exc:
        schemathesis.soap.from_file(
            wsdl_with(request_with(sequence(NUMBER))), config=schemathesis.Config.from_dict({"auth": auth})
        )
    assert str(exc.value) == (
        "`[auth.openapi]` and `[auth.dynamic.openapi]` have no effect on SOAP operations. "
        "Set credentials with `headers`, `[auth.basic]`, `[auth.ws_security]` or a `body.$header.<path>` key in `[parameters]`"
    )


def test_config_shared_with_other_projects():
    shared = {
        "auth": OPENAPI_AUTH,
        "parameters": {"query.limit": 1},
        "operations": [{"include-path": "/users", "parameters": {"path.id": 1}}],
    }
    document = wsdl_with(request_with(sequence(NUMBER)))

    def load(title, parameters):
        config = {**shared, "project": [{"title": title, "parameters": parameters}]}
        return schemathesis.soap.from_file(document, config=schemathesis.Config.from_dict(config))["Probe"]["Call"]

    assert sent_bodies(load("Probe", {"body.x": 7})) == [{"x": 7}]
    assert sent_bodies(load("Users API", {"path.id": 7}))
    with pytest.raises(IncorrectUsage, match="`path.id` in `\\[parameters\\]` has no effect on SOAP operations"):
        load("Probe", {"path.id": 7})


def test_shrinks_to_minimal_request():
    operation = load_operation(request_with(sequence('<xs:element name="tag" type="xs:int" maxOccurs="9"/>', DATE)))
    found = []

    # Shrinking needs a failing example first.
    with pytest.raises(AssertionError):

        @run_given(operation.as_strategy(), max_examples=50, derandomize=True, phases=[Phase.generate, Phase.shrink])
        def check(case):
            if len(case.body["tag"]) > 1:
                found.append(case.body)
                raise AssertionError

    assert found[-1] == {"tag": [0, 0], "y": "2000-01-01"}


@pytest.fixture
def login():
    return RequiredLogin(username="alice & co", password="p&ss<w\u00f6rd>")


def load_with_login(login, document, **config):
    config = schemathesis.Config.from_dict({"auth": login.config, **config})
    return schemathesis.soap.from_file(document, config=config)


@pytest.mark.parametrize("password_type", ["text", "digest"])
@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_ws_security_login_follows_the_username_token_profile(login, version, password_type):
    login.password_type = password_type
    schema = load_with_login(login, calculator_wsdl(ADDRESS, version))
    (security,) = sent_headers(schema["Calculator"]["Add"].Case(body={"scale": 1}), version)
    assert (security.tag, security.attrib) == (
        f"{{{WSSE}}}Security",
        {f"{{{ENVELOPES[version]}}}mustUnderstand": "1"},
    )
    (token,) = security
    _, password, nonce, created = token
    assert (token.tag, [(element.tag, element.attrib) for element in token]) == (
        f"{{{WSSE}}}UsernameToken",
        [
            (f"{{{WSSE}}}Username", {}),
            (f"{{{WSSE}}}Password", {"Type": PASSWORD_TYPES[password_type]}),
            (f"{{{WSSE}}}Nonce", {"EncodingType": BASE64_BINARY}),
            (f"{{{WSU}}}Created", {}),
        ],
    )
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", created.text)
    expected = login.password
    if password_type == "digest":
        expected = password_digest(nonce.text, created.text, login.password)
    assert password.text == expected


def sent_nonce(response):
    return ElementTree.fromstring(response.request.body).findtext(f".//{{{WSSE}}}Nonce")


def assert_calls_are_accepted(login, schema):
    operation = schema["Calculator"]["Add"]
    for case in generate_many(operation.as_strategy(), 5):
        before = (dict(case.body), hash(case), case.as_curl_command())
        responses = [case.call(), case.call()]
        assert [response.status_code for response in responses] == [200, 200]
        assert [sent_nonce(response) for response in responses] == login.nonces[-2:]
        assert (dict(case.body), hash(case), case.as_curl_command()) == before
    assert set(login.outcomes) == {"accepted"}


@pytest.mark.parametrize("password_type", ["text", "digest"])
def test_ws_security_login_is_new_for_every_call_to_a_service(ctx, login, password_type):
    login.password_type = password_type
    server = ctx.soap.serve(login.protect(calculator()))
    config = schemathesis.Config.from_dict({"auth": login.config})
    assert_calls_are_accepted(login, schemathesis.soap.from_url(server.wsdl_url, config=config))


def test_ws_security_login_is_new_for_every_call_to_a_wsgi_application(login):
    config = schemathesis.Config.from_dict({"auth": login.config})
    app = login.protect(calculator()).server
    assert_calls_are_accepted(login, schemathesis.soap.from_wsgi("/soap?wsdl", app, config=config))


def test_ws_security_login_is_new_for_every_call_to_an_asgi_application(login):
    app = FastAPI()

    @app.get("/soap")
    def wsdl():
        return PlainTextResponse(calculator_wsdl("http://localhost/soap"), media_type="text/xml")

    @app.post("/soap")
    async def soap(request: Request):
        is_accepted = login.check(await request.body()) is not None
        return PlainTextResponse("", status_code=200 if is_accepted else 500)

    config = schemathesis.Config.from_dict({"auth": login.config})
    assert_calls_are_accepted(login, schemathesis.soap.from_asgi("/soap?wsdl", app, config=config))


def test_ws_security_login_is_new_for_every_retry(ctx, login):
    service = calculator()
    calls = itertools.count()

    @service.server.before_request
    def drop_first_call():
        if request.method == "POST" and next(calls) == 0:
            request.environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)

    server = ctx.soap.serve(login.protect(service))
    config = schemathesis.Config.from_dict({"auth": login.config, "request-retries": 1})
    schema = schemathesis.soap.from_url(server.wsdl_url, config=config)
    case = schema["Calculator"]["Add"].Case(body={"pair": {"left": 1, "right": 2}, "scale": 3})
    assert case.call().status_code == 200
    assert login.outcomes == ["accepted", "accepted"]


@pytest.fixture
def call_over_socket():
    # Calls a service that handles raw connections, and counts them.
    listener = socket.create_server(("127.0.0.1", 0))
    accepted = []

    def start(handle):
        def serve(connection):
            accepted.append(connection)
            with connection:
                handle(connection)

        accept_connections(listener, serve)
        case = schemathesis.soap.from_file(calculator_wsdl(ADDRESS))["Calculator"]["Add"].Case(body={"scale": 1})
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}/soap"
        return lambda session, timeout: case.call(base_url=base_url, session=session, timeout=timeout), accepted

    yield start
    listener.close()


ENVELOPE = f'<soap:Envelope xmlns:soap="{ENVELOPES["1.1"]}"><soap:Body/></soap:Envelope>'.encode()
CHUNKED_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/xml\r\nTransfer-Encoding: chunked\r\n\r\n"


def read_request(connection):
    with connection.makefile("rb") as stream:
        head = b"".join(iter(stream.readline, b"\r\n")) if stream.peek(1) else b""
        return bool(head) and bool(stream.read(int(re.search(rb"(?i)content-length: (\d+)", head).group(1))))


def http_chunk(content):
    return b"%x\r\n%s\r\n" % (len(content), content)


def test_envelope_of_a_response_left_open(call_over_socket):
    def handle(connection):
        read_request(connection)
        connection.sendall(CHUNKED_HEAD + http_chunk(ENVELOPE[:40]))
        connection.sendall(http_chunk(ENVELOPE[40:]))
        # Stays open until the client leaves. The first call leaves after its timeout.
        connection.settimeout(10)
        try:
            connection.recv(1)
        except TimeoutError:
            connection.sendall(http_chunk(ENVELOPE) + http_chunk(b""))

    call, accepted = call_over_socket(handle)
    with requests.Session() as session:
        assert [call(session, timeout).content for timeout in (3, 30, 30)] == [ENVELOPE] * 3
    assert len(accepted) == 3


def test_unfinished_envelope_of_a_response_left_open_is_a_timeout(call_over_socket):
    def handle(connection):
        read_request(connection)
        connection.sendall(CHUNKED_HEAD + http_chunk(ENVELOPE[:40]))
        connection.recv(1)

    call, _ = call_over_socket(handle)
    with requests.Session() as session, pytest.raises(requests.ReadTimeout):
        call(session, 0.5)


def test_finished_chunked_responses_keep_the_connection(call_over_socket):
    def handle(connection):
        while read_request(connection):
            connection.sendall(CHUNKED_HEAD + http_chunk(ENVELOPE) + http_chunk(b"junk") + http_chunk(b""))

    call, accepted = call_over_socket(handle)
    with requests.Session() as session:
        assert [call(session, 5).content for _ in range(3)] == [ENVELOPE + b"junk"] * 3
    assert len(accepted) == 1


def test_ws_security_login_with_http_credentials(ctx, login):
    # A service can sit behind a proxy with a login of its own.
    service = calculator()
    received = []

    @service.server.before_request
    def record():
        if request.method == "POST":
            received.append((request.authorization.username, request.headers["X-Length"]))

    server = ctx.soap.serve(login.protect(service))
    config = schemathesis.Config.from_dict(
        {"auth": {**login.config, "basic": {"username": "proxy", "password": "secret"}}}
    )
    operation = schemathesis.soap.from_url(server.wsdl_url, config=config)["Calculator"]["Add"]
    (case,) = generate_many(operation.as_strategy(), 1)

    def sign(request):
        request.headers["X-Length"] = str(len(request.body))
        return request

    response = case.call(auth=sign)
    assert login.outcomes == ["accepted"]
    assert received == [("proxy", str(len(response.request.body)))]


@pytest.mark.parametrize(
    ("body", "kwargs"),
    [(b"<raw/>", {}), ({"scale": 1}, {"data": b"<raw/>"}), ({"scale": 1}, {"auth": None})],
    ids=["raw-body", "body-of-the-call", "no-auth"],
)
@pytest.mark.parametrize("load", [schemathesis.soap.from_url, schemathesis.soap.from_wsgi], ids=["network", "wsgi"])
def test_requests_without_the_configured_ws_security_login(ctx, login, load, body, kwargs):
    config = schemathesis.Config.from_dict({"auth": login.config})
    app = Flask("echo")

    @app.route("/soap", methods=["GET", "POST"])
    def soap():
        if request.method == "GET":
            return Response(calculator_wsdl(request.base_url), content_type="text/xml")
        return Response(request.get_data())

    if load is schemathesis.soap.from_wsgi:
        schema = load("/soap?wsdl", app, config=config)
    else:
        schema = load(ctx.soap.serve(SoapApp(server=app)).wsdl_url, config=config)
    response = schema["Calculator"]["Add"].Case(body=body).call(**kwargs)
    assert response.request.body == response.content
    assert (response.content == b"<raw/>", b"Security" in response.content) == ("auth" not in kwargs, False)


def test_ws_security_login_of_one_operation(login):
    other = RequiredLogin(username="bob", password="secret", password_type="text")
    schema = load_with_login(
        login,
        two_port_calculator_wsdl(ADDRESS, f"{ADDRESS}2"),
        operations=[{"include-name": "Calculator.SecondPort.Add", "auth": other.config}],
    )
    users = {
        label: sent_headers(schema.find_operation_by_label(label).Case(body={"scale": 1}))[0][0][0].text
        for label in ("Calculator.CalculatorPort.Add", "Calculator.SecondPort.Add")
    }
    assert users == {"Calculator.CalculatorPort.Add": login.username, "Calculator.SecondPort.Add": "bob"}


@pytest.fixture
def declared_security():
    # A `Security` header of the WSDL, next to one with the same local name that has nothing to do with WS-Security.
    document = wsdl_with_headers(
        request_with(sequence(NUMBER)) + '<xs:element name="Security" type="xs:int"/>' + SESSION,
        'element="tns:Security"',
        'element="wsse:Security"',
        'element="tns:Session"',
    )
    declaration = (
        '<xs:element name="Security"><xs:complexType><xs:attribute name="actor"/></xs:complexType></xs:element>'
    )
    document = document.replace(
        "<wsdl:types>", f'<wsdl:types><xs:schema targetNamespace="{WSSE}">{declaration}</xs:schema>'
    )
    return document.replace("<wsdl:definitions ", f'<wsdl:definitions xmlns:wsse="{WSSE}" ')


@pytest.mark.parametrize("mode", list(GenerationMode))
def test_ws_security_login_replaces_generated_values_of_the_declared_header(login, declared_security, mode):
    operation = load_with_login(login, declared_security)["Probe"]["Call"]
    cases = generate_many(operation.as_strategy(generation_mode=mode), 30)
    keys = {key for case in cases for key in case.body.get("$header", {})}
    assert keys == {"Security", "Session"}
    for case in cases:
        headers = [header.tag for header in sent_headers(case)]
        assert headers.count(f"{{{WSSE}}}Security") == 1
        assert len(headers) == len(case.body.get("$header", {})) + 1


@pytest.mark.parametrize("load", [schemathesis.soap.from_url, schemathesis.soap.from_wsgi], ids=["network", "wsgi"])
def test_ws_security_login_for_a_body_that_does_not_fit_the_message(ctx, login, load):
    config = schemathesis.Config.from_dict({"auth": login.config})
    service = calculator()
    if load is schemathesis.soap.from_wsgi:
        schema = load("/soap?wsdl", service.server, config=config)
    else:
        schema = load(ctx.soap.serve(service).wsdl_url, config=config)
    with pytest.raises(SerializationError, match="`absent` is not a member of `Add`"):
        schema["Calculator"]["Add"].Case(body={"absent": 1}).call()


def test_ws_security_header_set_by_the_user_is_kept(login, declared_security):
    operation = load_with_login(login, declared_security)["Probe"]["Call"]
    (security,) = sent_headers(operation.Case(body={"$header": {"Security#2": {"@actor": "me"}}, "x": 5}))
    assert (security.tag, security.attrib, len(security)) == (f"{{{WSSE}}}Security", {"actor": "me"}, 0)


def test_ws_security_header_with_a_configured_value_is_kept(login, declared_security):
    operation = load_with_parameters(declared_security, {"body.$header.Security#2.@actor": "me"}, auth=login.config)
    for case in generate_many(operation.as_strategy(), 5):
        (security,) = (header for header in sent_headers(case) if header.tag == f"{{{WSSE}}}Security")
        assert (security.attrib, len(security)) == ({"actor": "me"}, 0)


def test_shrinks_to_the_simplest_type_that_fails():
    types = "".join(derived_type(name, "tns:Shape", sequence(numbers(*name))) for name in ("wyz", "y", "yz"))
    operation = load_operation(request_with(SHAPE, POINT + types))

    def shrunk(fails):
        found = []
        with pytest.raises(AssertionError):

            @run_given(
                operation.as_strategy(), max_examples=50, derandomize=True, phases=[Phase.generate, Phase.shrink]
            )
            def check(case):
                if fails(case.body["shape"]):
                    found.append(case.body)
                    raise AssertionError

        return found[-1]

    assert shrunk(lambda shape: shape["x"] >= 0) == {"shape": {"x": 0}}
    assert shrunk(lambda shape: "y" in shape) == {"shape": {"@xsi:type": "y", "x": 0, "y": 0}}
