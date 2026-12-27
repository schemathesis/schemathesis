"""SOAP service whose operations take values that others return."""

from __future__ import annotations

import io
import re
import uuid
from xml.etree import ElementTree

from flask import Flask, Response, request

from test.apps.catalog.soap.orders import BINDINGS, ENVELOPES
from test.apps.runtime import SoapApp

TYPES = """<xs:simpleType name="Code"><xs:restriction base="xs:string"><xs:pattern value="[TR]-[0-9a-f]{12}"/>
    </xs:restriction></xs:simpleType>
  <xs:simpleType name="Priority"><xs:restriction base="xs:string"><xs:enumeration value="low"/>
    <xs:enumeration value="high"/></xs:restriction></xs:simpleType>
  <xs:complexType name="Ticket"><xs:sequence><xs:element name="ticket" type="tns:Code"/>
    <xs:element name="queue" type="xs:int"/></xs:sequence></xs:complexType>"""
# Elements in the request and the response of each operation.
OPERATIONS = {
    "OpenTicket": (
        '<xs:element name="subject" type="xs:string"/>',
        '<xs:element name="total" type="xs:int"/>'
        '<xs:element name="item" type="tns:Ticket" minOccurs="0" maxOccurs="unbounded"/>',
    ),
    "CloseTicket": (
        '<xs:element name="ticket" type="tns:Code"/><xs:element name="queue" type="xs:int"/>'
        '<xs:element name="comment" type="xs:string" minOccurs="0"/>',
        '<xs:element name="receipt" type="tns:Code"/>',
    ),
    "GetReceipt": ('<xs:element name="receipt" type="tns:Code"/>', '<xs:element name="paid" type="xs:boolean"/>'),
}


def tickets_wsdl(
    address: str = "http://127.0.0.1:1/soap",
    operations: dict[str, tuple[str, str]] = OPERATIONS,
    types: str = TYPES,
    style: str = "document",
    use: str = "literal",
) -> str:
    """WSDL of a service with `operations`; in the rpc style, each of their elements is a message part."""
    elements = messages = port_type = binding = ""
    for name, contents in operations.items():
        for suffix, content in zip(("", "Response"), contents, strict=True):
            elements += (
                f'<xs:element name="{name}{suffix}"><xs:complexType><xs:sequence>{content}</xs:sequence>'
                "</xs:complexType></xs:element>"
            )
            parts = f'<wsdl:part name="parameters" element="tns:{name}{suffix}"/>'
            if style == "rpc":
                declared = re.findall(r'name="(\w+)" type="([\w:]+)"', content)
                parts = "".join(f'<wsdl:part name="{part}" type="{type_}"/>' for part, type_ in declared)
            messages += f'<wsdl:message name="{name}{suffix}">{parts}</wsdl:message>'
        port_type += (
            f'<wsdl:operation name="{name}"><wsdl:input message="tns:{name}"/>'
            f'<wsdl:output message="tns:{name}Response"/></wsdl:operation>'
        )
        body = f'<soap:body use="{use}" namespace="urn:tickets"/>'
        binding += (
            f'<wsdl:operation name="{name}"><soap:operation soapAction="urn:tickets/{name}"/>'
            f"<wsdl:input>{body}</wsdl:input><wsdl:output>{body}</wsdl:output></wsdl:operation>"
        )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions name="Tickets" targetNamespace="urn:tickets" xmlns:tns="urn:tickets"
    xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"
    xmlns:soap="{BINDINGS["1.1"]}">
  <wsdl:types><xs:schema targetNamespace="urn:tickets" elementFormDefault="qualified">
    {types}{elements}
  </xs:schema></wsdl:types>
  {messages}
  <wsdl:portType name="TicketsPort">{port_type}</wsdl:portType>
  <wsdl:binding name="TicketsBinding" type="tns:TicketsPort">
    <soap:binding style="{style}" transport="http://schemas.xmlsoap.org/soap/http"/>{binding}
  </wsdl:binding>
  <wsdl:service name="Tickets">
    <wsdl:port name="TicketsPort" binding="tns:TicketsBinding"><soap:address location="{address}"/></wsdl:port>
  </wsdl:service>
