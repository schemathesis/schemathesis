from decimal import Decimal

import pytest
import requests
import xmlschema
from hypothesis import Phase
from hypothesis.errors import Unsatisfiable

import schemathesis
from schemathesis.core.errors import IncorrectUsage, InvalidSchema
from schemathesis.core.result import Err, Ok
from test.apps.catalog.soap.orders import ENVELOPES, ORDERS_XSD, calculator_wsdl, orders_wsdl
from test.utils import run_given

ADDRESS = "http://127.0.0.1:1/soap"
ORDERS = xmlschema.XMLSchema(ORDERS_XSD)
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


def generate_many(strategy, count):
    collected = []

    @run_given(strategy, max_examples=count, derandomize=True, phases=[Phase.generate])
    def collect(value):
        collected.append(value)

    return collected


def wsdl_with(types: str, element: str = "Request") -> str:
    return f"""<wsdl:definitions name="Probe" targetNamespace="urn:probe" xmlns:tns="urn:probe"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
  <wsdl:types><xs:schema targetNamespace="urn:probe" elementFormDefault="qualified">{types}</xs:schema></wsdl:types>
  <wsdl:message name="In"><wsdl:part name="parameters" element="tns:{element}"/></wsdl:message>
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


def sent_payload(case, version="1.1"):
    kwargs = case.as_transport_kwargs()
    envelope = xmlschema.XMLResource(kwargs["data"], defuse="always").root
    assert envelope.tag == f"{{{ENVELOPES[version]}}}Envelope"
    (body,) = envelope
    assert body.tag == f"{{{ENVELOPES[version]}}}Body"
    (payload,) = body
    return payload, kwargs


@pytest.mark.parametrize("version", ["1.1", "1.2"])
@pytest.mark.parametrize("name", ["CreateOrder", "GetOrder", "GetCustomer", "CancelOrder"])
def test_generated_requests_are_valid_for_the_schema(version, name):
    schema = schemathesis.soap.from_file(orders_wsdl(ADDRESS, version))
    operation = schema["Orders"][name]
    for case in generate_many(operation.as_strategy(), 30):
        payload, kwargs = sent_payload(case, version)
        assert payload.tag == f"{{urn:orders}}{name}"
        assert [str(error.reason) for error in ORDERS.iter_errors(payload)] == [], kwargs["data"]
        if version == "1.1":
            assert kwargs["headers"]["SOAPAction"] == f'"urn:orders/{name}"'
            assert kwargs["headers"]["Content-Type"] == "text/xml; charset=utf-8"
        else:
            assert "SOAPAction" not in kwargs["headers"]
            assert (
                kwargs["headers"]["Content-Type"] == f'application/soap+xml; charset=utf-8; action="urn:orders/{name}"'
            )


def test_nil_empty_and_omitted_elements_are_generated():
    schema = schemathesis.soap.from_file(orders_wsdl(ADDRESS))
    seen = set()
    for case in generate_many(schema["Orders"]["GetOrder"].as_strategy(), 100):
        payload, _ = sent_payload(case)
        note = payload.find("{urn:orders}note")
        if note is None:
            seen.add("omitted")
        elif note.get(XSI_NIL) == "true":
            seen.add("nil")
        elif not note.text:
            seen.add("empty")
        else:
            seen.add("text")
    assert seen == {"omitted", "nil", "empty", "text"}


def test_rpc_literal_request():
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS))
    for case in generate_many(schema["Calculator"]["Add"].as_strategy(), 20):
        payload, _ = sent_payload(case)
        assert payload.tag == "{urn:calculator}Add"
        pair, scale = payload
        assert [pair.tag, scale.tag] == ["pair", "scale"]
        assert [member.tag for member in pair] == ["left", "right"]
        assert -(2**31) <= int(pair[0].text) < 2**31
        assert -(2**15) <= int(scale.text) < 2**15


def test_rpc_request_without_a_namespace():
    schema = schemathesis.soap.from_file(calculator_wsdl(ADDRESS).replace(' namespace="urn:calculator"/>', "/>"))
    payload, _ = sent_payload(schema["Calculator"]["Add"].Case(body={"scale": 2}))
    assert payload.tag == "Add"
    assert [child.tag for child in payload] == ["scale"]


TYPES = """
<xs:simpleType name="Tags"><xs:list itemType="xs:NMTOKEN"/></xs:simpleType>
<xs:simpleType name="Short"><xs:restriction base="xs:string"><xs:maxLength value="2"/></xs:restriction></xs:simpleType>
<xs:simpleType name="Alias"><xs:restriction base="tns:Short"/></xs:simpleType>
<xs:simpleType name="FewTags"><xs:restriction base="tns:Tags"><xs:maxLength value="1"/></xs:restriction></xs:simpleType>
<xs:simpleType name="OneTag"><xs:restriction base="tns:FewTags"/></xs:simpleType>
<xs:simpleType name="Amount"><xs:restriction base="xs:decimal">
  <xs:totalDigits value="6"/><xs:fractionDigits value="2"/><xs:minExclusive value="0"/>
</xs:restriction></xs:simpleType>
<xs:simpleType name="Code"><xs:restriction base="xs:token">
  <xs:pattern value="\\i\\c{1,4}"/><xs:pattern value="\\d{3}\\s?\\w+"/><xs:maxLength value="8"/>
</xs:restriction></xs:simpleType>
<xs:simpleType name="Level"><xs:union memberTypes="xs:unsignedByte"><xs:simpleType>
  <xs:restriction base="xs:string"><xs:enumeration value="low"/><xs:enumeration value="high"/></xs:restriction>
