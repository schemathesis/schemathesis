from functools import partial

import pytest
from hypothesis import settings

import schemathesis
import schemathesis.soap
from schemathesis.config import FuzzConfig
from schemathesis.core.errors import NoLinksFound
from schemathesis.core.failures import FailureGroup, ServerError
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.transforms import UNRESOLVABLE
from schemathesis.engine import Status, events, from_schema
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.meta import TestPhase
from schemathesis.generation.stateful.links import BodyLink
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.specs.soap.stateful import LinkedValues
from test.apps.catalog.soap import orders, tickets

OPEN, CLOSE, RECEIPT = "Tickets.OpenTicket", "Tickets.CloseTicket", "Tickets.GetReceipt"
FIRST, SECOND = "T-00000000000a", "T-00000000000b"
CLOSE_LINK = BodyLink(OPEN, CLOSE, {"ticket": "item/ticket", "queue": "item/queue"})
RECEIPT_LINK = BodyLink(CLOSE, RECEIPT, {"receipt": "receipt"})


def load(style="document", types=tickets.TYPES, **operations):
    """Schema of the tickets service; `operations` replace the request and response elements of its operations."""
    return schemathesis.soap.from_file(
        tickets.tickets_wsdl(operations={**tickets.OPERATIONS, **operations}, types=types, style=style)
    )


def links_of(schema):
    return schema.links


def element(name, type_, **attributes):
    extra = "".join(f' {key}="{value}"' for key, value in attributes.items())
    return f'<xs:element name="{name}" type="{type_}"{extra}/>'


def returned(content, name="OpenTicket"):
    return (
        f'<soap:Envelope xmlns:soap="{orders.ENVELOPES["1.1"]}"><soap:Body>'
        f'<{name}Response xmlns="urn:tickets">{content}</{name}Response></soap:Body></soap:Envelope>'
    ).encode()


def item(ticket, queue):
    return f"<item><ticket>{ticket}</ticket><queue>{queue}</queue></item>"


@pytest.fixture
def resolve(response_factory):
    def resolve(schema, path, content, operation="OpenTicket"):
        response = response_factory.core(content=content, content_type="text/xml")
        output = StepOutput(response=response, case=schema["Tickets"][operation].Case(body={}))
        return schema.resolve_link_value(ParameterLocation.BODY, path, output, None)

    return resolve


