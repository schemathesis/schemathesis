"""SOAP services for integration tests, with defects that can be switched on."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Literal
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import xmlschema
from flask import Flask, Response, request

from test.apps.runtime import SoapApp

Defect = Literal["crash_on_nil", "missing_element", "undeclared_fault", "fault_in_200"]
ENVELOPES = {
    "1.1": "http://schemas.xmlsoap.org/soap/envelope/",
    "1.2": "http://www.w3.org/2003/05/soap-envelope",
}
BINDINGS = {
    "1.1": "http://schemas.xmlsoap.org/wsdl/soap/",
    "1.2": "http://schemas.xmlsoap.org/wsdl/soap12/",
}
CONTENT_TYPES = {"1.1": "text/xml; charset=utf-8", "1.2": "application/soap+xml; charset=utf-8"}
XSI = "http://www.w3.org/2001/XMLSchema-instance"
ORDERS_NAMESPACE = "urn:orders"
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
# Orders with a greater id do not exist.
LAST_ORDER_ID = 500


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


def calculator_wsdl(address: str) -> str:
    """WSDL of an rpc/literal SOAP 1.1 service."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Calculator" targetNamespace="urn:calculator" xmlns:tns="urn:calculator"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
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


class Fault(Exception):
    def __init__(self, code: str, reason: str, detail: str = "", status: int = 500) -> None:
        self.code = code
        self.reason = reason
        self.detail = detail
        self.status = status


def two_port_calculator_wsdl(first: str, second: str) -> str:
    """WSDL of a calculator with a port at each of two addresses."""
    document = calculator_wsdl(first)
    for tag in ("binding", "portType", "port"):
        match = re.search(f"<wsdl:{tag} .*?</wsdl:{tag}>", document, re.DOTALL)
        assert match is not None
        copy = match.group().replace("CalculatorPort", "SecondPort").replace("CalculatorBinding", "SecondBinding")
        document = document.replace(match.group(), match.group() + copy.replace(first, second))
    return document


def _envelope(version: str, body: str) -> str:
    return f'<soap:Envelope xmlns:soap="{ENVELOPES[version]}"><soap:Body>{body}</soap:Body></soap:Envelope>'


def _fault(version: str, fault: Fault) -> str:
    if version == "1.1":
        detail = f"<detail>{fault.detail}</detail>" if fault.detail else ""
        return (
            f"<soap:Fault><faultcode>soap:{fault.code}</faultcode>"
            f"<faultstring>{escape(fault.reason)}</faultstring>{detail}</soap:Fault>"
        )
    code = {"Client": "Sender", "Server": "Receiver"}[fault.code]
    detail = f"<soap:Detail>{fault.detail}</soap:Detail>" if fault.detail else ""
    return (
        f"<soap:Fault><soap:Code><soap:Value>soap:{code}</soap:Value></soap:Code>"
        f'<soap:Reason><soap:Text xml:lang="en">{escape(fault.reason)}</soap:Text></soap:Reason>{detail}</soap:Fault>'
    )


def _serve(app: Flask, version: str, wsdl: Callable[[str], str], handle: Callable[[ElementTree.Element], str]) -> None:
    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(wsdl(request.base_url), content_type="text/xml")
        status = 200
        try:
            try:
                envelope = ElementTree.fromstring(request.get_data())
            except ElementTree.ParseError as exc:
                raise Fault("Client", f"Malformed XML: {exc}") from None
            body = envelope.find(f"{{{ENVELOPES[version]}}}Body")
            if envelope.tag != f"{{{ENVELOPES[version]}}}Envelope" or body is None or len(body) != 1:
                raise Fault("Client", "Not a SOAP envelope with one body element")
            try:
                payload = handle(body[0])
            except Fault:
                raise
            except Exception as exc:
                raise Fault("Server", f"{type(exc).__name__}: {exc}") from None
        except Fault as fault:
            payload = _fault(version, fault)
            # The SOAP 1.2 HTTP binding answers a `Sender` fault with 400.
            status = 400 if version == "1.2" and fault.code == "Client" else fault.status
        return Response(_envelope(version, payload), status=status, content_type=CONTENT_TYPES[version])


