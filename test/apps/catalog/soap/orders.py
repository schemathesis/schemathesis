"""SOAP services for integration tests and their WSDL documents."""

from __future__ import annotations

import base64
import hashlib
import io
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from xml.etree import ElementTree

from flask import Flask, Request, Response, request

from test.apps.runtime import SoapApp

ENVELOPES = {
    "1.1": "http://schemas.xmlsoap.org/soap/envelope/",
    "1.2": "http://www.w3.org/2003/05/soap-envelope",
}
CONTENT_TYPES = {"1.1": "text/xml", "1.2": "application/soap+xml"}
BINDINGS = {
    "1.1": "http://schemas.xmlsoap.org/wsdl/soap/",
    "1.2": "http://schemas.xmlsoap.org/wsdl/soap12/",
}
# Names from the UsernameToken Profile 1.1.1.
OASIS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
WSSE = f"{OASIS}wssecurity-secext-1.0.xsd"
WSU = f"{OASIS}wssecurity-utility-1.0.xsd"
PASSWORD_TYPES = {
    "text": f"{OASIS}username-token-profile-1.0#PasswordText",
    "digest": f"{OASIS}username-token-profile-1.0#PasswordDigest",
}
BASE64_BINARY = f"{OASIS}soap-message-security-1.0#Base64Binary"
ORDERS_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:tns="urn:orders"
    targetNamespace="urn:orders" elementFormDefault="qualified">
  <xs:simpleType name="OrderId">
    <xs:restriction base="xs:int"><xs:minInclusive value="1"/><xs:maxInclusive value="1000"/></xs:restriction>
  </xs:simpleType>
  <xs:simpleType name="Status">
    <xs:restriction base="xs:string"><xs:enumeration value="new"/><xs:enumeration value="shipped"/></xs:restriction>
  </xs:simpleType>
  <xs:complexType name="Item">
    <xs:sequence>
      <xs:element name="sku"><xs:simpleType>
        <xs:restriction base="xs:string"><xs:pattern value="[A-Z]{2}[0-9]{3}"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="quantity"><xs:simpleType>
        <xs:restriction base="xs:int"><xs:minInclusive value="1"/><xs:maxInclusive value="99"/></xs:restriction>
      </xs:simpleType></xs:element>
      <xs:element name="price" type="xs:decimal"/>
    </xs:sequence>
    <xs:attribute name="gift" type="xs:boolean"/>
  </xs:complexType>
  <xs:element name="CreateOrder"><xs:complexType><xs:sequence>
    <xs:element name="customer"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:minLength value="1"/><xs:maxLength value="10"/></xs:restriction>
    </xs:simpleType></xs:element>
    <xs:element name="item" type="tns:Item" maxOccurs="3"/>
    <xs:element name="due" type="xs:date" minOccurs="0"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CreateOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetOrder"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="note" type="xs:string" minOccurs="0" nillable="true"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="status" type="tns:Status"/>
    <xs:element name="total" type="xs:decimal"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetCustomer"><xs:complexType><xs:sequence>
    <xs:element name="code"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:pattern value="[A-Z]{2}[0-9]{3}"/></xs:restriction>
    </xs:simpleType></xs:element>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="GetCustomerResponse"><xs:complexType><xs:sequence>
    <xs:element name="name" type="xs:string"/>
    <xs:element name="email" type="xs:string"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CancelOrder"><xs:complexType><xs:sequence>
    <xs:element name="id" type="tns:OrderId"/>
    <xs:element name="reason"><xs:simpleType>
      <xs:restriction base="xs:string"><xs:enumeration value="mistake"/><xs:enumeration value="fraud"/></xs:restriction>
    </xs:simpleType></xs:element>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CancelOrderResponse"><xs:complexType><xs:sequence>
    <xs:element name="cancelled" type="xs:boolean"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="OrderNotFound"><xs:complexType><xs:sequence>
    <xs:element name="id" type="xs:int"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""
ORDERS_OPERATIONS = ("CreateOrder", "GetOrder", "GetCustomer", "CancelOrder")