</xs:simpleType></xs:union></xs:simpleType>
<xs:complexType name="Money"><xs:simpleContent><xs:extension base="tns:Amount">
  <xs:attribute name="currency" use="required"><xs:simpleType>
    <xs:restriction base="xs:string"><xs:length value="3"/></xs:restriction>
  </xs:simpleType></xs:attribute>
</xs:extension></xs:simpleContent></xs:complexType>
<xs:complexType name="Base"><xs:sequence><xs:element name="id" type="xs:ID"/></xs:sequence></xs:complexType>
<xs:complexType name="Node"><xs:complexContent><xs:extension base="tns:Base"><xs:sequence>
  <xs:element name="money" type="tns:Money" form="unqualified"/>
  <xs:choice minOccurs="0" maxOccurs="3">
    <xs:element name="code" type="tns:Code"/>
    <xs:sequence><xs:element name="level" type="tns:Level"/><xs:element name="tags" type="tns:Tags"/></xs:sequence>
  </xs:choice>
  <xs:element name="child" type="tns:Node" minOccurs="0" maxOccurs="2"/>
  <xs:element name="stamp" type="xs:dateTime" nillable="true"/>
  <xs:element name="span" type="xs:duration"/>
  <xs:element name="ratio" type="xs:float"/>
  <xs:element name="blob" type="xs:base64Binary"/>
  <xs:element name="hex" type="xs:hexBinary"/>
  <xs:element name="time" type="xs:time"/>
  <xs:element name="year" type="xs:gYear"/>
  <xs:element name="link" type="xs:anyURI"/>
  <xs:element name="alias" type="tns:Alias"/>
  <xs:element name="tag" type="tns:OneTag"/>
  <xs:any minOccurs="0" processContents="lax"/>