def orders(*defects: Defect, version: Literal["1.1", "1.2"] = "1.1") -> SoapApp:
    """Orders service that validates requests against its schema; `defects` switch on planted bugs."""
    app = Flask("orders")
    schema = xmlschema.XMLSchema(ORDERS_XSD)
    created: list[int] = []

    def child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
        return element.find(f"{{{ORDERS_NAMESPACE}}}{name}")

    def text(element: ElementTree.Element, name: str) -> str:
        found = child(element, name)
        assert found is not None and found.text is not None
        return found.text

    def handle(payload: ElementTree.Element) -> str:
        name = payload.tag.rpartition("}")[2]
        if payload.tag not in schema.elements and name not in ORDERS_OPERATIONS:
            raise Fault("Client", f"Unknown operation `{name}`")
        errors = [str(error.reason) for error in schema.iter_errors(payload)]
        if errors:
            raise Fault("Client", f"Invalid request: {errors[0]}")
        if name == "CreateOrder":
            total = sum(
                Decimal(text(item, "price")) * int(text(item, "quantity"))
                for item in payload.findall(f"{{{ORDERS_NAMESPACE}}}item")
            )
            # Keeps the id inside the declared range whatever the total is.
            order_id = int(total) % LAST_ORDER_ID + 1
            created.append(order_id)
            return f'<CreateOrderResponse xmlns="urn:orders"><id>{order_id}</id></CreateOrderResponse>'
        if name == "GetOrder":
            note = child(payload, "note")
            if "crash_on_nil" in defects and note is not None and note.get(f"{{{XSI}}}nil") == "true":
                # The handler reads the text of a nil element.
                len(note.text)  # type: ignore[arg-type]  # the planted bug
            return (
                f'<GetOrderResponse xmlns="urn:orders"><id>{text(payload, "id")}</id>'
                "<status>new</status><total>10.50</total></GetOrderResponse>"
            )
        if name == "GetCustomer":
            email = "" if "missing_element" in defects else "<email>jane@example.com</email>"
            return f'<GetCustomerResponse xmlns="urn:orders"><name>Jane</name>{email}</GetCustomerResponse>'
        order_id = int(text(payload, "id"))
        if "undeclared_fault" in defects and text(payload, "reason") == "fraud":
            raise Fault("Client", "Audit failed", '<AuditFailure xmlns="urn:audit"><code>7</code></AuditFailure>')
        if order_id > LAST_ORDER_ID:
            status = 200 if "fault_in_200" in defects else 500
            raise Fault(
                "Server" if "fault_in_200" in defects else "Client",
                # Without the requested number, which is random and would end up in snapshots.
                "Order not found",
                f'<OrderNotFound xmlns="urn:orders"><id>{LAST_ORDER_ID}</id></OrderNotFound>',
                status=status,
            )
        return '<CancelOrderResponse xmlns="urn:orders"><cancelled>true</cancelled></CancelOrderResponse>'

    _serve(app, version, lambda address: orders_wsdl(address, version), handle)
    return SoapApp(server=app)


def failing_orders() -> SoapApp:
    """Orders service where every operation fails on the server."""
    app = Flask("orders")

    def handle(payload: ElementTree.Element) -> str:
        raise Fault("Server", "Database is down")

    _serve(app, "1.1", orders_wsdl, handle)
    return SoapApp(server=app)


def calculator() -> SoapApp:
    """rpc/literal service that adds two numbers."""
    app = Flask("calculator")

    def handle(payload: ElementTree.Element) -> str:
        if payload.tag != "{urn:calculator}Add" or [part.tag for part in payload] != ["pair", "scale"]:
            raise Fault("Client", "Expected `Add` with the `pair` and `scale` parts")
        pair, scale = payload
        if [member.tag for member in pair] != ["left", "right"]:
            raise Fault("Client", "Expected `left` and `right` in `pair`")
        try:
            result = (int(pair[0].text or "") + int(pair[1].text or "")) * int(scale.text or "")
        except ValueError as exc:
            raise Fault("Client", str(exc)) from None
        return f'<tns:AddResponse xmlns:tns="urn:calculator"><result>{result}</result></tns:AddResponse>'

    _serve(app, "1.1", calculator_wsdl, handle)
    return SoapApp(server=app)