def orders_wsdl(address: str, version: str = "1.1") -> str:
    """WSDL of the orders service, document/literal, bound to one SOAP version."""
    messages = "".join(
        f'<wsdl:message name="{name}In"><wsdl:part name="parameters" element="tns:{name}"/></wsdl:message>'
        f'<wsdl:message name="{name}Out"><wsdl:part name="parameters" element="tns:{name}Response"/></wsdl:message>'
        for name in ORDERS_OPERATIONS
    )
    port_type = "".join(
        f'<wsdl:operation name="{name}"><wsdl:input message="tns:{name}In"/><wsdl:output message="tns:{name}Out"/>'
        + ('<wsdl:fault name="OrderNotFound" message="tns:OrderNotFoundFault"/>' if name == "CancelOrder" else "")
        + "</wsdl:operation>"
        for name in ORDERS_OPERATIONS
    )
    binding = "".join(
        f'<wsdl:operation name="{name}"><soap:operation soapAction="urn:orders/{name}"/>'
        '<wsdl:input><soap:body use="literal"/></wsdl:input><wsdl:output><soap:body use="literal"/></wsdl:output>'
        + (
            '<wsdl:fault name="OrderNotFound"><soap:fault name="OrderNotFound" use="literal"/></wsdl:fault>'
            if name == "CancelOrder"
            else ""
        )
        + "</wsdl:operation>"
        for name in ORDERS_OPERATIONS
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Orders" targetNamespace="urn:orders" xmlns:tns="urn:orders"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="{BINDINGS[version]}">
  <wsdl:types>{ORDERS_XSD}</wsdl:types>
  {messages}
  <wsdl:message name="OrderNotFoundFault"><wsdl:part name="fault" element="tns:OrderNotFound"/></wsdl:message>
  <wsdl:portType name="OrdersPort">{port_type}</wsdl:portType>
  <wsdl:binding name="OrdersBinding" type="tns:OrdersPort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    {binding}
  </wsdl:binding>
  <wsdl:service name="Orders">
    <wsdl:port name="OrdersPort" binding="tns:OrdersBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def calculator_wsdl(address: str, version: str = "1.1") -> str:
    """WSDL of an rpc/literal service, bound to one SOAP version."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Calculator" targetNamespace="urn:calculator" xmlns:tns="urn:calculator"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="{BINDINGS[version]}">
  <wsdl:types><xs:schema targetNamespace="urn:calculator">
    <xs:complexType name="Pair"><xs:sequence>
      <xs:element name="left" type="xs:int"/><xs:element name="right" type="xs:int"/>
    </xs:sequence></xs:complexType>
  </xs:schema></wsdl:types>
  <wsdl:message name="AddIn"><wsdl:part name="pair" type="tns:Pair"/><wsdl:part name="scale" type="xs:short"/></wsdl:message>
  <wsdl:message name="AddOut"><wsdl:part name="result" type="xs:long"/></wsdl:message>
  <wsdl:portType name="CalculatorPort">
    <wsdl:operation name="Add"><wsdl:input message="tns:AddIn"/><wsdl:output message="tns:AddOut"/></wsdl:operation>
  </wsdl:portType>
  <wsdl:binding name="CalculatorBinding" type="tns:CalculatorPort">
    <soap:binding style="rpc" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="Add"><soap:operation soapAction="urn:calculator/Add"/>
      <wsdl:input><soap:body use="literal" namespace="urn:calculator"/></wsdl:input>
      <wsdl:output><soap:body use="literal" namespace="urn:calculator"/></wsdl:output>
    </wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="Calculator">
    <wsdl:port name="CalculatorPort" binding="tns:CalculatorBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def two_port_calculator_wsdl(first: str, second: str) -> str:
    """WSDL of a calculator with a port at each of two addresses."""
    document = calculator_wsdl(first)
    for tag in ("binding", "portType", "port"):
        match = re.search(f"<wsdl:{tag} .*?</wsdl:{tag}>", document, re.DOTALL)
        assert match is not None
        copy = match.group().replace("CalculatorPort", "SecondPort").replace("CalculatorBinding", "SecondBinding")
        document = document.replace(match.group(), match.group() + copy.replace(first, second))
    return document


def calculator(version: str = "1.1") -> SoapApp:
    """Service that answers with `(left + right) * scale`, and with status 400 to requests it does not expect."""
    app = Flask("calculator")

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(calculator_wsdl(request.base_url, version), content_type="text/xml")
        declared = "SOAPAction" in request.headers if version == "1.1" else 'action="' in request.content_type
        if request.mimetype != CONTENT_TYPES[version] or not declared:
            return Response("Unexpected headers", status=400)
        ((payload,),) = ElementTree.fromstring(request.get_data())
        pair, scale = payload
        if [element.tag for element in (payload, pair, scale)] != ["{urn:calculator}Add", "pair", "scale"]:
            return Response("Unexpected body", status=400)
        result = (int(pair.findtext("left", "")) + int(pair.findtext("right", ""))) * int(scale.text or "")
        return Response(
            f'<soap:Envelope xmlns:soap="{ENVELOPES[version]}"><soap:Body>'
            f'<tns:AddResponse xmlns:tns="urn:calculator"><result>{result}</result></tns:AddResponse>'
            "</soap:Body></soap:Envelope>",
            content_type=CONTENT_TYPES[version],
        )

    return SoapApp(server=app)


def orders_with_response(respond: Callable[[], tuple[str, int]], version: str = "1.1") -> SoapApp:
    """Service that answers every call with the content of `Body` and the status from `respond`; text has no envelope."""
    app = Flask("orders")

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(orders_wsdl(request.base_url, version=version), content_type="text/xml")
        content, status = respond()
        if content.startswith("<"):
            content = (
                f'<soap:Envelope xmlns:soap="{ENVELOPES[version]}"><soap:Body>{content}</soap:Body></soap:Envelope>'
            )
        return Response(content, status=status, content_type=CONTENT_TYPES[version])

    return SoapApp(server=app)


def password_digest(nonce: str, created: str, password: str) -> str:
    """Digest of a password in a WS-Security token, from the texts of its `Nonce` and `Created` elements."""
    return base64.b64encode(
        hashlib.sha1(base64.b64decode(nonce, validate=True) + created.encode() + password.encode()).digest()
    ).decode()


@dataclass
class RequiredLogin:
    """Accepts requests with a WS-Security login that has the right password and was not used before."""

    username: str
    password: str
    password_type: str = "digest"
    # `accepted`, or why the request was refused, for every request.
    outcomes: list[str] = field(default_factory=list)
    nonces: list[str] = field(default_factory=list)

    @property
    def config(self) -> dict[str, dict[str, str]]:
        return {
            "ws_security": {"username": self.username, "password": self.password, "password_type": self.password_type}
        }

    def protect(self, service: SoapApp) -> SoapApp:
        """Refuse calls without a valid login; the service itself gets envelopes without it."""
        application = service.server.wsgi_app

        def protected(environ: dict, start_response: Callable) -> Iterable[bytes]:
            if environ["REQUEST_METHOD"] != "POST":
                return application(environ, start_response)
            envelope = self.check(Request(environ).get_data())
            if envelope is None:
                fault = (
                    f'<soap:Fault><faultcode xmlns:wsse="{WSSE}">wsse:FailedAuthentication</faultcode>'
                    "<faultstring>Refused</faultstring></soap:Fault>"
                )
                content = (
                    f'<soap:Envelope xmlns:soap="{ENVELOPES["1.1"]}"><soap:Body>{fault}</soap:Body></soap:Envelope>'
                )
                return Response(content, status=500, content_type="text/xml")(environ, start_response)
            environ = {**environ, "wsgi.input": io.BytesIO(envelope), "CONTENT_LENGTH": str(len(envelope))}
            return application(environ, start_response)

        service.server.wsgi_app = protected  # type: ignore[method-assign]
        return service

    def check(self, content: bytes) -> bytes | None:
        """The envelope without its header, or `None` if the login is refused."""
        envelope = ElementTree.fromstring(content)
        header = envelope[0] if len(envelope) == 2 else None
        outcome = self._outcome(header)
        self.outcomes.append(outcome)
        if outcome != "accepted":
            return None
        assert header is not None
        envelope.remove(header)
        return ElementTree.tostring(envelope)

    def _outcome(self, header: ElementTree.Element | None) -> str:
        tokens = header.findall(f"{{{WSSE}}}Security/{{{WSSE}}}UsernameToken") if header is not None else []
        if len(tokens) != 1:
            return f"{len(tokens)} logins"
        username, password, nonce, created = (
            tokens[0].findtext(name, "")
            for name in (f"{{{WSSE}}}Username", f"{{{WSSE}}}Password", f"{{{WSSE}}}Nonce", f"{{{WSU}}}Created")
        )
        if nonce in self.nonces:
            return "repeated nonce"
        self.nonces.append(nonce)
        age = datetime.now(UTC) - datetime.strptime(created, "%Y-%m-%dT%H:%M:%S.%f%z")
        if abs(age) > timedelta(minutes=5):
            return "expired"
        expected = self.password
        if self.password_type == "digest":
            expected = password_digest(nonce, created, self.password)
        return "accepted" if (username, password) == (self.username, expected) else "wrong credentials"