def test_values_reach_operations_that_take_them(ctx):
    schema = schemathesis.soap.from_url(ctx.soap.serve(tickets.tickets()).wsdl_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    # Only the receipt of a ticket that was opened and then closed fails.
    with pytest.raises(FailureGroup) as exc:
        schema.as_state_machine().run()
    assert [(type(failure), failure.operation) for failure in exc.value.exceptions] == [(ServerError, RECEIPT)]


@pytest.mark.parametrize(
    ("service", "operation"),
    [
        (tickets.folders, "Tickets.RenameFolder"),
        (tickets.ticket_list, CLOSE),
        (partial(tickets.encoded_tickets, fails=True), CLOSE),
    ],
    ids=["attributes", "last-item-of-a-list", "last-item-of-an-encoded-array"],
)
def test_values_of_other_kinds_reach_operations_that_take_them(ctx, service, operation):
    schema = schemathesis.soap.from_url(ctx.soap.serve(service()).wsdl_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    with pytest.raises(FailureGroup) as exc:
        schema.as_state_machine().run()
    assert [(type(failure), failure.operation) for failure in exc.value.exceptions] == [(ServerError, operation)]


SUBJECT = element("subject", "xs:string")
CODE = element("ticket", "tns:Code")
TOTAL = element("total", "xs:int")
SIZE = '<xs:element name="size"><xs:simpleType><xs:restriction base="xs:int"/></xs:simpleType></xs:element>'


@pytest.mark.parametrize(
    ("operations", "expected"),
    [
        ({}, [CLOSE_LINK, RECEIPT_LINK]),
        ({"OpenTicket": (SUBJECT, element("ticket", "xs:string"))}, [RECEIPT_LINK]),
        ({"OpenTicket": (SUBJECT, element("number", "tns:Code"))}, [RECEIPT_LINK]),
        ({"OpenTicket": (SUBJECT + CODE, CODE)}, [RECEIPT_LINK]),
        (
            {"OpenTicket": (SUBJECT + CODE, element("item", "tns:Ticket"))},
            [CLOSE_LINK, RECEIPT_LINK],
        ),
        (
            {"CloseTicket": (element("ticket", "tns:Code", maxOccurs="2"), SUBJECT)},
            [BodyLink(CLOSE, OPEN, {"subject": "subject"})],
        ),
        (
            {"CloseTicket": (f"<xs:choice>{CODE}{SUBJECT}</xs:choice>", SUBJECT)},
            [BodyLink(CLOSE, OPEN, {"subject": "subject"})],
        ),
        (
            {"OpenTicket": (SUBJECT, f"<xs:choice>{CODE}{element('error', 'xs:string')}</xs:choice>")},
            [BodyLink(OPEN, CLOSE, {"ticket": "ticket"}), RECEIPT_LINK],
        ),
        (
            {
                "OpenTicket": (SUBJECT, element("open", "xs:boolean") + element("priority", "tns:Priority")),
                "CloseTicket": (element("open", "xs:boolean") + element("priority", "tns:Priority"), ""),
            },
            [],
        ),
        ({"OpenTicket": (SUBJECT, SIZE), "CloseTicket": (SIZE, "")}, []),
        (
            {"OpenTicket": (SUBJECT, CODE + element("item", "tns:Ticket"))},
            [BodyLink(OPEN, CLOSE, {"ticket": "ticket", "queue": "item/queue"}), RECEIPT_LINK],
        ),
        (
            {"OpenTicket": (SUBJECT, CODE + TOTAL + CODE), "CloseTicket": (CODE + SUBJECT + CODE, "")},
            [BodyLink(OPEN, CLOSE, {"ticket": "ticket"})],
        ),
        (
            {"CloseTicket": (element("ticket", "tns:Code", fixed=FIRST) + element("queue", "xs:int"), "")},
            [BodyLink(OPEN, CLOSE, {"queue": "item/queue"})],
        ),
        ({"GetReceipt": (element("receipt", "tns:Code", fixed="R-00000000000a"), "")}, [CLOSE_LINK]),
        ({"OpenTicket": (element("subject", "xs:string", fixed="New"), SUBJECT), "CloseTicket": (SUBJECT, "")}, []),
        (
            {
                "types": tickets.TYPES + element("kind", "xs:string", abstract="true"),
                "OpenTicket": (SUBJECT, element("kind", "xs:string")),
                "CloseTicket": ('<xs:element ref="tns:kind" minOccurs="0"/>', ""),
            },
            [],
        ),
    ],
    ids=[
        "tickets",
        "different-types",
        "different-names",
        "only-repeats-its-request",
        "repeats-one-of-the-values",
        "list-in-the-request",
        "choice-in-the-request",
        "choice-in-the-response",
        "values-that-generation-covers",
        "types-of-their-own",
        "same-name-at-several-depths",
        "repeated-names",
        "one-of-the-values-is-fixed",
        "fixed-value",
        "only-repeats-a-fixed-value",
        "abstract-element",
    ],
)
def test_infer_links(operations, expected):
    assert links_of(load(**operations)) == expected


def attribute(name, type_, **attributes):
    return element(name, type_, **attributes).replace("xs:element", "xs:attribute")


def object_type(name, *attributes, content=element("title", "xs:string")):
    return f'<xs:complexType name="{name}"><xs:sequence>{content}</xs:sequence>{"".join(attributes)}</xs:complexType>'


def text_type(name, *attributes, base="xs:string"):
    return (
        f'<xs:complexType name="{name}"><xs:simpleContent><xs:extension base="{base}">{"".join(attributes)}'
        "</xs:extension></xs:simpleContent></xs:complexType>"
    )


ID = attribute("id", "xs:string", use="required")
FOLDER = object_type("Folder", ID)
FOLDER_ELEMENT, TARGET = element("folder", "tns:Folder"), element("target", "tns:Folder")
PERSON = text_type("Person", attribute("realm", "xs:string", use="required"))
OWNER = element("owner", "tns:Person")
RATIO = """<xs:simpleType name="Ratio">
  <xs:restriction base="xs:double"><xs:minInclusive value="0"/></xs:restriction>
</xs:simpleType>"""


def restricted_type(base, kind, content):
    return (
        f'<xs:complexType name="Restricted"><xs:{kind}Content><xs:restriction base="tns:{base}">{content}'
        f"</xs:restriction></xs:{kind}Content></xs:complexType>"
    )


def restricted_folder(id_):
    return restricted_type("Folder", "complex", f"<xs:sequence>{element('title', 'xs:string')}</xs:sequence>{id_}")


ONE_ID = restricted_folder(attribute("id", "xs:string", use="required", fixed="1"))


@pytest.mark.parametrize(
    ("types", "returned", "taken", "expected"),
    [
        (FOLDER, FOLDER_ELEMENT, TARGET, {"target/@id": "folder/@id"}),
        (FOLDER + object_type("Mailbox", ID), FOLDER_ELEMENT, element("target", "tns:Mailbox"), None),
        (FOLDER, FOLDER_ELEMENT, element("id", "xs:string"), None),
        (object_type("Folder", attribute("id", "xs:string")), FOLDER_ELEMENT, TARGET, None),
        (object_type("Folder", attribute("id", "xs:string", use="required", fixed="1")), FOLDER_ELEMENT, TARGET, None),
        (object_type("Folder", attribute("id", "tns:Priority", use="required")), FOLDER_ELEMENT, TARGET, None),
        (FOLDER, FOLDER_ELEMENT, element("target", "tns:Folder", minOccurs="0"), None),
        (FOLDER, FOLDER_ELEMENT, element("target", "tns:Folder", nillable="true"), None),
        (FOLDER, FOLDER_ELEMENT, element("target", "tns:Folder", maxOccurs="2"), None),
        (PERSON, OWNER, OWNER, {"owner": "owner"}),
        (PERSON, OWNER, element("owner", "tns:Person", minOccurs="0"), {"owner": "owner"}),
        (object_type("Person", ID, content=""), OWNER, OWNER, {"owner": "owner"}),
        (PERSON, OWNER, element("recipient", "tns:Person"), None),
        (PERSON + text_type("Group", ID), OWNER, element("owner", "tns:Group"), None),
        (PERSON, OWNER, element("owner", "tns:Person", maxOccurs="2"), None),
        (PERSON.replace("<xs:complexType", '<xs:complexType abstract="true"'), OWNER, OWNER, None),
        (object_type("Person", content=""), OWNER, OWNER, None),
        (PERSON, OWNER, element("owner", "tns:Person", fixed="U-1"), None),
        (
            PERSON + element("owner", "tns:Person", abstract="true"),
            OWNER,
            '<xs:element ref="tns:owner" minOccurs="0"/>',
            None,
        ),
        (FOLDER + ONE_ID, FOLDER_ELEMENT, TARGET, None),
        (
            FOLDER + restricted_folder(attribute("id", "tns:Priority", use="required")),
            FOLDER_ELEMENT,
            TARGET,
            None,
        ),
        (FOLDER.replace("<xs:complexType", '<xs:complexType abstract="true"') + ONE_ID, FOLDER_ELEMENT, TARGET, None),
        # The linked element has the declared type.
        (
            PERSON + restricted_type("Person", "simple", '<xs:enumeration value="U-1"/>'),
            OWNER,
            OWNER,
            {"owner": "owner"},
        ),
    ],
    ids=[
        "attribute",
        "attribute-of-another-type",
        "attribute-to-element",
        "optional-attribute",
        "fixed-attribute",
        "attribute-that-generation-covers",
        "element-can-be-left-out",
        "element-can-be-nil",
        "element-in-a-list",
        "text-with-attributes",
        "optional-text-with-attributes",
        "only-attributes",
        "text-with-attributes-in-another-element",
        "text-with-other-attributes",
        "list-of-texts-with-attributes",
        "abstract-type",
        "nothing-inside",
        "fixed-text-with-attributes",
        "abstract-element",
        "derived-type-with-a-fixed-attribute",
        "derived-type-with-fewer-values",
        "abstract-type-with-a-fixed-attribute-in-the-derived-one",
        "text-with-attributes-in-a-derived-type",
    ],
)
def test_infer_links_from_attributes(types, returned, taken, expected):
    schema = load(types=tickets.TYPES + types, OpenTicket=(SUBJECT, returned), CloseTicket=(taken, ""))
    assert links_of(schema) == ([BodyLink(OPEN, CLOSE, expected)] if expected else [])


def test_infer_links_from_message_parts():
    operations = {"OpenTicket": (SUBJECT, element("receipt", "tns:Code") + element("item", "tns:Ticket"))}
    assert links_of(load("rpc", **operations)) == [
        CLOSE_LINK,
        BodyLink(OPEN, RECEIPT, {"receipt": "receipt"}),
        RECEIPT_LINK,
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('<wsdl:output message="tns:OpenTicketResponse"/>', ""),
        ('<wsdl:part name="parameters" element="tns:OpenTicketResponse"/>', ""),
        ('element="tns:OpenTicketResponse"', 'type="tns:Ticket"'),
        ('element="tns:OpenTicketResponse"', 'element="tns:total"'),
    ],
    ids=["one-way", "empty", "type-in-the-document-style", "simple"],
)
def test_operations_without_links(old, new):
    types = f'{tickets.TYPES}<xs:element name="total" type="xs:int"/>'
    operations = {name: tickets.OPERATIONS[name] for name in ("OpenTicket", "CloseTicket")}
    document = tickets.tickets_wsdl(operations=operations, types=types)
    assert old in document
    assert links_of(schemathesis.soap.from_file(document.replace(old, new))) == []


def load_encoded(types=tickets.ENCODED_TYPES, use="encoded", **operations):
    operations = {**tickets.ENCODED_OPERATIONS, **operations}
    return schemathesis.soap.from_file(tickets.tickets_wsdl(operations=operations, types=types, style="rpc", use=use))


OPEN_ALL = "Tickets.OpenTickets"
QUEUES = element("queues", "tns:Queues")
GROUPS = tickets.array_type("Groups", "tns:Tickets[]")


@pytest.mark.parametrize(
    ("types", "returned", "taken", "expected"),
    [
        ("", element("tickets", "tns:Tickets"), CODE, {"ticket": "tickets/*/ticket"}),
        (GROUPS, element("groups", "tns:Groups"), CODE, {"ticket": "groups/*/*/ticket"}),
        ("", CODE, CODE, {"ticket": "ticket"}),
        # An array has no value of its own to pass on.
        (tickets.array_type("Queues", "xs:int[]"), QUEUES, QUEUES, None),
        (tickets.array_type("Queues", "xs:int[,]"), QUEUES, element("total", "xs:int"), None),
    ],
    ids=["array", "array-of-arrays", "simple", "same-array", "unsupported-array"],
)
def test_infer_links_from_encoded_messages(types, returned, taken, expected):
    schema = load_encoded(tickets.ENCODED_TYPES + types, OpenTickets=(SUBJECT, returned), CloseTicket=(taken, ""))
    assert links_of(schema) == ([BodyLink(OPEN_ALL, CLOSE, expected)] if expected else [])


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tickets/*/ticket", FIRST),
        ("tickets/*[2]/ticket", SECOND),
        ("tickets/*[5]/ticket", SECOND),
        ("tickets/*[2]/queue", UNRESOLVABLE),
    ],
    ids=["first", "position", "shorter-array", "nil"],
)
def test_value_from_an_encoded_array(resolve, path, expected):
    items = f'''<item><ticket>{FIRST}</ticket><queue>1</queue></item>
      <Ticket><queue xmlns:i="{tickets.XSI}" i:nil="true"/><ticket>{SECOND}</ticket></Ticket>'''
    content = returned(f'<tickets xmlns="">{items}</tickets>', "OpenTickets")
    assert resolve(load_encoded(), path, content, "OpenTickets") == expected


def test_infer_links_from_a_shared_element():
    size = '<xs:element ref="tns:size"/>'
    schema = load(types=tickets.TYPES + SIZE, OpenTicket=(SUBJECT, size), CloseTicket=(size, ""))
    assert links_of(schema) == [BodyLink(OPEN, CLOSE, {"size": "size"})]


def test_type_that_contains_itself(resolve):
    types = tickets.TYPES.replace(
        '<xs:element name="ticket"',
        '<xs:element name="previous" type="tns:Ticket" minOccurs="0"/><xs:element name="ticket"',
    )
    schema = load(types=types)
    assert links_of(schema) == [CLOSE_LINK, RECEIPT_LINK]
    content = f"<total>1</total><item><previous>{item('T-1', 1)[6:-7]}</previous><ticket>T-00000000000b</ticket></item>"
    assert resolve(schema, "item/ticket", returned(content)) == "T-00000000000b"


FAULT = "<soap:Fault><faultcode>soap:Client</faultcode><faultstring>No</faultstring></soap:Fault>"


@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        ("item/ticket", returned(item(FIRST, 1) + item(SECOND, 2)), FIRST),
        ("item/queue", returned(item(FIRST, 0) + item(SECOND, 2)), 0),
        ("item/queue", returned(item(FIRST, " 7 ")), 7),
        ("item/ticket", returned("<total>0</total>"), UNRESOLVABLE),
        ("item/ticket", returned("<item><ticket/></item>"), UNRESOLVABLE),
        ("item/ticket", returned(item("wrong", 1)), UNRESOLVABLE),
        ("item/queue", returned(item(FIRST, "many")), UNRESOLVABLE),
        ("item/ticket", returned("").replace(b"</OpenTicketResponse>", b"").replace(b"<Open", b"<!--"), UNRESOLVABLE),
        ("item/ticket", b"not xml", UNRESOLVABLE),
        ("unknown", returned("<unknown>1</unknown>"), UNRESOLVABLE),
        ("item[2]/ticket", returned(item(FIRST, 1) + item(SECOND, 2)), SECOND),
        ("item[7]/ticket", returned(item(FIRST, 1) + item(SECOND, 2)), SECOND),
        ("item[2]/ticket", returned(item(FIRST, 1) + "<item><queue>2</queue></item>"), UNRESOLVABLE),
    ],
    ids=[
        "first-of-several",
        "zero",
        "spaces",
        "absent",
        "empty",
        "breaks-its-type",
        "not-a-number",
        "malformed",
        "not-xml",
        "undeclared",
        "second-item",
        "shorter-list",
        "absent-in-the-item",
    ],
)
def test_value_from_a_response(resolve, path, content, expected):
    assert resolve(load(), path, content) == expected


@pytest.mark.parametrize(
    ("type_", "content", "expected"),
    [
        (PERSON, '<owner realm="users">U-1</owner>', {"@realm": "users", "$value": "U-1"}),
        (PERSON, '<owner/><owner realm="users">U-1</owner>', {"@realm": "users", "$value": "U-1"}),
        (PERSON, '<owner realm="users" other="1">U-1</owner>', {"@realm": "users", "$value": "U-1"}),
        (PERSON, "<owner>U-1</owner>", UNRESOLVABLE),
        (PERSON, '<owner realm="users"/>', UNRESOLVABLE),
        (text_type("Person", attribute("age", "xs:int")), "<owner>U-1</owner>", {"$value": "U-1"}),
        (text_type("Person", attribute("age", "xs:int")), '<owner age="old">U-1</owner>', UNRESOLVABLE),
        (RATIO + text_type("Person", attribute("age", "xs:int"), base="tns:Ratio"), "<owner>NaN</owner>", UNRESOLVABLE),
        (object_type("Person", attribute("age", "xs:int"), content=""), '<owner age="7"/>', {"@age": 7}),
        (
            text_type("Person", attribute("realm", "xs:string", form="qualified")),
            '<owner xmlns:t="urn:tickets" t:realm="users">U-1</owner>',
            {"@realm": "users", "$value": "U-1"},
        ),
        (object_type("Person", attribute("age", "xs:int"), content=""), "<owner/>", UNRESOLVABLE),
        (
            text_type("Person", attribute("realm", "xs:string", fixed="users")),
            '<owner realm="a">U-1</owner><owner realm="users">U-2</owner>',
            {"@realm": "users", "$value": "U-2"},
        ),
    ],
    ids=[
        "text-and-attribute",
        "incomplete-one-before",
        "undeclared-attribute",
        "without-a-required-attribute",
        "without-text",
        "without-an-optional-attribute",
        "invalid-attribute",
        "not-a-number-with-a-limit",
        "only-attributes",
        "attribute-with-a-namespace",
        "nothing-inside",
        "another-value-of-a-fixed-attribute",
    ],
)
def test_text_with_attributes_from_a_response(resolve, type_, content, expected):
    schema = load(types=tickets.TYPES + type_, OpenTicket=(SUBJECT, OWNER))
    assert resolve(schema, "owner", returned(content)) == expected


def test_attribute_with_a_namespace(resolve):
    qualified = ID.replace("<xs:attribute", '<xs:attribute form="qualified"')
    types = tickets.TYPES + object_type("Folder", qualified)
    schema = load(types=types, OpenTicket=(SUBJECT, FOLDER_ELEMENT), CloseTicket=(TARGET, ""))
    [link] = links_of(schema)
    assert link.fields == {"target/@id": "folder/@id"}
    value = resolve(schema, "folder/@id", returned('<folder xmlns:t="urn:tickets" t:id="F-1"/>'))
    case = schema["Tickets"]["CloseTicket"].Case(body={"target": {"title": "New"}})
    schema.write_link_value(case, ParameterLocation.BODY, "target/@id", None, value)
    assert case.body == {"target": {"title": "New", "@id": "F-1"}}
    assert schema.read_link_value(case, ParameterLocation.BODY, "target/@id", "folder/@id", "") == "F-1"


def test_attribute_of_an_element_that_a_hook_removed():
    schema = load(types=tickets.TYPES + FOLDER, CloseTicket=(TARGET, ""))
    case = schema["Tickets"]["CloseTicket"].Case(body={})
    schema.write_link_value(case, ParameterLocation.BODY, "target/@id", None, "F-1")
    assert case.body == {}


def test_no_value_from_a_fault_or_an_empty_body(resolve):
    empty = returned("").replace(b'<OpenTicketResponse xmlns="urn:tickets"></OpenTicketResponse>', b"")
    fault = empty.replace(b"<soap:Body>", b"<soap:Body>" + FAULT.encode())
    assert [resolve(load(), "item/ticket", content) for content in (empty, fault)] == [UNRESOLVABLE, UNRESOLVABLE]


DETAIL_FAULT = f"""<f:Fault xmlns:f="{orders.ENVELOPES["1.1"]}"><faultcode>f:Client</faultcode>
  <faultstring>No</faultstring><detail>No ticket</detail></f:Fault>"""
DETAIL_FAULT_12 = f"""<f:Fault xmlns:f="{orders.ENVELOPES["1.2"]}"><f:Code><f:Value>f:Sender</f:Value></f:Code>
  <f:Reason><f:Text xml:lang="en">No</f:Text></f:Reason><f:Detail>No ticket</f:Detail></f:Fault>"""


@pytest.mark.parametrize(
    ("use", "version", "name", "body", "expected"),
    [
        ("literal", "1.1", "detail", DETAIL_FAULT, None),
        ("literal", "1.2", "Detail", DETAIL_FAULT_12, None),
        ("literal", "1.2", "detail", DETAIL_FAULT, None),
        ("literal", "1.1", "Detail", DETAIL_FAULT_12, None),
        ("literal", "1.1", "detail", "<Fault><detail>No ticket</detail></Fault>", None),
        ("literal", "1.1", "detail", '<Error xmlns="urn:tickets"><detail>No ticket</detail></Error>', None),
        ("literal", "1.1", "detail", "<OpenTicketResponse><detail>Opened</detail></OpenTicketResponse>", "Opened"),
        ("encoded", "1.1", "detail", DETAIL_FAULT, None),
        ("encoded", "1.1", "Detail", DETAIL_FAULT_12, None),
        ("encoded", "1.1", "detail", "<Fault><detail>No ticket</detail></Fault>", None),
        ("encoded", "1.1", "detail", "<Result><detail>Opened</detail></Result>", "Opened"),
        (
            "encoded",
            "1.1",
            "detail",
            "<multiRef><detail>Other</detail></multiRef><OpenTicketResponse><detail>Opened</detail></OpenTicketResponse>",
            "Opened",
        ),
    ],
    ids=[
        "fault-1.1",
        "fault-1.2",
        "fault-1.1-in-the-other-envelope",
        "fault-1.2-in-the-other-envelope",
        "fault-without-a-namespace",
        "another-element",
        "output-without-its-namespace",
        "encoded-fault",
        "encoded-fault-1.2-in-the-other-envelope",
        "encoded-fault-without-a-namespace",
        "encoded-output-with-another-name",
        "encoded-output-after-another-element",
    ],
)
def test_values_only_from_the_output(resolve, response_factory, use, version, name, body, expected):
    text = element(name, "xs:string")
    operations = {"OpenTicket": (SUBJECT, text), "CloseTicket": (text, "")}
    style = "rpc" if use == "encoded" else "document"
    schema = schemathesis.soap.from_file(tickets.tickets_wsdl(operations=operations, style=style, use=use))
    content = f'<s:Envelope xmlns:s="{orders.ENVELOPES[version]}"><s:Body>{body}</s:Body></s:Envelope>'.encode()
    operations = {label: schema["Tickets"][label.partition(".")[2]] for label in (OPEN, CLOSE)}
    candidates = schema.iter_link_candidates(
        operation=operations[OPEN],
        case=operations[OPEN].Case(body={"subject": ""}),
        response=response_factory.core(content=content, content_type="text/xml"),
        operations_by_label=operations,
        excluded_labels=set(),
    )
    linked = [candidate.overrides["body"].values for candidate in candidates]
    assert linked == ([] if expected is None else [{name: expected}])
    assert resolve(schema, name, content) == (UNRESOLVABLE if expected is None else expected)


@pytest.mark.parametrize(
    ("type_", "text", "expected"),
    [
        ("xs:decimal", "12345678901234567890.10", "12345678901234567890.10"),
        # More than a 64-bit float can hold.
        ("xs:decimal", f"{'9' * 320}.5", f"{'9' * 320}.5"),
        ("xs:integer", "12345678901234567890", 12345678901234567890),
        ("xs:double", "1e3", "1e3"),
        ("xs:date", "2026-12-26", "2026-12-26"),
        ("xs:date", "99999999999-01-01", "99999999999-01-01"),
    ],
)
def test_linked_value_is_sent_as_it_was_returned(resolve, type_, text, expected):
    schema = load(OpenTicket=(SUBJECT, element("ref", type_)), CloseTicket=(element("ref", type_), SUBJECT))
    value = resolve(schema, "ref", returned(f"<ref>{text}</ref>"))
    assert value == expected
    case = schema["Tickets"]["CloseTicket"].Case(body={"ref": None})
    schema.write_link_value(case, ParameterLocation.BODY, "ref", None, value)
    assert f">{text}</ref>" in case.as_transport_kwargs()["data"].decode()


def test_value_from_message_parts(resolve):
    schema = load("rpc", OpenTicket=(SUBJECT, element("ticket", "tns:Code")))
    content = returned("", "OpenTicket").replace(
        b'<OpenTicketResponse xmlns="urn:tickets">',
        f'<x:OpenTicketResponse xmlns:x="urn:tickets"><ticket>{FIRST}</ticket>'.encode(),
    )
    assert resolve(schema, "ticket", content.replace(b"</Open", b"</x:Open")) == FIRST


def test_body_that_a_hook_serialized_is_sent_unchanged(ctx):
    schema = schemathesis.soap.from_url(ctx.soap.serve(tickets.tickets()).wsdl_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])

    @schema.hook
    def map_body(context, body):
        return returned("", "Other") if context.operation.label == CLOSE else body

    schema.as_state_machine().run()


def test_links_follow_filters():
    schema = load().exclude(name=CLOSE)
    with pytest.raises(NoLinksFound, match="excluded by filters"):
        schema.as_state_machine()


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, {OPEN: set(GenerationMode), CLOSE: set(GenerationMode)}),
        ({"generation": {"mode": "positive"}}, {OPEN: {GenerationMode.POSITIVE}, CLOSE: {GenerationMode.POSITIVE}}),
        ({"generation": {"mode": "negative"}}, {OPEN: {GenerationMode.NEGATIVE}, CLOSE: set(GenerationMode)}),
        (
            {
                "operations": [
                    {"include-name": OPEN, "generation": {"mode": "positive"}},
                    {"include-name": CLOSE, "generation": {"mode": "negative"}},
                ]
            },
            {OPEN: {GenerationMode.POSITIVE}, CLOSE: set(GenerationMode)},
        ),
    ],
    ids=["default", "positive", "negative", "by-operation"],
)
def test_linked_requests_in_the_configured_modes(ctx, config, expected):
    url = ctx.soap.serve(tickets.tickets()).wsdl_url
    schema = schemathesis.soap.from_url(url, config=schemathesis.Config.from_dict(config))
    assert schema.apply_stateful_inference(None).total == 2
    seen = {}

    class Workflow(schema.as_state_machine()):
        def validate_response(self, response, case, **kwargs):
            # A value from a response can repair the request that takes it.
            seen.setdefault(case.operation.label, set()).add(case.meta.generation.mode)

    # Invalid requests are rare among valid ones.
    Workflow.run(settings=settings(max_examples=60, deadline=None, database=None))
    assert {OPEN: seen[OPEN], CLOSE: seen[CLOSE]} == expected


def test_linked_operation_with_nothing_to_negate():
    document = tickets.tickets_wsdl().replace('<wsdl:part name="parameters" element="tns:OpenTicket"/>', "")
    config = schemathesis.Config.from_dict({"generation": {"mode": "negative"}})
    operation = schemathesis.soap.from_file(document, config=config)["Tickets"]["OpenTicket"]
    strategy = operation.as_strategy(generation_mode=GenerationMode.NEGATIVE, phase=TestPhase.STATEFUL)
    # The request still gives values to the operations that follow.
    assert [case.meta.generation.mode for case in generate_many(strategy, 1)] == [GenerationMode.POSITIVE]


def test_invalid_request_with_linked_values():
    strategy = load()["Tickets"]["CloseTicket"].as_strategy(
        generation_mode=GenerationMode.NEGATIVE, body=LinkedValues({"ticket": FIRST, "queue": 7})
    )
    for case in generate_many(strategy, 10):
        assert (case.body["ticket"], case.body["queue"]) == (FIRST, 7)
        assert case.meta.generation.mode.is_negative


@pytest.mark.parametrize(
    "document",
    [
        orders.calculator_wsdl("http://127.0.0.1:1/soap"),
        tickets.tickets_wsdl(
            operations={
                "OpenTicket": (SUBJECT, element("ref", "xs:ENTITY")),
                "CloseTicket": (element("ref", "xs:ENTITY"), ""),
            }
        ),
    ],
    ids=["no-common-values", "request-that-cannot-be-generated"],
)
def test_no_links(document):
    schema = schemathesis.soap.from_file(document)
    assert schema.apply_stateful_inference(None).total == 0
    with pytest.raises(NoLinksFound, match="No operations pass values to each other"):
        schema.as_state_machine()


def failing_operations(stream):
    """Operations with failed checks in the first scenario that finds a failure."""
    for event in stream:
        if isinstance(event, (events.ScenarioFinished, events.FuzzScenarioFinished)) and event.status == Status.FAILURE:
            stream.stop()
            recorder = event.recorder
            return {
                recorder.cases[case_id].value.operation.label
                for case_id, checks in recorder.checks.items()
                if any(check.status == Status.FAILURE for check in checks)
            }
    return None


@pytest.mark.parametrize("mode", ["run", "fuzz"])
def test_linked_operations_in_the_engine(ctx, mode):
    schema = schemathesis.soap.from_url(ctx.soap.serve(tickets.tickets()).wsdl_url)
    schema.config.generation.update(modes=[GenerationMode.POSITIVE])
    assert schema.apply_stateful_inference(None).total == 2
    engine = from_schema(schema)
    # `fuzz` never ends on its own.
    stream = engine.execute() if mode == "run" else engine.fuzz(FuzzConfig(max_time=30))
    # The planted error needs a receipt of a ticket that was opened and closed before.
    assert failing_operations(stream) == {RECEIPT}


@pytest.mark.parametrize(
    ("fuzzed", "excluded", "content", "expected"),
    [
        ({OPEN, CLOSE}, set(), item(FIRST, 7), [(CLOSE, {"ticket": FIRST, "queue": 7})]),
        ({OPEN, CLOSE}, set(), f"<item><ticket>{FIRST}</ticket></item>", [(CLOSE, {"ticket": FIRST})]),
        (
            {OPEN, CLOSE},
            set(),
            # An item without values is passed over.
            f"{item(FIRST, 7)}<item/><item><ticket/><queue>9</queue></item>{item(SECOND, 8)}",
            [
                (CLOSE, {"ticket": FIRST, "queue": 7}),
                (CLOSE, {"queue": 9}),
                (CLOSE, {"ticket": SECOND, "queue": 8}),
            ],
        ),
        ({OPEN, CLOSE}, set(), "<total>0</total>", []),
        ({OPEN, CLOSE}, set(), "<", []),
        ({OPEN}, set(), item(FIRST, 7), []),
        ({OPEN, CLOSE}, {CLOSE}, item(FIRST, 7), []),
    ],
    ids=[
        "linked",
        "one-of-the-values",
        "several-items",
        "no-values",
        "not-xml",
        "target-not-fuzzed",
        "target-excluded",
    ],
)
def test_link_candidates(response_factory, fuzzed, excluded, content, expected):
    schema = load()
    operations = {label: schema["Tickets"][label.partition(".")[2]] for label in fuzzed}
    candidates = schema.iter_link_candidates(
        operation=operations[OPEN],
        case=operations[OPEN].Case(body={"subject": ""}),
        response=response_factory.core(content=returned(content), content_type="text/xml"),
        operations_by_label=operations,
        excluded_labels=excluded,
    )
    bodies = [
        (candidate.target.label, generate_many(candidate.target.as_strategy(**candidate.overrides), 1)[0].body)
        for candidate in candidates
    ]
    assert [label for label, _ in bodies] == [label for label, _ in expected]
    for (_, body), (_, values) in zip(bodies, expected, strict=True):
        assert body.items() >= values.items()
        assert body.keys() >= {"ticket", "queue"}


def test_link_candidates_from_several_lists(response_factory):
    queue = object_type("Queue", content=element("queue", "xs:int") + element("ticket", "tns:Code", maxOccurs="9"))
    schema = load(
        types=tickets.TYPES + queue,
        OpenTicket=(
            SUBJECT,
            element("list", "tns:Queue", maxOccurs="9") + element("comment", "xs:string", maxOccurs="9"),
        ),
    )
    codes = [f"T-00000000000{index}" for index in range(4)]
    content = (
        f"<list><queue>1</queue><ticket>{codes[0]}</ticket><ticket>{codes[1]}</ticket></list>"
        f"<list><queue>2</queue><ticket>{codes[2]}</ticket><ticket>{codes[3]}</ticket></list>"
        "<comment>a</comment><comment>b</comment>"
    )
    operations = {label: schema["Tickets"][label.partition(".")[2]] for label in (OPEN, CLOSE)}
    candidates = schema.iter_link_candidates(
        operation=operations[OPEN],
        case=operations[OPEN].Case(body={"subject": ""}),
        response=response_factory.core(content=returned(content), content_type="text/xml"),
        operations_by_label=operations,
        excluded_labels=set(),
    )
    assert [candidate.overrides["body"].values for candidate in candidates] == [
        {"queue": 1, "ticket": codes[0], "comment": "a"},
        {"queue": 1, "ticket": codes[1], "comment": "b"},
        {"queue": 2, "ticket": codes[2], "comment": "a"},
        {"queue": 2, "ticket": codes[3], "comment": "b"},
    ]
    assert {name: param.definition for name, param in candidates[3].transition.parameters["body"].items()} == {
        "queue": "list[2]/queue",
        "ticket": "list[2]/ticket[2]",
        "comment": "comment[2]",
    }


def test_link_candidates_from_a_long_list(response_factory):
    schema = load()
    operations = {label: schema["Tickets"][label.partition(".")[2]] for label in (OPEN, CLOSE)}
    candidates = schema.iter_link_candidates(
        operation=operations[OPEN],
        case=operations[OPEN].Case(body={"subject": ""}),
        response=response_factory.core(
            content=returned("".join(item(FIRST, queue) for queue in range(100))), content_type="text/xml"
        ),
        operations_by_label=operations,
        excluded_labels=set(),
    )
    assert [candidate.overrides["body"].values["queue"] for candidate in candidates] == list(range(10))


def test_linked_values_win_over_configured_ones():
    parameters = {"body.ticket": SECOND, "body.comment": "fixed"}
    schema = schemathesis.soap.from_file(
        tickets.tickets_wsdl(), config=schemathesis.Config.from_dict({"parameters": parameters})
    )
    strategy = schema["Tickets"]["CloseTicket"].as_strategy(body=LinkedValues({"ticket": FIRST}))
    assert {(case.body["ticket"], case.body["comment"]) for case in generate_many(strategy, 5)} == {(FIRST, "fixed")}