TICKETS_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:tns="urn:tickets"
    targetNamespace="urn:tickets" elementFormDefault="qualified">
  <xs:simpleType name="TicketId"><xs:restriction base="xs:string">
    <xs:pattern value="T-[0-9a-f]{12}"/>
  </xs:restriction></xs:simpleType>
  <xs:element name="OpenTicket"><xs:complexType><xs:sequence>
    <xs:element name="subject" type="xs:string"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="OpenTicketResponse"><xs:complexType><xs:sequence>
    <xs:element name="ticket" type="tns:TicketId"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CloseTicket"><xs:complexType><xs:sequence>
    <xs:element name="ticket" type="tns:TicketId"/>
    <xs:element name="comment" type="xs:string" minOccurs="0"/>
  </xs:sequence></xs:complexType></xs:element>
  <xs:element name="CloseTicketResponse"><xs:complexType><xs:sequence>
    <xs:element name="closed" type="xs:boolean"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""
TICKET_ELEMENT = '<xs:element name="ticket" type="tns:TicketId"/>'
# A returned ticket inside a list, next to a comment the service never returns.
NESTED_TICKET_ELEMENT = f"""<xs:element name="result"><xs:complexType><xs:sequence>
      <xs:element name="total" type="xs:int"/>
      <xs:element name="item" minOccurs="0" maxOccurs="unbounded"><xs:complexType><xs:sequence>
        {TICKET_ELEMENT}
      </xs:sequence></xs:complexType></xs:element>
      <xs:element name="total" type="xs:int" minOccurs="0"/>
      <xs:element name="price" minOccurs="0"><xs:complexType><xs:simpleContent><xs:extension base="xs:decimal">
        <xs:attribute name="currency" type="xs:string"/>
      </xs:extension></xs:simpleContent></xs:complexType></xs:element>
      <xs:element name="comment" type="xs:string" minOccurs="0"/>
    </xs:sequence></xs:complexType></xs:element>"""
NESTED_TICKETS_XSD = TICKETS_XSD.replace(TICKET_ELEMENT, NESTED_TICKET_ELEMENT, 1)
TICKETS_OPERATIONS = ("OpenTicket", "CloseTicket")


