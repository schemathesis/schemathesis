"""Stateful testing for SOAP: values in responses of one operation fill requests of another."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias

from xmlschema.exceptions import XMLSchemaException
from xmlschema.validators import XsdAtomic, XsdAttribute, XsdComplexType, XsdGroup, XsdSimpleType

from schemathesis.core import NOT_SET
from schemathesis.core.errors import NoLinksFound
from schemathesis.core.result import Ok
from schemathesis.generation.stateful.links import (
    MAX_LINKED_ITEMS,
    BodyLink,
    LinkedField,
    create_linked_body_state_machine,
)
from schemathesis.specs.soap.content import ATTRIBUTE_PREFIX, Member, members_of, read_attributes, read_content
from schemathesis.specs.soap.converter import TEXT_KEY
from schemathesis.specs.soap.encoding import array_item_type, is_encoded_array
from schemathesis.specs.soap.responses import MalformedEnvelope, read_message
from schemathesis.specs.soap.validation import output_element
from schemathesis.specs.soap.wsdl import UnsupportedMessage, local_name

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
    from schemathesis.specs.soap.converter import RequestSchema
    from schemathesis.specs.soap.schemas import SoapSchema
    from schemathesis.specs.soap.wsdl import Message, Operation


# Name of the items of an encoded array in paths. Services give them any name.
ANY_ELEMENT = "*"
# Text or a number, or an object with the text and attributes of an element.
LinkValue: TypeAlias = "str | int | dict[str, JsonValue]"


@dataclass(frozen=True, slots=True)
class LinkedValues:
    """A generated request body with `values` from an earlier response."""

    values: Mapping[str, JsonValue]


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
    declaration: XsdType | XsdAttribute
    # Name, and the type that tells what the name means. Values that share both can fill each other.
    meaning: tuple[str, int]


def infer_links(operations: Mapping[str, Operation], requests: Mapping[str, RequestSchema]) -> list[BodyLink]:
    """Links between operations by the values that mean the same in a response and a request.

    An operation that only returns what its own request has gives nothing new to others.
    """
    requested = {
        label: {value.path: value.meaning for value in _request_values(operation)}
        for label, operation in operations.items()
    }
    fillable = {
        label: {
            path: meaning for path, meaning in meanings.items() if requests[label].takes_any_value(path.split("/", 1))
        }
        for label, meanings in requested.items()
    }
    links = []
    for source, operation in operations.items():
        returned: dict[tuple[str, int], str] = {}
        for value in _response_values(operation):
            returned.setdefault(value.meaning, value.path)
        for target, meanings in fillable.items():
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
        and not is_encoded_array(type_)
        and not _has_elements(type_)
        and bool(_attributes(type_))
    )


def _has_elements(type_: XsdComplexType) -> bool:
    return isinstance(type_.content, XsdGroup) and not type_.is_empty()


def _attributes(type_: XsdComplexType) -> dict[str, XsdAttribute]:
    return {key: attribute for key, attribute in read_attributes(type_).items() if attribute.use != "prohibited"}


def _attribute_values(path: str, type_: XsdType) -> list[_Value]:
    """Attributes that every element of a type with elements inside has.

    Unrelated types have attributes with the same name, e.g. `id`, so only the type tells what an attribute means.
    """
    if not isinstance(type_, XsdComplexType) or not _has_elements(type_):
        return []
    return [
        _Value(f"{path}/{key}", attribute, (key, id(type_)))
        for key, attribute in _attributes(type_).items()
        if attribute.use == "required" and _is_linkable(attribute.type)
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
                    if _is_linkable(child.type_):
                        found.append(value)
                continue
            if _is_linkable(child.type_):
                found.append(value)
            elif id(child.type_) not in seen:
                seen.add(id(child.type_))
                found.extend(_attribute_values(path, child.type_))
                queue.append((f"{path}/", _type_children(child.type_, in_groups=True)))
    return found


def response_types(operation: Operation) -> dict[str, XsdType | XsdAttribute]:
    """Types and attributes of the values that links can read from a response, by path."""
    return {value.path: value.declaration for value in _response_values(operation)}


def _message_children(operation: Operation, message: Message | None, *, in_groups: bool) -> list[_Child]:
    """Elements directly inside the only child of a SOAP body."""
    if message is None:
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
    if is_encoded_array(type_):
        try:
            return [_Child(ANY_ELEMENT, array_item_type(type_), is_list=True, is_required=False)]
        except UnsupportedMessage:
            return []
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


def _read_output(operation: Operation, response: Response) -> Element | None:
    message = read_message(response)
    return None if isinstance(message, MalformedEnvelope) else output_element(operation, message)


def linked_items(
    operation: Operation,
    response: Response,
    fields: Mapping[str, str],
    types: Mapping[str, XsdType | XsdAttribute],
) -> list[dict[str, LinkedField]]:
    """Values of `fields` in the first items of a list, together with the other values in the same item.

    A response without lists reads as one item.
    """
    output = _read_output(operation, response)
    if output is None:
        return []
    places = {}
    for name, path in fields.items():
        elements, attribute = _split_path(path)
        places[name] = _Place(elements.split("/"), attribute, types[path])
    return _read_items(output, places)[:MAX_LINKED_ITEMS]


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a value is relative to an element."""

    steps: list[str]
    # Key of the attribute, if the value is one.
    attribute: str | None
    declaration: XsdType | XsdAttribute