</xs:sequence><xs:attribute ref="xml:lang"/><xs:anyAttribute/></xs:extension></xs:complexContent></xs:complexType>
<xs:element name="Request" type="tns:Node"/>
"""


def test_generated_requests_are_valid_for_less_common_constructs():
    document = wsdl_with('<xs:import namespace="http://www.w3.org/XML/1998/namespace"/>' + TYPES)
    schema = schemathesis.soap.from_file(document)
    validator = xmlschema.XMLSchema(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:tns="urn:probe" targetNamespace="urn:probe" '
        'elementFormDefault="qualified"><xs:import namespace="http://www.w3.org/XML/1998/namespace"/>'
        f"{TYPES}</xs:schema>"
    )
    seen = set()
    for case in generate_many(schema["Probe"]["Call"].as_strategy(), 60):
        payload, kwargs = sent_payload(case)
        assert [str(error.reason) for error in validator.iter_errors(payload)] == [], kwargs["data"]
        seen.update(element.tag.rpartition("}")[2] for element in payload.iter())
    assert {"code", "level", "tags", "child", "money"} <= seen


def request_with(content, types=""):
    return f'{types}<xs:element name="Request"><xs:complexType>{content}</xs:complexType></xs:element>'


def simple_content(name, derivation, base, content=""):
    return (
        f'<xs:complexType name="{name}"><xs:simpleContent><xs:{derivation} base="{base}">{content}</xs:{derivation}>'
        "</xs:simpleContent></xs:complexType>"
    )


RESTRICTION = '<xs:sequence><xs:element name="value"><xs:simpleType>{}</xs:simpleType></xs:element></xs:sequence>'


@pytest.mark.parametrize(
    "types",
    [
        request_with(
            '<xs:sequence><xs:element name="value" fixed="x"><xs:complexType><xs:simpleContent>'
            '<xs:extension base="xs:string"><xs:attribute name="unit"/></xs:extension>'
            "</xs:simpleContent></xs:complexType></xs:element></xs:sequence>"
        ),
        request_with(
            '<xs:sequence><xs:element name="value" nillable="true"><xs:complexType><xs:sequence/>'
            '<xs:attribute name="unit" type="xs:int" use="required"/></xs:complexType></xs:element></xs:sequence>'
        ),
        request_with(
            RESTRICTION.format(
                '<xs:restriction base="xs:string"><xs:enumeration value="long"/><xs:enumeration value="s"/>'
                '<xs:maxLength value="1"/></xs:restriction>'
            )
        ),
        request_with(
            RESTRICTION.format(
                '<xs:restriction base="xs:double"><xs:minInclusive value="-INF"/><xs:maxInclusive value="INF"/>'
                "</xs:restriction>"
            )
        ),
        request_with('<xs:sequence><xs:element name="value" type="xs:yearMonthDuration"/></xs:sequence>'),
        # `Item` refers to `Group`, which cannot be generated itself.
        request_with(
            '<xs:sequence><xs:element name="group" type="tns:Group" minOccurs="0"/>'
            '<xs:element name="item" type="tns:Item"/></xs:sequence>',
            '<xs:complexType name="Shape" abstract="true"/>'
            '<xs:complexType name="Group"><xs:sequence><xs:element name="item" type="tns:Item"/>'
            '<xs:element name="shape" type="tns:Shape"/></xs:sequence></xs:complexType>'
            '<xs:complexType name="Item"><xs:sequence><xs:element name="group" type="tns:Group" minOccurs="0"/>'
            '<xs:element name="id" type="xs:int"/></xs:sequence></xs:complexType>',
        ),
        request_with('<xs:sequence><xs:element name="value" type="xs:int" fixed="007"/></xs:sequence>'),
        request_with('<xs:sequence><xs:element name="value"/></xs:sequence>'),
        request_with(
            '<xs:sequence><xs:element name="value" type="xs:int"/><xs:element name="other" type="xs:int"/>'
            '<xs:element name="value" type="xs:int"/></xs:sequence>'
        ),
        request_with(
            '<xs:sequence><xs:element name="left" type="tns:Left"/><xs:element name="right" type="tns:Right"/></xs:sequence>',
            "".join(
                f'<xs:complexType name="{name}"><xs:sequence><xs:element name="value"><xs:complexType><xs:sequence>'
                f'<xs:element name="inner" type="{type_}"/></xs:sequence></xs:complexType></xs:element></xs:sequence>'
                "</xs:complexType>"
                for name, type_ in (("Left", "xs:int"), ("Right", "xs:boolean"))
            ),
        ),
        request_with(
            RESTRICTION.format('<xs:restriction base="tns:Either"><xs:enumeration value="7"/></xs:restriction>'),
            '<xs:simpleType name="Either"><xs:union memberTypes="xs:int xs:boolean"/></xs:simpleType>',
        ),
        request_with(RESTRICTION.format('<xs:union memberTypes="xs:IDREF xs:boolean"/>')),
        request_with(
            '<xs:sequence><xs:element name="value" type="xs:int"/><xs:choice minOccurs="0">'
            '<xs:element name="shape" type="xs:IDREF"/><xs:element name="other" type="xs:ENTITY"/></xs:choice>'
            "</xs:sequence>"
        ),
        request_with(
            RESTRICTION.format('<xs:restriction base="xs:integer"><xs:totalDigits value="2"/></xs:restriction>')
        ),
        request_with(
            RESTRICTION.format('<xs:restriction base="xs:decimal"><xs:totalDigits value="2"/></xs:restriction>')
        ),
        # Neither bound has an exact float.
        request_with(
            RESTRICTION.format(
                '<xs:restriction base="xs:decimal"><xs:minInclusive value="0.3"/><xs:maxInclusive value="0.8"/>'
                "</xs:restriction>"
            )
        ),
        request_with(RESTRICTION.format('<xs:list itemType="xs:string"/>')),
        request_with(
            RESTRICTION.format('<xs:list itemType="tns:Code"/>'),
            '<xs:simpleType name="Code"><xs:restriction base="xs:string"><xs:pattern value="[a-c ]{1,3}"/>'
            "</xs:restriction></xs:simpleType>",
        ),
        request_with(
            RESTRICTION.format('<xs:restriction base="tns:Codes"><xs:length value="2"/></xs:restriction>'),
            '<xs:simpleType name="Codes"><xs:list itemType="xs:token"/></xs:simpleType>',
        ),
        request_with(RESTRICTION.format('<xs:restriction base="xs:token"><xs:maxLength value="0"/></xs:restriction>')),
        request_with(
            RESTRICTION.format(
                '<xs:restriction base="xs:NCName"><xs:minLength value="2"/><xs:maxLength value="4"/></xs:restriction>'
            )
        ),
        request_with(
            '<xs:attribute name="value" use="required"><xs:simpleType><xs:restriction base="xs:string">'
            '<xs:enumeration value="a b"/></xs:restriction></xs:simpleType></xs:attribute>'
        ),
        request_with(
            '<xs:sequence><xs:element name="value" type="tns:Fee"/></xs:sequence>',
            simple_content("Money", "extension", "xs:decimal", '<xs:attribute name="currency"/>')
            + simple_content("Price", "restriction", "tns:Money", '<xs:maxInclusive value="10"/>')
            + simple_content("Fee", "restriction", "tns:Price", '<xs:minInclusive value="1"/>'),
        ),
        request_with(
            '<xs:sequence><xs:element name="value" type="tns:Pair"/></xs:sequence>',
            '<xs:simpleType name="Numbers"><xs:list itemType="xs:int"/></xs:simpleType>'
            + simple_content("Values", "extension", "tns:Numbers")
            + simple_content("Pair", "restriction", "tns:Values", '<xs:length value="2"/>'),
        ),
        request_with(
            '<xs:sequence><xs:element name="value" type="tns:Seven"/></xs:sequence>',
            '<xs:simpleType name="Either"><xs:union memberTypes="xs:int xs:boolean"/></xs:simpleType>'
            + simple_content("Values", "extension", "tns:Either")
            + simple_content("Seven", "restriction", "tns:Values", '<xs:enumeration value="7"/>'),
        ),
        request_with(
            '<xs:sequence><xs:element name="value" type="tns:Gr\u00f6\u00dfe"/></xs:sequence>',
            '<xs:complexType name="Gr\u00f6\u00dfe"><xs:sequence><xs:element name="h\u00f6he" type="xs:int"/>'
            "</xs:sequence></xs:complexType>",
        ),
        request_with(
            RESTRICTION.format('<xs:restriction base="tns:Code"><xs:maxLength value="2"/></xs:restriction>'),
            '<xs:simpleType name="Code"><xs:restriction base="xs:string"><xs:enumeration value="long"/>'
            '<xs:enumeration value="a"/><xs:enumeration value="bc"/></xs:restriction></xs:simpleType>',
        ),
        *[
            request_with(
                RESTRICTION.format(f'<xs:restriction base="{base}"><xs:pattern value="{pattern}"/></xs:restriction>')
            )
            for base, pattern in (
                ("xs:NCName", ".{1,5}"),
                ("xs:Name", ".{1,5}"),
                ("xs:NMTOKEN", ".{1,5}"),
                ("xs:ID", ".{1,5}"),
                ("xs:QName", ".{1,5}"),
                ("xs:language", ".{2,5}"),
            )
        ],
    ],
    ids=[
        "fixed",
        "nil-with-attribute",
        "enumeration-limits",
        "infinite-range",
        "year-month-duration",
        "mutual-types",
        "fixed-simple",
        "any-type",
        "repeated-name",
        "anonymous-types-of-one-name",
        "union-enumeration",
        "union-with-unsupported-member",
        "optional-unsupported-choice",
        "integer-digits",
        "decimal-digits",
        "decimal-range",
        "list-of-strings",
        "list-of-patterns",
        "short-list",
        "empty-token",
        "name-length",
        "enumeration-in-attribute",
        "restricted-simple-content",
        "restricted-list-content",
        "restricted-union-content",
        "non-ascii-names",
        "limits-on-an-enumerated-type",
        "pattern-on-ncname",
        "pattern-on-name",
        "pattern-on-nmtoken",
        "pattern-on-id",
        "pattern-on-qname",
        "pattern-on-language",
    ],
)
def test_generated_requests_follow_the_declared_type(types):
    schema = schemathesis.soap.from_file(wsdl_with(types))
    operation = schema["Probe"]["Call"]
    declaration = operation.definition.raw.input.parts[0].element
    cases = generate_many(operation.as_strategy(), 30)
    assert cases
    for case in cases:
        payload, kwargs = sent_payload(case)
        assert [str(error.reason) for error in declaration.iter_errors(payload)] == [], kwargs["data"]


@pytest.mark.parametrize(
    "pattern",
    [
        r"\p{Lu}\P{L}{1,2}",
        r"[\p{Lu}\d]{3}",
        r"[^\d\s]{2}",
        r"\p{IsBasicLatin}{2}",
        r"[\p{IsBasicLatin}]{2}",
        r"\S\D\W?\s?\w",
        r"[\w\-]+@\w+\.\w{2,3}",
        r"[\d\s-\(\)]{7,20}",
        r"[\d-\.]+",
        "[&amp;&amp;~~a]{2}",
        "^a$",
        r"\$\(\d\)",
        "a|bc|",
    ],
)
def test_generated_values_match_the_declared_pattern(pattern):
    restriction = f'<xs:restriction base="xs:string"><xs:pattern value="{pattern}"/></xs:restriction>'
    schema = schemathesis.soap.from_file(wsdl_with(request_with(RESTRICTION.format(restriction))))
    operation = schema["Probe"]["Call"]
    declaration = operation.definition.raw.input.parts[0].element
    cases = generate_many(operation.as_strategy(), 30)
    assert cases
    for case in cases:
        payload, _ = sent_payload(case)
        assert [str(error.reason) for error in declaration.iter_errors(payload)] == [], case.body


def decimal_facets(**facets):
    return "".join(f'<xs:{name} value="{value}"/>' for name, value in facets.items())


@pytest.mark.parametrize(
    ("facets", "is_expected"),
    [
        (decimal_facets(totalDigits=4, fractionDigits=4), lambda value: 0 < abs(value) < 1),
        (decimal_facets(totalDigits=4, fractionDigits=4, minExclusive=0), lambda value: 0 < value < 1),
        (decimal_facets(totalDigits=4, fractionDigits=2), lambda value: abs(value) > 100),
        (decimal_facets(totalDigits=4, fractionDigits=2), lambda value: value % 1),
        (decimal_facets(totalDigits=3, minInclusive="0.5", maxInclusive="0.9"), lambda value: value % 1),
        (decimal_facets(fractionDigits=0, minInclusive=10**12), lambda value: value >= 10**12),
        (decimal_facets(fractionDigits=2, minInclusive=10**15), lambda value: value >= 10**15),
        (decimal_facets(totalDigits=38, fractionDigits=18), lambda value: value % 1),
        (decimal_facets(fractionDigits=9, minExclusive=0, maxExclusive="0.00000001"), lambda value: value > 0),
    ],
    ids=[
        "only-fraction",
        "positive-fraction",
        "whole-with-all-digits",
        "fraction-next-to-whole",
        "bounds-between-whole-numbers",
        "large-whole",
        "large-with-fraction",
        "many-digits",
        "tiny",
    ],
)
def test_generated_decimals_use_the_declared_digits(facets, is_expected):
    types = request_with(RESTRICTION.format(f'<xs:restriction base="xs:decimal">{facets}</xs:restriction>'))
    operation = schemathesis.soap.from_file(wsdl_with(types))["Probe"]["Call"]
    declaration = operation.definition.raw.input.parts[0].element
    payloads = [sent_payload(case)[0] for case in generate_many(operation.as_strategy(), 30)]
    for payload in payloads:
        assert [str(error.reason) for error in declaration.iter_errors(payload)] == [], payload[0].text
    assert any(is_expected(Decimal(payload[0].text)) for payload in payloads)


@pytest.mark.parametrize(
    ("version", "action", "expected"),
    [
        ("1.1", "urn:\xe9t\xe9", '"urn:\xe9t\xe9"'),
        ("1.1", "urn:\u8ba1?a=%20", '"urn:%E8%AE%A1?a=%20"'),
        ("1.2", "urn:\u8ba1", 'application/soap+xml; charset=utf-8; action="urn:%E8%AE%A1"'),
    ],
)
def test_action_with_non_ascii_characters(version, action, expected):
    document = orders_wsdl(ADDRESS, version=version)
    schema = schemathesis.soap.from_file(document.replace("urn:orders/GetOrder", action))
    headers = schema["Orders"]["GetOrder"].Case(body={"id": 1}).as_transport_kwargs()["headers"]
    header = headers["SOAPAction" if version == "1.1" else "Content-Type"]
    assert header == expected
    assert header.encode("latin-1")


def test_hooks_for_request_parameters():
    schema = schemathesis.soap.from_file(calculator_wsdl(f"{ADDRESS}?v=1"))
    schema.location = "http://127.0.0.1:1/service?wsdl"

    @schema.hook
    def map_query(ctx, query):
        return {"tenant": "a"}

    @schema.hook
    def map_cookies(ctx, cookies):
        return {"session": "b"}

    @schema.hook
    def map_path_parameters(ctx, path_parameters):
        return {"id": 1}

    @schema.hook
    def map_headers(ctx, headers):
        return {**(headers or {}), "X-Tenant": "a"}

    for case in generate_many(schema["Calculator"]["Add"].as_strategy(), 3):
        assert (case.query, case.cookies, case.path_parameters) == ({"tenant": "a"}, {"session": "b"}, {"id": 1})
        request = requests.Request(**case.as_transport_kwargs()).prepare()
        assert request.url == f"{ADDRESS}?v=1&tenant=a"
        assert request.headers["Cookie"] == "session=b"
        assert request.headers["X-Tenant"] == "a"


def test_message_with_hundreds_of_types_that_refer_to_each_other():
    count = 1000
    types = "".join(
        f'<xs:complexType name="Type{index}"><xs:sequence><xs:element name="id" type="xs:int"/>'
        f'<xs:element name="next" type="tns:Type{(index + 1) % count}" minOccurs="0"/>'
        f'<xs:element name="other" type="tns:Type{index * 7 % count}" minOccurs="0"/></xs:sequence></xs:complexType>'
        for index in range(count)
    )
    content = '<xs:sequence><xs:element name="first" type="tns:Type0"/></xs:sequence>'
    operation = schemathesis.soap.from_file(wsdl_with(request_with(content, types)))["Probe"]["Call"]
    declaration = operation.definition.raw.input.parts[0].element
    cases = generate_many(operation.as_strategy(), 10)
    assert cases
    for case in cases:
        assert [str(error.reason) for error in declaration.iter_errors(sent_payload(case)[0])] == []


def test_nested_groups_are_named_after_their_elements():
    types = request_with(
        '<xs:sequence><xs:choice><xs:element name="id" type="xs:int"/><xs:element name="code" type="xs:int"/></xs:choice>'
        '<xs:sequence maxOccurs="2"><xs:element name="level" type="xs:int"/><xs:element name="tag" type="xs:int"/>'
        '</xs:sequence><xs:choice minOccurs="0"><xs:element name="a" type="xs:int"/><xs:element name="b" type="xs:int"/>'
        '<xs:element name="c" type="xs:int"/><xs:element name="d" type="xs:int"/></xs:choice></xs:sequence>'
    )
    operation = schemathesis.soap.from_file(wsdl_with(types))["Probe"]["Call"]
    assert {key for case in generate_many(operation.as_strategy(), 30) for key in case.body} == {
        "id|code",
        "level,tag",
        "a|b|c|...",
    }
    payload, _ = sent_payload(operation.Case(body={"id|code": {"code": 1}, "level,tag": [{"level": 2, "tag": 3}]}))
    assert [(child.tag, child.text) for child in payload] == [
        ("{urn:probe}code", "1"),
        ("{urn:probe}level", "2"),
        ("{urn:probe}tag", "3"),
    ]


@pytest.mark.parametrize(
    ("types", "reason"),
    [
        (request_with("<xs:choice/>"), "`xs:choice` without elements"),
        (
            '<xs:element name="Request"><xs:complexType><xs:sequence><xs:any/></xs:sequence></xs:complexType></xs:element>',
            "required `xs:any`",
        ),
        (
            '<xs:complexType name="Shape" abstract="true"/><xs:element name="Request" type="tns:Shape"/>',
            "abstract type",
        ),
        (
            '<xs:element name="Request"><xs:simpleType><xs:restriction base="xs:string">'
            '<xs:pattern value="[a-z-[aeiou]]+"/></xs:restriction></xs:simpleType></xs:element>',
            "pattern with character class subtraction",
        ),
        (
            '<xs:element name="Request"><xs:simpleType><xs:restriction base="xs:date">'
            '<xs:minInclusive value="2020-01-01"/></xs:restriction></xs:simpleType></xs:element>',
            "`minInclusive` on `xs:date`",
        ),
        ('<xs:element name="Request" type="xs:string" abstract="true"/>', "abstract element"),
        (request_with('<xs:sequence/><xs:assert test="true()"/>'), "type with assertions"),
        (request_with('<xs:attribute name="value" type="xs:IDREF" use="required"/>'), "`xs:IDREF`"),
        (request_with('<xs:choice><xs:any namespace="##other"/></xs:choice>'), "required `xs:any`"),
        (request_with('<xs:choice><xs:element name="value" type="xs:ENTITY"/></xs:choice>'), "`xs:ENTITY`"),
        (request_with('<xs:sequence><xs:element name="value" type="xs:IDREFS"/></xs:sequence>'), "`xs:IDREF`"),
        (
            request_with('<xs:sequence><xs:element name="value" type="xs:dateTimeStamp"/></xs:sequence>'),
            "`explicitTimezone` on `xs:dateTimeStamp`",
        ),
        (
            request_with(
                RESTRICTION.format('<xs:restriction base="xs:QName"><xs:enumeration value="xs:int"/></xs:restriction>')
            ),
            "enumeration of `xs:QName`",
        ),
        (
            request_with(
                RESTRICTION.format('<xs:restriction base="xs:NMTOKENS"><xs:enumeration value="a b"/></xs:restriction>')
            ),
            "list type with `enumeration` or `pattern`",
        ),
        (
            request_with(
                RESTRICTION.format('<xs:restriction base="tns:Either"><xs:pattern value="[0-9]"/></xs:restriction>'),
                '<xs:simpleType name="Either"><xs:union memberTypes="xs:int xs:boolean"/></xs:simpleType>',
            ),
            "union type with `pattern`",
        ),
        (request_with(RESTRICTION.format('<xs:union memberTypes="xs:IDREF xs:ENTITY"/>')), "`xs:ENTITY`"),
        (
            request_with(
                RESTRICTION.format(
                    '<xs:restriction base="xs:string"><xs:enumeration value="long"/><xs:maxLength value="1"/>'
                    "</xs:restriction>"
                )
            ),
            "enumeration without a valid value",
        ),
        (
            request_with(
                RESTRICTION.format('<xs:restriction base="xs:NCName"><xs:maxLength value="0"/></xs:restriction>')
            ),
            "length limits without a valid value",
        ),
        (
            request_with(
                RESTRICTION.format(
                    r'<xs:restriction base="xs:string"><xs:pattern value="\p{IsGreek}"/></xs:restriction>'
                )
            ),
            "Unicode block escape",
        ),
        (
            request_with(
                RESTRICTION.format(r'<xs:restriction base="xs:string"><xs:pattern value="[^\w]"/></xs:restriction>')
            ),
            r"pattern with `\w` in this position",
        ),
        (
            request_with(
                RESTRICTION.format(
                    '<xs:restriction base="xs:decimal"><xs:fractionDigits value="1"/><xs:minExclusive value="0.1"/>'
                    '<xs:maxExclusive value="0.2"/></xs:restriction>'
                )
            ),
            "decimal limits without a valid value",
        ),
        # `Outer` needs `Inner`, which refers back to it and needs a type that cannot be generated.
        (
            request_with(
                '<xs:sequence><xs:element name="value" type="tns:Outer"/></xs:sequence>',
                '<xs:complexType name="Shape" abstract="true"/>'
                '<xs:complexType name="Outer"><xs:sequence><xs:element name="inner" type="tns:Inner"/></xs:sequence>'
                '</xs:complexType><xs:complexType name="Inner"><xs:sequence>'
                '<xs:element name="outer" type="tns:Outer" minOccurs="0"/><xs:element name="shape" type="tns:Shape"/>'
                "</xs:sequence></xs:complexType>",
            ),
            "abstract type",
        ),
    ],
    ids=[
        "empty-choice",
        "required-any",
        "abstract-type",
        "class-subtraction",
        "date-range",
        "abstract-element",
        "assertions",
        "required-attribute",
        "wildcard-only-choice",
        "choice-of-unsupported",
        "reference",
        "facet-of-xsd-11",
        "qualified-name-enumeration",
        "list-enumeration",
        "union-pattern",
        "union-of-unsupported",
        "contradicting-enumeration",
        "contradicting-length",
        "unicode-block",
        "negated-escape",
        "contradicting-decimal-limits",
        "unsupported-behind-linked-types",
    ],
)
def test_unsupported_message_is_an_operation_error(types, reason):
    schema = schemathesis.soap.from_file(wsdl_with(types))
    (result,) = schema.get_all_operations()
    assert isinstance(result, Err)
    error = result.err()
    assert isinstance(error, InvalidSchema)
    assert error.label == "Probe.Call"
    assert reason in error.message


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('<wsdl:input message="tns:In"/>', '<wsdl:output message="tns:In"/>', "operation without an input message"),
        (
            '<soap:body use="literal"/>',
            '<soap:body use="literal"/><soap:header message="tns:In" part="parameters" use="literal"/>',
            "request with SOAP header parts",
        ),
        ('style="document"', 'style="rpc"', "rpc message part `parameters` declared with `element`"),
        (
            'element="tns:Request"/>',
            'element="tns:Request"/><wsdl:part name="second" element="tns:Request"/>',
            "document-style message with several body parts",
        ),
        ('element="tns:Request"', 'type="xs:int"', "document-style message part declared with `type`"),
        ('message="tns:In"', 'message="tns:Missing"', "message `Missing` is not declared"),
        ('element="tns:Request"', 'element="tns:Absent"', "`Absent` is not declared in the loaded schemas"),
    ],
    ids=[
        "output-only",
        "header",
        "rpc-element",
        "several-parts",
        "document-type",
        "undeclared-message",
        "undeclared-element",
    ],
)
def test_unsupported_operation_is_an_operation_error(old, new, reason):
    document = wsdl_with('<xs:element name="Request" type="xs:int"/>')
    assert old in document
    schema = schemathesis.soap.from_file(document.replace(old, new))
    (result,) = schema.get_all_operations()
    assert reason in result.err().message
    with pytest.raises(InvalidSchema, match="Probe.Call"):
        schema["Probe"]["Call"].as_strategy()


def test_operation_with_an_empty_body():
    document = wsdl_with("").replace('<wsdl:part name="parameters" element="tns:Request"/>', "")
    (case,) = generate_many(schemathesis.soap.from_file(document)["Probe"]["Call"].as_strategy(), 1)
    assert b"<soap:Body></soap:Body>" in case.as_transport_kwargs()["data"]


def test_message_that_contains_itself():
    schema = schemathesis.soap.from_file(
        wsdl_with(request_with('<xs:sequence><xs:element ref="tns:Request"/></xs:sequence>'))
    )
    with pytest.raises(Unsatisfiable, match="No value satisfies the schema of its request message"):
        generate_many(schema["Probe"]["Call"].as_strategy(), 1)


def test_request_body_given_by_the_user():
    operation = schemathesis.soap.from_file(orders_wsdl(ADDRESS))["Orders"]["GetOrder"]
    assert operation.Case(body=b"<raw/>").as_transport_kwargs()["data"] == b"<raw/>"
    (case,) = generate_many(operation.as_strategy(body={"id": 7}), 1)
    assert sent_payload(case)[0][0].text == "7"
    with pytest.raises(IncorrectUsage, match="`query` is not supported for SOAP operations"):
        operation.as_strategy(query={"a": "1"})


LATE = '<xs:simpleType><xs:restriction base="xs:date"><xs:minInclusive value="2020-01-01"/></xs:restriction></xs:simpleType>'
OPTIONAL_UNSUPPORTED = f"""
<xs:complexType name="Shape" abstract="true"/>
<xs:complexType name="Item"><xs:sequence>
  <xs:element name="due" minOccurs="0">{LATE}</xs:element>