def tickets_wsdl(address: str, xsd: str = TICKETS_XSD, operations: tuple[str, ...] = TICKETS_OPERATIONS) -> str:
    """WSDL of a service whose `CloseTicket` takes the identifier `OpenTicket` returns."""
    messages = "".join(
        f'<wsdl:message name="{name}In"><wsdl:part name="parameters" element="tns:{name}"/></wsdl:message>'
        f'<wsdl:message name="{name}Out"><wsdl:part name="parameters" element="tns:{name}Response"/></wsdl:message>'
        for name in operations
    )
    port_type = "".join(
        f'<wsdl:operation name="{name}"><wsdl:input message="tns:{name}In"/><wsdl:output message="tns:{name}Out"/>'
        "</wsdl:operation>"
        for name in operations
    )
    binding = "".join(
        f'<wsdl:operation name="{name}"><soap:operation soapAction="urn:tickets/{name}"/>'
        '<wsdl:input><soap:body use="literal"/></wsdl:input><wsdl:output><soap:body use="literal"/></wsdl:output>'
        "</wsdl:operation>"
        for name in operations
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Tickets" targetNamespace="urn:tickets" xmlns:tns="urn:tickets"
    xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="{BINDINGS["1.1"]}">
  <wsdl:types>{xsd}</wsdl:types>
  {messages}
  <wsdl:portType name="TicketsPort">{port_type}</wsdl:portType>
  <wsdl:binding name="TicketsBinding" type="tns:TicketsPort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    {binding}
  </wsdl:binding>
  <wsdl:service name="Tickets">
    <wsdl:port name="TicketsPort" binding="tns:TicketsBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def rpc_tickets_wsdl(address: str) -> str:
    """A service with every value as a message part of its own, where closing a ticket returns a receipt."""
    document = tickets_wsdl(address, operations=(*TICKETS_OPERATIONS, "GetReceipt")).replace(
        'style="document"', 'style="rpc"'
    )
    document = document.replace('<soap:body use="literal"/>', '<soap:body use="literal" namespace="urn:tickets"/>')
    for element, part in (
        ("OpenTicket", 'name="subject" type="xs:string"'),
        ("OpenTicketResponse", 'name="ticket" type="tns:TicketId"'),
        ("CloseTicket", 'name="ticket" type="tns:TicketId"'),
        ("CloseTicketResponse", 'name="receipt" type="tns:TicketId"'),
        ("GetReceipt", 'name="receipt" type="tns:TicketId"'),
        ("GetReceiptResponse", 'name="total" type="xs:int"'),
    ):
        document = document.replace(
            f'name="parameters" element="tns:{element}"', f'{part} xmlns:xs="http://www.w3.org/2001/XMLSchema"'
        )
    return document


def rpc_tickets() -> SoapApp:
    """Tickets service with rpc-style messages, where getting the receipt of a closed ticket fails on the server."""
    app = Flask("tickets")
    opened: set[str] = set()
    receipts: set[str] = set()

    def handle(payload: ElementTree.Element) -> str:
        if payload.tag == "{urn:tickets}OpenTicket":
            ticket = f"T-{uuid.uuid4().hex[:12]}"
            opened.add(ticket)
            return f'<t:OpenTicketResponse xmlns:t="urn:tickets"><ticket>{ticket}</ticket></t:OpenTicketResponse>'
        if payload.tag == "{urn:tickets}CloseTicket":
            if payload.findtext("ticket") not in opened:
                raise Fault("Client", "No such ticket")
            receipt = f"T-{uuid.uuid4().hex[:12]}"
            receipts.add(receipt)
            return f'<t:CloseTicketResponse xmlns:t="urn:tickets"><receipt>{receipt}</receipt></t:CloseTicketResponse>'
        if payload.findtext("receipt") not in receipts:
            raise Fault("Client", "No such receipt")
        raise Fault("Server", "KeyError: 'total'")

    _serve(app, "1.1", rpc_tickets_wsdl, handle)
    return SoapApp(server=app)


def tickets(*, crash_on_close: bool = False, nested: bool = False, query: bool = False) -> SoapApp:
    """Tickets service; with `crash_on_close`, closing a ticket that exists fails on the server.

    With `nested`, the opened ticket is returned inside a list. With `query`, the address has a required query string.
    """
    app = Flask("tickets")
    xsd = NESTED_TICKETS_XSD if nested else TICKETS_XSD
    schema = xmlschema.XMLSchema(xsd)
    opened: set[str] = set()

    def handle(payload: ElementTree.Element) -> str:
        if query and request.args.get("services") != "tickets":
            raise Fault("Client", "Requested services are missing")
        errors = [str(error.reason) for error in schema.iter_errors(payload)]
        if errors:
            raise Fault("Client", f"Invalid request: {errors[0]}")
        if payload.tag == "{urn:tickets}OpenTicket":
            ticket = f"T-{uuid.uuid4().hex[:12]}"
            opened.add(ticket)
            result = f"<ticket>{ticket}</ticket>"
            if nested:
                result = f"<result><total>1</total><item>{result}</item></result>"
            return f'<OpenTicketResponse xmlns="urn:tickets">{result}</OpenTicketResponse>'
        ticket = payload.findtext("{urn:tickets}ticket") or ""
        if ticket not in opened:
            raise Fault("Client", "No such ticket")
        if crash_on_close:
            raise Fault("Server", "KeyError: 'assignee'")
        opened.discard(ticket)
        return '<CloseTicketResponse xmlns="urn:tickets"><closed>true</closed></CloseTicketResponse>'

    suffix = "?services=tickets" if query else ""
    _serve(app, "1.1", lambda address: tickets_wsdl(f"{address}{suffix}", xsd), handle)
    return SoapApp(server=app, wsdl_query="wsdl&services=tickets" if query else "wsdl")
