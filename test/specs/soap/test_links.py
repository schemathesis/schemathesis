import pytest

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
from schemathesis.generation.stateful.links import BodyLink
from schemathesis.generation.stateful.state_machine import StepOutput
from schemathesis.specs.soap.stateful import LinkedValues, infer_links
from test.apps.catalog.soap import orders, tickets

OPEN, CLOSE, RECEIPT = "Tickets.OpenTicket", "Tickets.CloseTicket", "Tickets.GetReceipt"
CLOSE_LINK = BodyLink(OPEN, CLOSE, {"ticket": "item/ticket", "queue": "item/queue"})
RECEIPT_LINK = BodyLink(CLOSE, RECEIPT, {"receipt": "receipt"})


def load(style="document", types=tickets.TYPES, **operations):
    """Schema of the tickets service; `operations` replace the request and response elements of its operations."""
    return schemathesis.soap.from_file(
        tickets.tickets_wsdl(operations={**tickets.OPERATIONS, **operations}, types=types, style=style)
    )


def links_of(schema):
    return infer_links({label: schema.operations[label] for label in schema.operations})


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
        return schema.resolve_link_value(path, output, None)

    return resolve


def test_values_reach_operations_that_take_them(ctx):
    schema = schemathesis.soap.from_url(ctx.soap.serve(tickets.tickets()).wsdl_url)
    # Only the receipt of a ticket that was opened and then closed fails.
    with pytest.raises(FailureGroup) as exc:
        schema.as_state_machine().run()
    assert [(type(failure), failure.operation) for failure in exc.value.exceptions] == [(ServerError, RECEIPT)]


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
    ],
)
def test_infer_links(operations, expected):
    assert links_of(load(**operations)) == expected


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
        ('use="literal"', 'use="encoded"'),
        ('<wsdl:output message="tns:OpenTicketResponse"/>', ""),
        ('<wsdl:part name="parameters" element="tns:OpenTicketResponse"/>', ""),
        ('element="tns:OpenTicketResponse"', 'type="tns:Ticket"'),
        ('element="tns:OpenTicketResponse"', 'element="tns:total"'),
    ],
    ids=["encoded", "one-way", "empty", "type-in-the-document-style", "simple"],
)
def test_operations_without_links(old, new):
    types = f'{tickets.TYPES}<xs:element name="total" type="xs:int"/>'
    operations = {name: tickets.OPERATIONS[name] for name in ("OpenTicket", "CloseTicket")}
    document = tickets.tickets_wsdl(operations=operations, types=types)
    assert old in document
    assert links_of(schemathesis.soap.from_file(document.replace(old, new))) == []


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


FIRST, SECOND = "T-00000000000a", "T-00000000000b"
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
    ],
)
def test_value_from_a_response(resolve, path, content, expected):
    assert resolve(load(), path, content) == expected


def test_no_value_from_a_fault_or_an_empty_body(resolve):
    empty = returned("").replace(b'<OpenTicketResponse xmlns="urn:tickets"></OpenTicketResponse>', b"")
    fault = empty.replace(b"<soap:Body>", b"<soap:Body>" + FAULT.encode())
    assert [resolve(load(), "item/ticket", content) for content in (empty, fault)] == [UNRESOLVABLE, UNRESOLVABLE]


@pytest.mark.parametrize(
    ("type_", "text", "expected"),
    [
        ("xs:decimal", "12345678901234567890.10", "12345678901234567890.10"),
        ("xs:integer", "12345678901234567890", 12345678901234567890),
        ("xs:double", "1e3", "1e3"),
        ("xs:date", "2026-12-26", "2026-12-26"),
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

    @schema.hook
    def map_body(context, body):
        return returned("", "Other") if context.operation.label == CLOSE else body

    schema.as_state_machine().run()


def test_links_follow_filters():
    schema = load().exclude(name=CLOSE)
    with pytest.raises(NoLinksFound, match="excluded by filters"):
        schema.as_state_machine()


def test_links_need_valid_requests():
    schema = load()
    schema.config.generation.update(modes=[GenerationMode.NEGATIVE])
    with pytest.raises(NoLinksFound, match="Stateful testing sends only valid requests to SOAP operations"):
        schema.as_state_machine()


def test_no_links():
    schema = schemathesis.soap.from_file(orders.calculator_wsdl("http://127.0.0.1:1/soap"))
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
        ({OPEN, CLOSE}, set(), "<total>0</total>", []),
        ({OPEN}, set(), item(FIRST, 7), []),
        ({OPEN, CLOSE}, {CLOSE}, item(FIRST, 7), []),
    ],
    ids=["linked", "one-of-the-values", "no-values", "target-not-fuzzed", "target-excluded"],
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


def test_linked_values_win_over_configured_ones():
    parameters = {"body.ticket": SECOND, "body.comment": "fixed"}
    schema = schemathesis.soap.from_file(
        tickets.tickets_wsdl(), config=schemathesis.Config.from_dict({"parameters": parameters})
    )
    strategy = schema["Tickets"]["CloseTicket"].as_strategy(body=LinkedValues({"ticket": FIRST}))
    assert {(case.body["ticket"], case.body["comment"]) for case in generate_many(strategy, 5)} == {(FIRST, "fixed")}