</xs:sequence><xs:attribute name="since">{LATE}</xs:attribute></xs:complexType>
<xs:complexType name="Broken"><xs:sequence>
  <xs:element name="hint" type="tns:Shape" minOccurs="0"/><xs:element name="shape" type="tns:Shape"/>
</xs:sequence></xs:complexType>
<xs:element name="Request"><xs:complexType><xs:sequence>
  <xs:element name="first" type="tns:Item"/>
  <xs:element name="second" type="tns:Item"/>
  <xs:element name="broken" type="tns:Broken" minOccurs="0"/>
  <xs:choice><xs:element name="id" type="xs:int"/><xs:element name="shape" type="tns:Shape"/></xs:choice>
  <xs:sequence minOccurs="0"><xs:element name="extra" type="tns:Shape"/><xs:any namespace="##other"/></xs:sequence>
</xs:sequence></xs:complexType></xs:element>"""


def test_empty_group_adds_nothing_to_a_message():
    types = request_with('<xs:sequence minOccurs="0"/><xs:attribute name="unit" type="xs:int" use="required"/>')
    operation = schemathesis.soap.from_file(wsdl_with(types))["Probe"]["Call"]
    assert {tuple(case.body) for case in generate_many(operation.as_strategy(), 10)} == {("@unit",)}


def test_unbounded_element_is_repeated():
    types = request_with('<xs:sequence><xs:element name="tag" type="xs:int" maxOccurs="unbounded"/></xs:sequence>')
    operation = schemathesis.soap.from_file(wsdl_with(types))["Probe"]["Call"]
    lengths = {len(sent_payload(case)[0]) for case in generate_many(operation.as_strategy(), 50)}
    assert min(lengths) == 1
    assert max(lengths) > 2


def test_optional_parts_that_are_never_generated_are_reported():
    schema = schemathesis.soap.from_file(wsdl_with(OPTIONAL_UNSUPPORTED))
    assert [(warning.operation_label, warning.message) for warning in schema.iter_schema_warnings()] == [
        ("Probe.Call", "`Item.@since` - `minInclusive` on `xs:date` is not supported"),
        ("Probe.Call", "`Item.due` - `minInclusive` on `xs:date` is not supported"),
        ("Probe.Call", "`Request.broken` - abstract type is not supported"),
        ("Probe.Call", "`Request.extra` - required `xs:any` is not supported"),
        ("Probe.Call", "`Request.shape` - abstract type is not supported"),
    ]


def test_rpc_encoded_operation_is_an_operation_error():
    document = calculator_wsdl(ADDRESS).replace('use="literal"', 'use="encoded"')
    (result,) = schemathesis.soap.from_file(document).get_all_operations()
    assert isinstance(result, Err)
    assert "encoded" in result.err().message


def multipart_request(*parts):
    mime = 'xmlns:mime="http://schemas.xmlsoap.org/wsdl/mime/"'
    content = "".join(f"<mime:part>{part}</mime:part>" for part in parts)
    return calculator_wsdl(ADDRESS).replace(
        '<wsdl:input><soap:body use="literal" namespace="urn:calculator"/></wsdl:input>',
        f"<wsdl:input><mime:multipartRelated {mime}>{content}</mime:multipartRelated></wsdl:input>",
    )


@pytest.mark.parametrize(
    ("parts", "reason"),
    [
        (
            [
                '<soap:body parts="pair" use="literal" namespace="urn:calculator"/>',
                '<mime:content part="scale" type="image/png"/>',
            ],
            "request with attachments",
        ),
        (['<soap:body use="encoded" namespace="urn:calculator"/>'], '`use="encoded"` messages'),
    ],
    ids=["attachment", "encoded"],
)
def test_unsupported_multipart_request_is_an_operation_error(parts, reason):
    (result,) = schemathesis.soap.from_file(multipart_request(*parts)).get_all_operations()
    assert result.err().message == f"Schemathesis cannot generate requests for `Calculator.Add`: unsupported {reason}"


def test_multipart_request_with_only_a_body_is_sent_as_usual():
    body = '<soap:body parts="scale" use="literal" namespace="urn:calculator"/>'
    schema = schemathesis.soap.from_file(multipart_request(body))
    case = schema["Calculator"]["Add"].Case(body={"scale": 2})
    assert b'<rpc:Add xmlns:rpc="urn:calculator"><scale>2</scale></rpc:Add>' in case.as_transport_kwargs()["data"]


def test_overloaded_operation_is_an_operation_error():
    document = calculator_wsdl(ADDRESS)
    declared = document[document.index('<wsdl:operation name="Add"><wsdl:input') : document.index("</wsdl:portType>")]
    bound = document[document.index('<wsdl:operation name="Add"><soap:') : document.index("</wsdl:binding>")]
    document = document.replace(declared, declared + declared.replace("tns:AddIn", "tns:AddOut")).replace(
        bound, bound + bound
    )
    (result,) = schemathesis.soap.from_file(document).get_all_operations()
    assert result.err().message == (
        "Schemathesis cannot generate requests for `Calculator.Add`: unsupported overloaded operation"
    )


@pytest.mark.parametrize(
    ("declaration", "replacement", "reason"),
    [
        ('type="tns:CalculatorPort"', 'type="tns:Missing"', "port type `Missing` is not declared"),
        (
            '<wsdl:operation name="Add"><wsdl:input',
            '<wsdl:operation name="Other"><wsdl:input',
            "port type `CalculatorPort` does not declare it",
        ),
    ],
    ids=["port-type", "operation"],
)
def test_bound_operation_without_a_declaration_is_an_operation_error(declaration, replacement, reason):
    document = calculator_wsdl(ADDRESS)
    assert declaration in document
    (result,) = schemathesis.soap.from_file(document.replace(declaration, replacement)).get_all_operations()
    assert result.err().message == f"The WSDL does not describe the request of `Calculator.Add`: {reason}"


def test_one_port_per_port_type_is_tested():
    document = orders_wsdl(ADDRESS).replace(
        "</wsdl:service>",
        '<wsdl:port name="Second" binding="tns:OrdersBinding"><soap:address location="http://127.0.0.1:2/other"/>'
        "</wsdl:port></wsdl:service>",
    )
    schema = schemathesis.soap.from_file(document)
    operations = [result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)]
    assert [operation.label for operation in operations] == [
        "Orders.CreateOrder",
        "Orders.GetOrder",
        "Orders.GetCustomer",
        "Orders.CancelOrder",
    ]
    assert {operation.path for operation in operations} == {"/soap"}


def test_first_port_is_tested_when_bindings_are_declared_in_another_order():
    document = calculator_wsdl(ADDRESS)
    binding = document[document.index("<wsdl:binding") : document.index("<wsdl:service")]
    document = document.replace(binding, binding.replace("CalculatorBinding", "SecondBinding") + binding).replace(
        "</wsdl:service>",
        '<wsdl:port name="Second" binding="tns:SecondBinding"><soap:address location="http://127.0.0.1:2/other"/>'
        "</wsdl:port></wsdl:service>",
    )
    schema = schemathesis.soap.from_file(document)
    assert [result.ok().label for result in schema.get_all_operations()] == ["Calculator.Add"]
    assert schema.declared_base_url == ADDRESS


HTTP_TRANSPORT = 'transport="http://schemas.xmlsoap.org/soap/http"'
JMS_TRANSPORT = 'transport="http://www.w3.org/2010/soapjms/"'


def test_ports_that_do_not_use_http_are_not_tested():
    document = calculator_wsdl(ADDRESS)
    binding = document[document.index("<wsdl:binding") : document.index("<wsdl:service")]
    queue_binding = binding.replace("CalculatorBinding", "QueueBinding").replace(HTTP_TRANSPORT, JMS_TRANSPORT)
    document = document.replace(binding, queue_binding + binding).replace(
        "<wsdl:port ",
        '<wsdl:port name="Queue" binding="tns:QueueBinding"><soap:address location="jms:queue:calculator"/></wsdl:port>'
        "<wsdl:port ",
    )
    schema = schemathesis.soap.from_file(document)
    assert [result.ok().label for result in schema.get_all_operations()] == ["Calculator.Add"]
    assert schema.declared_base_url == ADDRESS


def test_wsdl_without_http_bindings_is_refused():
    document = calculator_wsdl("jms:queue:calculator").replace(HTTP_TRANSPORT, JMS_TRANSPORT)
    with pytest.raises(schemathesis.errors.LoaderError, match="no SOAP 1.1 or SOAP 1.2 binding over HTTP"):
        schemathesis.soap.from_file(document)


def test_entity_declarations_are_refused():
    document = '<!DOCTYPE d [<!ENTITY e "x">]>' + orders_wsdl(ADDRESS)
    with pytest.raises(schemathesis.errors.LoaderError, match="WSDL"):
        schemathesis.soap.from_file(document)


def test_shrinks_to_minimal_request():
    schema = schemathesis.soap.from_file(orders_wsdl(ADDRESS))
    found = []

    with pytest.raises(AssertionError):

        @run_given(
            schema["Orders"]["CreateOrder"].as_strategy(),
            max_examples=200,
            derandomize=True,
            phases=[Phase.generate, Phase.shrink],
        )
        def check(case):
            if len(case.body["item"]) > 1:
                found.append(case.body)
                raise AssertionError

    assert len(found[-1]["item"]) == 2