def _read_items(node: Element, places: Mapping[str, _Place]) -> list[dict[str, LinkedField]]:
    """Values in `node` with their paths from it, one dictionary for each list item; several lists are read in step."""
    direct: dict[str, LinkedField] = {}
    nested: dict[str, dict[str, _Place]] = {}
    for name, place in places.items():
        if place.steps:
            inner = _Place(place.steps[1:], place.attribute, place.declaration)
            nested.setdefault(place.steps[0], {})[name] = inner
        elif (value := _read_value(node, place.declaration)) is not None:
            direct[name] = LinkedField(place.attribute or "", value)
    lists = [items for element, inner in nested.items() if (items := _read_children(node, element, inner))]
    if not lists:
        return [direct] if direct else []
    combined = []
    for index in range(max(map(len, lists))):
        item = dict(direct)
        for items in lists:
            item.update(items[index % len(items)])
        combined.append(item)
    return combined


def _read_children(node: Element, element: str, places: Mapping[str, _Place]) -> list[dict[str, LinkedField]]:
    children = [child for child in node if element in (local_name(child.tag), ANY_ELEMENT)]
    found: list[dict[str, LinkedField]] = []
    for position, child in enumerate(children, 1):
        step = element if len(children) == 1 else f"{element}[{position}]"
        for item in _read_items(child, places):
            found.append(
                {
                    name: LinkedField(f"{step}/{field.definition}" if field.definition else step, field.value)
                    for name, field in item.items()
                }
            )
        if len(found) >= MAX_LINKED_ITEMS:
            break
    return found


def response_value(
    operation: Operation, response: Response, path: str, types: Mapping[str, XsdType | XsdAttribute]
) -> LinkValue | None:
    """Value at `path` of a response as generated bodies have it; `None` if there is no such value.

    Without the position of a list item, the first one with a value counts. If a list is shorter than the position, its
    last item counts, as a repeated call can return fewer items.
    """
    elements, _ = _split_path(path)
    declaration = types.get(re.sub(r"\[\d+\]", "", path))
    # An operation without an output has no declarations.
    if declaration is None or (output := _read_output(operation, response)) is None:
        return None
    nodes = [output]
    for step in elements.split("/"):
        name, _, position = step.partition("[")
        nodes = [child for node in nodes for child in node if name in (local_name(child.tag), ANY_ELEMENT)]
        if position:
            nodes = nodes[: int(position.removesuffix("]"))][-1:]
    values = (_read_value(node, declaration) for node in nodes)
    return next((value for value in values if value is not None), None)


def _read_value(node: Element, declaration: XsdType | XsdAttribute) -> LinkValue | None:
    if isinstance(declaration, XsdAttribute):
        return _read_text(node.get(declaration.name), declaration.type)
    if isinstance(declaration, XsdComplexType):
        return _read_object(node, declaration)
    assert isinstance(declaration, XsdSimpleType)
    return _read_text(node.text, declaration)


def _split_path(path: str) -> tuple[str, str | None]:
    """Path of an element, and the key of its attribute if the path has one."""
    elements, separator, name = path.partition(f"/{ATTRIBUTE_PREFIX}")
    return elements, f"{ATTRIBUTE_PREFIX}{name}" if separator else None


def _read_text(text: str | None, type_: XsdSimpleType | XsdAttribute) -> str | int | None:
    if not text:
        return None
    try:
        value = type_.decode(text)
    except XMLSchemaException:
        return None
    # A valid date or duration that Python cannot hold.
    except OverflowError:
        return text
    # The text of other numbers does not lose digits.
    return value if isinstance(value, int) else text


def _read_object(node: Element, type_: XsdComplexType) -> dict[str, JsonValue] | None:
    """Text and attributes of an element; `None` if one of them is invalid or missing."""
    values: dict[str, JsonValue] = {}
    for key, attribute in _attributes(type_).items():
        written = node.get(attribute.name)
        if written is None and attribute.use != "required":
            continue
        value = _read_text(written, attribute)
        if value is None:
            return None
        values[key] = value
    if isinstance(type_.content, XsdSimpleType):
        text = _read_text(node.text, type_.content)
        if text is None:
            return None
        values[TEXT_KEY] = text
    return values or None


def with_values(body: Body | NotSet, values: Mapping[str, JsonValue]) -> Body | NotSet:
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
            filled[element] = {**content, attribute: value}
    return filled


def value_in_request(body: Body | NotSet, path: str) -> object:
    """What `with_values` put at `path`, or `NOT_SET`."""
    element, attribute = _split_path(path)
    content = body.get(element, NOT_SET) if isinstance(body, dict) else NOT_SET
    if attribute is None:
        return content
    return content.get(attribute, NOT_SET) if isinstance(content, dict) else NOT_SET


def create_state_machine(schema: SoapSchema, feedback: FeedbackSources | None = None) -> type[LinkedBodyStateMachine]:
    operations: dict[str, APIOperation] = {
        result.ok().label: result.ok() for result in schema.get_all_operations() if isinstance(result, Ok)
    }
    if not schema.links:
        raise _no_links(schema)
    return create_linked_body_state_machine(schema, operations, schema.links, feedback, allows_negative=True)


def _no_links(schema: SoapSchema) -> NoLinksFound:
    if schema.links_between(schema.operations):
        return NoLinksFound(
            "All operations that pass values to each other are excluded by filters",
            "Review your filters to include linked operations",
        )
    return NoLinksFound(
        "No operations pass values to each other",
        "Stateful testing passes values of a response to operations that take values with the same name and type",
    )
