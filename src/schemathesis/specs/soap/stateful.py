"""Stateful testing for SOAP: response elements of one operation fill request elements of another."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from xmlschema.exceptions import XMLSchemaException
from xmlschema.validators import XsdAtomic, XsdComplexType, XsdGroup, XsdSimpleType

from schemathesis.core.errors import NoLinksFound
from schemathesis.core.result import Ok
from schemathesis.generation.stateful.links import BodyLink, create_linked_body_state_machine
from schemathesis.specs.soap.content import Member, members_of, read_content
from schemathesis.specs.soap.responses import MalformedEnvelope, read_message
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from xmlschema.validators import XsdType

    from schemathesis.core import Body, NotSet
    from schemathesis.core.transport import Response
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.stateful.links import LinkedBodyStateMachine
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.soap.content import Particle
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import Message, Operation


@dataclass(frozen=True, slots=True)
class LinkedValues:
    """A generated request body with `values` from an earlier response."""

    values: dict[str, str | int]


def infer_links(operations: Mapping[str, Operation]) -> list[BodyLink]:
    """Links between operations by the elements that have the same name and type in a response and a request.

    An operation that only returns what its own request has gives nothing new to others.
    """
    requested = {label: _request_elements(operation) for label, operation in operations.items()}
    links = []
    for source, operation in operations.items():
        returned = {
            path.rpartition("/")[2]: (path, type_)
            for path, type_ in response_elements(operation).items()
            if _is_linkable(type_)
        }
        for target, elements in requested.items():
            if target == source:
                continue
            fields = {
                name: returned[name][0]
                for name, type_ in elements.items()
                if name in returned and returned[name][1] is type_
            }
            if fields.keys() - requested[source].keys():
                links.append(BodyLink(source, target, fields))
    return links


def _is_linkable(type_: XsdSimpleType) -> bool:
    # Generation covers small sets of values itself.
    is_boolean = isinstance(type_, XsdAtomic) and type_.primitive_type.local_name == "boolean"
    return not type_.enumeration and not is_boolean


def _request_elements(operation: Operation) -> dict[str, XsdSimpleType]:
    """Types of the elements directly in a request message that have one text value."""
    return {
        name: type_
        for name, type_, is_list in _message_elements(operation, operation.input, in_groups=False)
        if isinstance(type_, XsdSimpleType) and not is_list
    }


def response_elements(operation: Operation) -> dict[str, XsdSimpleType]:
    """Types of the elements with a text value at any depth of a response message, by path.

    Of the elements that share a name, the one closest to the top counts.
    """
    found: dict[str, XsdSimpleType] = {}
    names: set[str] = set()
    # Types can contain themselves.
    seen: set[int] = set()
    queue = deque([("", _message_elements(operation, operation.output, in_groups=True))])
    while queue:
        prefix, elements = queue.popleft()
        for name, type_, _ in elements:
            if isinstance(type_, XsdSimpleType):
                if name not in names:
                    names.add(name)
                    found[f"{prefix}{name}"] = type_
            elif id(type_) not in seen:
                seen.add(id(type_))
                queue.append((f"{prefix}{name}/", _type_elements(type_, in_groups=True)))
    return found


def _message_elements(
    operation: Operation, message: Message | None, *, in_groups: bool
) -> list[tuple[str, XsdType, bool]]:
    """Name, type and whether it repeats, for each element directly inside the only child of a SOAP body."""
    if message is None or message.use != "literal":
        return []
    if operation.style == "rpc":
        return [(part.name, part.type, False) for part in message.parts if part.type is not None]
    if len(message.parts) != 1 or message.parts[0].element is None:
        return []
    return _type_elements(message.parts[0].element.type, in_groups=in_groups)


def _type_elements(type_: XsdType, *, in_groups: bool) -> list[tuple[str, XsdType, bool]]:
    if not isinstance(type_, XsdComplexType) or not isinstance(type_.content, XsdGroup):
        return []
    content = read_content(type_.content)
    # An element of a choice cannot be added to a request that has another one.
    particles: Iterable[Particle] = members_of(content) if in_groups else content
    return [
        (particle.key, particle.element.type, particle.is_list)
        for particle in particles
        # A repeated declaration reads as the first one.
        if isinstance(particle, Member) and particle.key == particle.element.local_name
    ]


def response_value(response: Response, path: str, type_: XsdSimpleType) -> str | int | None:
    """Text of the first element at `path` of a response as generated bodies have it; `None` if there is no such value."""
    message = read_message(response)
    if isinstance(message, MalformedEnvelope):
        return None
    nodes = message.payloads
    for name in path.split("/"):
        nodes = [child for node in nodes for child in node if local_name(child.tag) == name]
    text = next((node.text for node in nodes if node.text), None)
    if text is None:
        return None
    try:
        value = type_.decode(text)
    except XMLSchemaException:
        return None
    # The text of other numbers does not lose digits.
    return value if isinstance(value, int) else text


def with_values(body: Body | NotSet, values: Mapping[str, str | int]) -> Body | NotSet:
    # A hook may have serialized the message already.
    return {**body, **values} if isinstance(body, dict) else body


def create_state_machine(schema: SoapSchema, feedback: FeedbackSources | None = None) -> type[LinkedBodyStateMachine]:
    operations: dict[str, APIOperation] = {
        result.ok().label: result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)
    }
    if not schema.links:
        raise _no_links(schema)
    return create_linked_body_state_machine(schema, operations, schema.links, feedback)


def _no_links(schema: SoapSchema) -> NoLinksFound:
    if infer_links(schema.operations):
        return NoLinksFound(
            "All operations that pass values to each other are excluded by filters",
            "Review your filters to include linked operations",
        )
    return NoLinksFound(
        "No operations pass values to each other",
        "Stateful testing passes elements of a response to operations that take elements with the same name and type",
    )