</wsdl:definitions>"""


def tickets_wsdl_with_session(address: str) -> str:
    """WSDL of the service with an optional SOAP header in every request."""
    document = tickets_wsdl(
        address,
        types=f"""{TYPES}<xs:element name="Session"><xs:complexType><xs:sequence>
    <xs:element name="token" type="xs:string"/><xs:element name="retries" type="xs:int"/>
  </xs:sequence></xs:complexType></xs:element>""",
    )
    message = '<wsdl:message name="Session"><wsdl:part name="session" element="tns:Session"/></wsdl:message>'
    header = '<soap:header message="tns:Session" part="session" use="literal"/>'
    return document.replace("<wsdl:portType", f"{message}<wsdl:portType").replace(
        "<wsdl:input><soap:body", f"<wsdl:input>{header}<soap:body"
    )


# Operations where one takes an attribute and a text with its attribute from what the other returns.
FOLDER_TYPES = """<xs:complexType name="Folder"><xs:sequence><xs:element name="title" type="xs:string"/></xs:sequence>
    <xs:attribute name="id" type="xs:string" use="required"/></xs:complexType>
  <xs:complexType name="Person"><xs:simpleContent><xs:extension base="xs:string">
    <xs:attribute name="realm" type="xs:string" use="required"/></xs:extension></xs:simpleContent></xs:complexType>"""
FOLDER_OPERATIONS = {
    "CreateFolder": (
        '<xs:element name="title" type="xs:string"/>',
        '<xs:element name="folder" type="tns:Folder"/><xs:element name="owner" type="tns:Person"/>',
    ),
    "RenameFolder": (
        '<xs:element name="target" type="tns:Folder"/><xs:element name="owner" type="tns:Person"/>',
        '<xs:element name="done" type="xs:boolean"/>',
    ),
}


def tickets(session_token: str | None = None) -> SoapApp:
    """Service that fails to find the receipt of a closed ticket; closing one takes both values that opening returns.

    With a session token, it refuses requests without a SOAP header that has it.
    """
    app = Flask("tickets")
    opened: dict[str, str] = {}
    receipts: set[str] = set()

    def value_of(payload: ElementTree.Element, name: str) -> str:
        return payload.findtext(f"{{urn:tickets}}{name}") or ""

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            wsdl = tickets_wsdl if session_token is None else tickets_wsdl_with_session
            return Response(wsdl(request.base_url), content_type="text/xml")
        envelope = ElementTree.fromstring(request.get_data())
        payload = envelope[-1][0]
        operation = payload.tag.rpartition("}")[2]
        code = uuid.uuid4().hex[:12]
        content = None
        fault = "Client"
        # A header is valid only with all of its elements.
        session = [element.text for element in envelope.findall(".//{urn:tickets}Session/*")]
        if session_token is not None and (len(session) != 2 or session[0] != session_token):
            operation = "session"
        elif operation == "OpenTicket":
            ticket, queue = f"T-{code}", str(int(code[:6], 16))
            opened[ticket] = queue
            content = f"<total>1</total><item><ticket>{ticket}</ticket><queue>{queue}</queue></item>"
        elif operation == "CloseTicket" and opened.get(value_of(payload, "ticket")) == value_of(payload, "queue"):
            receipts.add(f"R-{code}")
            content = f"<receipt>R-{code}</receipt>"
        elif operation == "GetReceipt" and value_of(payload, "receipt") in receipts:
            fault = "Server"
        return _answer(operation, content, fault)

    return SoapApp(server=app)


def _answer(operation: str, content: str | None, fault: str) -> Response:
    """Response of an operation with `content`, or a fault if there is none."""
    if content is None:
        return _fault(fault, f"No {operation}")
    return _envelope(f'<{operation}Response xmlns="urn:tickets">{content}</{operation}Response>', 200)


def _fault(code: str, reason: str) -> Response:
    return _envelope(
        f"<soap:Fault><faultcode>soap:{code}</faultcode><faultstring>{reason}</faultstring></soap:Fault>", 500
    )


def _envelope(body: str, status: int) -> Response:
    return Response(
        f'<soap:Envelope xmlns:soap="{ENVELOPES["1.1"]}"><soap:Body>{body}</soap:Body></soap:Envelope>',
        content_type="text/xml",
        status=status,
    )


def folders() -> SoapApp:
    """Service that fails to rename a folder it created if the request names the owner of the folder."""
    app = Flask("folders")
    owners: dict[str | None, tuple[str | None, str | None]] = {}

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(tickets_wsdl(request.base_url, FOLDER_OPERATIONS, FOLDER_TYPES), content_type="text/xml")
        payload = ElementTree.fromstring(request.get_data())[-1][0]
        operation = payload.tag.rpartition("}")[2]
        if operation == "CreateFolder":
            folder, realm = uuid.uuid4().hex, uuid.uuid4().hex
            owners[folder] = (realm, f"{realm}-user")
            return _answer(
                operation,
                f'<folder id="{folder}"><title>New</title></folder><owner realm="{realm}">{realm}-user</owner>',
                "Client",
            )
        target, owner = payload.find("{urn:tickets}target"), payload.find("{urn:tickets}owner")
        if target is None or owner is None:
            return _answer(operation, None, "Client")
        is_known = owners.get(target.get("id")) == (owner.get("realm"), owner.text)
        return _answer(operation, None, "Server" if is_known else "Client")

    return SoapApp(server=app)


def ticket_list() -> SoapApp:
    """Service that opens three tickets at once and fails to close the last one, which needs its own queue."""
    app = Flask("ticket-list")
    last: set[tuple[str | None, str | None]] = set()

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(tickets_wsdl(request.base_url), content_type="text/xml")
        payload = ElementTree.fromstring(request.get_data())[-1][0]
        operation = payload.tag.rpartition("}")[2]
        if operation == "OpenTicket":
            codes = [uuid.uuid4().hex[:12] for _ in range(3)]
            opened = [(f"T-{code}", str(int(code[:6], 16))) for code in codes]
            last.add(opened[-1])
            items = "".join(f"<item><ticket>{ticket}</ticket><queue>{queue}</queue></item>" for ticket, queue in opened)
            return _answer(operation, f"<total>3</total>{items}", "Client")
        closed = (payload.findtext("{urn:tickets}ticket"), payload.findtext("{urn:tickets}queue"))
        return _answer(operation, None, "Server" if closed in last else "Client")

    return SoapApp(server=app)


ENCODING = "http://schemas.xmlsoap.org/soap/encoding/"
XSD = "http://www.w3.org/2001/XMLSchema"
XSI = "http://www.w3.org/2001/XMLSchema-instance"


def array_type(name: str, items: str) -> str:
    """Type of an array in the SOAP encoding, e.g. with `xs:int[]` for `items`."""
    return f"""<xs:complexType name="{name}"><xs:complexContent>
    <xs:restriction xmlns:enc="{ENCODING}" base="enc:Array"><xs:attribute ref="enc:arrayType"
      xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" wsdl:arrayType="{items}"/></xs:restriction>
  </xs:complexContent></xs:complexType>"""


# Operations of an rpc/encoded service, where the values for one are in the array that the other returns.
ENCODED_TYPES = f"""{TYPES}{array_type("Labels", "xs:string[]")}{array_type("Tickets", "tns:Ticket[]")}
  <xs:complexType name="Contact"><xs:all><xs:element name="email" type="xs:string" nillable="true"/>
    <xs:element name="active" type="xs:boolean" minOccurs="0"/></xs:all></xs:complexType>
  <xs:complexType name="Request"><xs:sequence><xs:element name="labels" type="tns:Labels"/>
    <xs:element name="contact" type="tns:Contact"/>
    <xs:element name="related" type="tns:Tickets" minOccurs="0"/></xs:sequence></xs:complexType>"""
ENCODED_OPERATIONS = {
    "OpenTickets": (
        '<xs:element name="subject" type="xs:string"/><xs:element name="request" type="tns:Request"/>',
        '<xs:element name="tickets" type="tns:Tickets"/>',
    ),
    "CloseTicket": (
        '<xs:element name="ticket" type="tns:Code"/><xs:element name="queue" type="xs:int"/>',
        '<xs:element name="closed" type="xs:boolean"/>',
    ),
}


class EncodedReader:
    """Reads a request in the SOAP encoding only by what the request itself says about types."""

    def __init__(self, content: bytes) -> None:
        self.types: dict[ElementTree.Element, tuple[str, str]] = {}
        # Type and number of the items that arrays declare.
        self.arrays: dict[ElementTree.Element, tuple[tuple[str, str], int]] = {}
        self.root = self._parse(content)

    def _parse(self, content: bytes) -> ElementTree.Element:
        namespaces: list[tuple[str, str]] = []

        def resolve(name: str) -> tuple[str, str]:
            prefix, _, local = name.rpartition(":")
            return next(uri for known, uri in reversed(namespaces) if known == prefix), local

        events = ElementTree.iterparse(io.BytesIO(content), ("start-ns", "end-ns", "start"))
        for event, item in events:
            if event == "start-ns":
                namespaces.append(item)
            elif event == "end-ns":
                namespaces.pop()
            else:
                if f"{{{XSI}}}type" in item.attrib:
                    self.types[item] = resolve(item.attrib[f"{{{XSI}}}type"])
                if f"{{{ENCODING}}}arrayType" in item.attrib:
                    name, _, size = item.attrib[f"{{{ENCODING}}}arrayType"].removesuffix("]").partition("[")
                    self.arrays[item] = (resolve(name), int(size))
        return events.root

    def read(self, element: ElementTree.Element) -> object:
        if element.get(f"{{{XSI}}}nil") == "true":
            return None
        type_ = self.types[element]
        if type_ == (ENCODING, "Array"):
            items, size = self.arrays[element]
            assert size == len(element)
            assert not (element.text or "").strip()
            assert {self.types.get(child, items) for child in element} <= {items, type_}
            return [self.read(child) for child in element]
        text = element.text or ""
        is_text = type_ in ((XSD, "string"), ("urn:tickets", "Code"))
        if is_text or type_ in ((XSD, "int"), (XSD, "boolean")):
            assert not len(element)
        if type_ == (XSD, "int"):
            assert -(2**31) <= int(text) < 2**31
            return int(text)
        if type_ == (XSD, "boolean"):
            return {"true": True, "false": False}[text]
        if is_text:
            assert type_ == (XSD, "string") or re.fullmatch(r"[TR]-[0-9a-f]{12}", text)
            return text
        assert not text.strip()
        return {child.tag: self.read(child) for child in element}


def decode(content: bytes) -> tuple[str, dict[str, object]]:
    """Operation and arguments of a request in the SOAP encoding."""
    reader = EncodedReader(content)
    payload = reader.root[-1][0]
    assert payload.get(f"{{{ENVELOPES['1.1']}}}encodingStyle") == ENCODING
    return payload.tag.removeprefix("{urn:tickets}"), {child.tag: reader.read(child) for child in payload}


def encoded_tickets(*, fails: bool = False) -> SoapApp:
    """Rpc/encoded service that opens three tickets at once; if it `fails`, it does for the last one when closing it.

    It answers values it cannot read with a fault about the encoding.
    """
    app = Flask("encoded-tickets")
    received = app.config["received"] = []
    last: set[tuple[object, object]] = set()

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            document = tickets_wsdl(request.base_url, ENCODED_OPERATIONS, ENCODED_TYPES, style="rpc", use="encoded")
            return Response(document, content_type="text/xml")
        try:
            operation, arguments = decode(request.get_data())
        except (AssertionError, KeyError, ValueError):
            return _fault("Server", "SOAP-ERROR: Encoding: Violation of encoding rules")
        received.append(arguments)
        if operation == "CloseTicket":
            if fails and (arguments["ticket"], arguments["queue"]) in last:
                return _answer(operation, None, "Server")
            return _answer(operation, '<closed xmlns="">true</closed>', "Client")
        codes = [uuid.uuid4().hex[:12] for _ in range(3)]
        opened = [(f"T-{code}", int(code[:6], 16)) for code in codes]
        last.add(opened[-1])
        items = "".join(
            f'<item xsi:type="t:Ticket"><queue xsi:type="xsd:int">{queue}</queue>'
            f'<ticket xsi:type="t:Code">{ticket}</ticket></item>'
            for ticket, queue in opened
        )
        content = (
            f'<tickets xmlns="" xmlns:t="urn:tickets" xmlns:xsd="{XSD}" xmlns:xsi="{XSI}" xmlns:enc="{ENCODING}" '
            f'xsi:type="enc:Array" enc:arrayType="t:Ticket[3]">{items}</tickets>'
        )
        return _answer(operation, content, "Client")

    return SoapApp(server=app)


def failing_tickets() -> SoapApp:
    """Service that answers every call with the same server fault, at an address with a query string."""
    app = Flask("failing-tickets")

    @app.route("/soap", methods=["GET", "POST"])
    def soap() -> Response:
        if request.method == "GET":
            return Response(tickets_wsdl(f"{request.base_url}?v=2"), content_type="text/xml")
        return Response(
            f'<soap:Envelope xmlns:soap="{ENVELOPES["1.1"]}"><soap:Body><soap:Fault><faultcode>soap:Server</faultcode>'
            "<faultstring>Out of memory</faultstring></soap:Fault></soap:Body></soap:Envelope>",
            content_type="text/xml",
            status=500,
        )

    return SoapApp(server=app)
