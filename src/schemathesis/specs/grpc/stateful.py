"""Stateful testing for gRPC: response fields of one method fill request fields of another."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from google.protobuf import message, message_factory
from google.protobuf.descriptor import FieldDescriptor

from schemathesis.core.errors import NoLinksFound
from schemathesis.generation.stateful.links import (
    BodyLink,
    LinkedField,
    create_linked_body_state_machine,
    link_candidate,
)
from schemathesis.specs.grpc.converter import decode_body, json_fields
from schemathesis.specs.grpc.status import OK, starts_with_verb

if TYPE_CHECKING:
    from google.protobuf.descriptor import Descriptor

    from schemathesis.core import Body, NotSet
    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.stateful.links import LinkedBodyStateMachine
    from schemathesis.generation.stateful.state_machine import LinkCandidate
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.grpc.schemas import GrpcSchema

RESOURCE_CONSUMER_VERBS = ("Get", "Update", "Delete")
# A long-running create responds with an operation, whose `name` is not the resource name.
LONG_RUNNING_OPERATION = "google.longrunning.Operation"


@dataclass(frozen=True, slots=True)
class LinkedValue:
    """A generated request body with `field` set to a value from an earlier response."""

    field: FieldDescriptor
    value: str


def infer_links(operations: Iterable[APIOperation]) -> list[BodyLink]:
    """Links between the given unary methods, by Google API naming conventions.

    `Create<X>` feeds its resource `name` to `Get<X>`, `Update<X>` and `Delete<X>`; a method with `page_token` and
    `next_page_token` fields pages through its own results.
    """
    by_label = {operation.label: operation for operation in operations}
    links = []
    for label, operation in by_label.items():
        method = operation.definition.raw
        service, _, name = label.partition("/")
        if (
            starts_with_verb(name, ("Create",))
            and method.output_type.full_name != LONG_RUNNING_OPERATION
            and _string_field(method.output_type, "name") is not None
        ):
            resource = name.removeprefix("Create")
            for verb in RESOURCE_CONSUMER_VERBS:
                target = by_label.get(f"{service}/{verb}{resource}")
                if target is None:
                    continue
                field = _string_field(target.definition.raw.input_type, "name")
                if field is not None:
                    links.append(BodyLink(label, target.label, {field.json_name: "name"}))
        page_token = _string_field(method.input_type, "page_token")
        if page_token is not None and _string_field(method.output_type, "next_page_token") is not None:
            links.append(BodyLink(label, label, {page_token.json_name: "next_page_token"}))
    return links


def _string_field(descriptor: Descriptor, name: str) -> FieldDescriptor | None:
    field = descriptor.fields_by_name.get(name)
    if field is None or field.type != FieldDescriptor.TYPE_STRING or field.is_repeated:
        return None
    return field


def response_value(operation: APIOperation, response: Response, field: str) -> str:
    """The string `field` of a successful response; empty when the call failed or the body does not decode."""
    if response.status_code != OK:
        return ""
    message_class = message_factory.GetMessageClass(operation.definition.raw.output_type)
    try:
        decoded = message_class.FromString(response.content)
    except message.DecodeError:
        return ""
    value = getattr(decoded, field)
    # Proto2 strings that are not valid UTF-8 decode as bytes, which no request can send as a string.
    return value if isinstance(value, str) else ""


def with_value(operation: APIOperation, body: Body | NotSet, field: FieldDescriptor, value: str) -> Body:
    """`body` with `field` set to `value`, and other members of its `oneof` cleared."""
    if isinstance(body, bytes):
        # A hook may have serialized the message already.
        decoded = decode_body(body, operation.definition.raw.input_type)
        if decoded is None:
            # Raw bytes that do not decode are sent unchanged, without the linked value.
            return body
        setattr(decoded, field.name, value)
        return decoded.SerializeToString()
    fields = dict(body) if isinstance(body, dict) else {}
    oneof = field.containing_oneof
    if oneof is not None:
        for member in oneof.fields:
            fields.pop(member.json_name, None)
            fields.pop(member.name, None)
    fields.pop(field.name, None)
    fields[field.json_name] = value
    return fields


def link_candidates(
    links: Iterable[BodyLink],
    case: Case,
    response: Response,
    operations_by_label: dict[str, APIOperation],
    excluded_labels: set[str],
) -> list[LinkCandidate]:
    """Calls that `links` make possible from the response of `case`, each with a body containing the linked value."""
    candidates: list[LinkCandidate] = []
    for link in links:
        target = operations_by_label.get(link.target)
        if target is None or link.target in excluded_labels:
            continue
        # Methods pass one value to each other.
        ((target_field, source_field),) = link.fields.items()
        value = response_value(case.operation, response, source_field)
        if not value:
            continue
        field = json_fields(target.definition.raw.input_type)[target_field]
        # A page token is only valid with the arguments of the request that got it.
        body = with_value(target, case.body, field, value) if link.source == link.target else LinkedValue(field, value)
        linked = {target_field: LinkedField(source_field, value)}
        candidates.append(link_candidate(link, target, parent=case, body=body, linked=linked))
    return candidates


def create_state_machine(schema: GrpcSchema, feedback: FeedbackSources | None = None) -> type[LinkedBodyStateMachine]:
    operations = {operation.label: operation for operation in schema._iter_operations()}
    links = infer_links(operations.values())
    if not links:
        raise _no_links(schema)
    return create_linked_body_state_machine(schema, operations, links, feedback, allows_negative=False)


def _no_links(schema: GrpcSchema) -> NoLinksFound:
    if infer_links(schema._iter_all_operations()):
        return NoLinksFound(
            "All methods that pass values to each other are excluded by filters",
            "Review your filters to include linked methods",
        )
    return NoLinksFound(
        "No methods pass values to each other",
        "Stateful testing passes `name` from `Create<X>` to `Get<X>`, `Update<X>` and `Delete<X>`, "
        "and `next_page_token` back into `page_token`",
    )
