"""Stateful testing for SOAP: values in responses of one operation fill requests of another."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias

from xmlschema.exceptions import XMLSchemaException
from xmlschema.validators import XsdAtomic, XsdAttribute, XsdComplexType, XsdGroup, XsdSimpleType

from schemathesis.core import NOT_SET
from schemathesis.core.errors import NoLinksFound
from schemathesis.core.result import Ok
from schemathesis.generation.stateful.links import BodyLink, create_linked_body_state_machine
from schemathesis.specs.soap.content import Member, members_of, read_content
from schemathesis.specs.soap.converter import ATTRIBUTE_PREFIX, TEXT_KEY
from schemathesis.specs.soap.responses import MalformedEnvelope, read_message
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from xml.etree.ElementTree import Element

    from xmlschema.validators import XsdType

    from schemathesis.core import Body, NotSet
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.core.transport import Response
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.stateful.links import LinkedBodyStateMachine
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.soap.content import Particle
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import Message, Operation


# Text or a number, or an object with the text and attributes of an element.
LinkValue: TypeAlias = "str | int | dict[str, JsonValue]"


@dataclass(frozen=True, slots=True)
class LinkedValues:
    """A generated request body with `values` from an earlier response."""

    values: Mapping[str, LinkValue]


@dataclass(frozen=True, slots=True)
class _Child:
    """Element directly inside another one."""

    name: str
    type_: XsdType
    is_list: bool
    # Whether every valid message has it, with content.
    is_required: bool


@dataclass(frozen=True, slots=True)
class _Value:
    """Value in a message that links can read or fill."""

    path: str
    type_: XsdType
    # Name, and the type that tells what the name means. Values that share both can fill each other.
    meaning: tuple[str, int]


def infer_links(operations: Mapping[str, Operation]) -> list[BodyLink]:
    """Links between operations by the values that mean the same in a response and a request.

    An operation that only returns what its own request has gives nothing new to others.
    """
    requested = {
        label: {value.path: value.meaning for value in _request_values(operation)}
        for label, operation in operations.items()
    }
    links = []
    for source, operation in operations.items():
        returned: dict[tuple[str, int], str] = {}
        for value in _response_values(operation):
            returned.setdefault(value.meaning, value.path)
        for target, meanings in requested.items():
            if target == source:
                continue
            fields = {path: returned[meaning] for path, meaning in meanings.items() if meaning in returned}
            if fields.keys() - requested[source].keys():
                links.append(BodyLink(source, target, fields))
    return links


def _is_linkable(type_: XsdType) -> bool:
    if isinstance(type_, XsdSimpleType):
        # Generation covers small sets of values itself.
        is_boolean = isinstance(type_, XsdAtomic) and type_.primitive_type.local_name == "boolean"
        return not type_.enumeration and not is_boolean
    return (
        isinstance(type_, XsdComplexType)
        and not type_.abstract
        and not _has_elements(type_)
        and bool(_attributes(type_))
    )


def _has_elements(type_: XsdComplexType) -> bool:
    return isinstance(type_.content, XsdGroup) and not type_.is_empty()


def _attributes(type_: XsdComplexType) -> dict[str, XsdAttribute]:
    return {
        name: attribute
        for name, attribute in type_.attributes.items()
        if name is not None and isinstance(attribute, XsdAttribute) and attribute.use != "prohibited"
    }


def _attribute_values(path: str, type_: XsdType) -> list[_Value]:
    """Attributes that every element of a type with elements inside has.

    Unrelated types have attributes with the same name, e.g. `id`, so only the type tells what an attribute means.
    """
    if not isinstance(type_, XsdComplexType) or not _has_elements(type_):
        return []
    return [
        _Value(f"{path}/{ATTRIBUTE_PREFIX}{name}", attribute.type, (name, id(type_)))
        for name, attribute in _attributes(type_).items()
        if attribute.use == "required" and attribute.fixed is None and _is_linkable(attribute.type)
    ]


def _request_values(operation: Operation) -> list[_Value]:
    values = []
    for child in _message_children(operation, operation.input, in_groups=False):
        if child.is_list:
            continue
        if _is_linkable(child.type_):
            values.append(_Value(child.name, child.type_, (child.name, id(child.type_))))
        elif child.is_required:
            values.extend(_attribute_values(child.name, child.type_))
    return values


def _response_values(operation: Operation) -> list[_Value]:
    """Values at any depth of a response message.

    Of the elements with only a text that share a name, the one closest to the top counts.
    """
    found: list[_Value] = []
    names: set[str] = set()
    # Types can contain themselves.
    seen: set[int] = set()
    queue = deque([("", _message_children(operation, operation.output, in_groups=True))])
    while queue:
        prefix, children = queue.popleft()
        for child in children:
            path = f"{prefix}{child.name}"
            value = _Value(path, child.type_, (child.name, id(child.type_)))
            if isinstance(child.type_, XsdSimpleType):
                if child.name not in names:
                    names.add(child.name)
                    found.append(value)
                continue
            if _is_linkable(child.type_):
                found.append(value)
            elif id(child.type_) not in seen:
                seen.add(id(child.type_))
                found.extend(_attribute_values(path, child.type_))
                queue.append((f"{path}/", _type_children(child.type_, in_groups=True)))
    return [value for value in found if _is_linkable(value.type_)]


def response_types(operation: Operation) -> dict[str, XsdType]:
    """Types of the values that links can read from a response, by path."""
    return {value.path: value.type_ for value in _response_values(operation)}


def _message_children(operation: Operation, message: Message | None, *, in_groups: bool) -> list[_Child]:
    """Elements directly inside the only child of a SOAP body."""
    if message is None or message.use != "literal":
        return []
    if operation.style == "rpc":
        return [
            _Child(part.name, part.type, is_list=False, is_required=True)
            for part in message.parts
            if part.type is not None
        ]
    if len(message.parts) != 1 or message.parts[0].element is None:
        return []
    return _type_children(message.parts[0].element.type, in_groups=in_groups)


def _type_children(type_: XsdType, *, in_groups: bool) -> list[_Child]:
    if not isinstance(type_, XsdComplexType) or not isinstance(type_.content, XsdGroup):
        return []
    content = read_content(type_.content)
    # An element of a choice cannot be added to a request that has another one.
    particles: Iterable[Particle] = members_of(content) if in_groups else content
    return [
        _Child(
            particle.key,
            particle.element.type,
            is_list=particle.is_list,
            is_required=particle.min_occurs > 0 and not particle.element.nillable,
        )
        for particle in particles
        # A repeated declaration reads as the first one.
        if isinstance(particle, Member) and particle.key == particle.element.local_name
    ]


def response_value(response: Response, path: str, type_: XsdType) -> LinkValue | None:
    """First value at `path` of a response as generated bodies have it; `None` if there is no such value."""
    message = read_message(response)
    if isinstance(message, MalformedEnvelope):
        return None
    elements, attribute = _split_path(path)
    nodes = message.payloads
    for name in elements.split("/"):
        nodes = [child for node in nodes for child in node if local_name(child.tag) == name]
    values = (_read_value(node, attribute, type_) for node in nodes)
    return next((value for value in values if value is not None), None)


def _read_value(node: Element, attribute: str | None, type_: XsdType) -> LinkValue | None:
    if isinstance(type_, XsdComplexType):
        return _read_object(node, type_)
    assert isinstance(type_, XsdSimpleType)
    return _read_text(node.text if attribute is None else node.get(attribute), type_)


def _split_path(path: str) -> tuple[str, str | None]:
    """Path of an element, and the name of its attribute if the path has one. The name can have a namespace."""
    elements, separator, attribute = path.partition(f"/{ATTRIBUTE_PREFIX}")
    return elements, attribute if separator else None


def _read_text(text: str | None, type_: XsdSimpleType) -> str | int | None:
    if not text:
        return None
    try:
        value = type_.decode(text)
    except XMLSchemaException:
        return None
    # The text of other numbers does not lose digits.
    return value if isinstance(value, int) else text


def _read_object(node: Element, type_: XsdComplexType) -> dict[str, JsonValue] | None:
    """Text and attributes of an element; `None` if one of them is invalid or missing."""
    values: dict[str, JsonValue] = {}
    for name, attribute in _attributes(type_).items():
        written = node.get(name)
        if written is None and attribute.use != "required":
            continue
        value = _read_text(written, attribute.type)
        if value is None:
            return None
        values[f"{ATTRIBUTE_PREFIX}{name}"] = value
    if isinstance(type_.content, XsdSimpleType):
        text = _read_text(node.text, type_.content)
        if text is None:
            return None
        values[TEXT_KEY] = text
    return values or None


def with_values(body: Body | NotSet, values: Mapping[str, LinkValue]) -> Body | NotSet:
    # A hook may have serialized the message already.
    if not isinstance(body, dict):
        return body
    filled: dict[str, JsonValue] = dict(body)
    for path, value in values.items():
        element, attribute = _split_path(path)
        content = filled.get(element)
        if attribute is None:
            filled[element] = value
        elif isinstance(content, dict):
            filled[element] = {**content, f"{ATTRIBUTE_PREFIX}{attribute}": value}
    return filled


def value_in_request(body: Body | NotSet, path: str) -> object:
    """What `with_values` put at `path`, or `NOT_SET`."""
    element, attribute = _split_path(path)
    content = body.get(element, NOT_SET) if isinstance(body, dict) else NOT_SET
    if attribute is None:
        return content
    return content.get(f"{ATTRIBUTE_PREFIX}{attribute}", NOT_SET) if isinstance(content, dict) else NOT_SET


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
        "Stateful testing passes values of a response to operations that take values with the same name and type",
    )
