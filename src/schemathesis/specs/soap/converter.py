"""JSON Schemas for the values of XML Schema components, with one property per element and attribute."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from xmlschema.validators import (
    XsdAnyElement,
    XsdAttribute,
    XsdComplexType,
    XsdElement,
    XsdGroup,
    XsdSimpleType,
)

from schemathesis.specs.soap.content import GROUP_KEY, Group, Member, members_of, read_content, read_headers
from schemathesis.specs.soap.simple_types import simple_type
from schemathesis.specs.soap.wsdl import XSD, UnsupportedMessage, request_message

if TYPE_CHECKING:
    from collections.abc import Callable

    from xmlschema.validators import XsdType

    from schemathesis.core.jsonschema.types import JsonSchemaObject
    from schemathesis.specs.soap.content import Particle
    from schemathesis.specs.soap.wsdl import Message, Operation

ANY_TYPE = f"{XSD}anyType"
DEFINITIONS = "#/$defs/"
# Property name prefix of attributes.
ATTRIBUTE_PREFIX = "@"
# Property with the text of an element that also has attributes.
TEXT_KEY = "$value"
# Property of a request body with the SOAP headers. Bodies that are not objects go next to it as the text content.
HEADERS_KEY = "$header"


@dataclass(slots=True)
class RequestSchema:
    # Values of the message in the SOAP body; `None` if the body is empty.
    schema: JsonSchemaObject | None
    # Values of its SOAP headers; `None` if it has none.
    headers: JsonSchemaObject | None
    # Why optional parts of the request are never generated, by `Type.member` or `$header.name`.
    omitted: dict[str, str]


def request_schema(operation: Operation) -> RequestSchema:
    """Schemas of the message and SOAP header values of an operation; raises `UnsupportedMessage`."""
    message = request_message(operation)
    converter = Converter()
    headers, omitted = _headers(message, converter)
    schema: JsonSchemaObject | None
    if operation.style == "rpc":
        properties = {}
        for part in message.parts:
            if part.type is None:
                raise UnsupportedMessage(f"rpc message part `{part.name}` declared with `element`")
            properties[part.name] = converter.convert(partial(converter.of_type, part.type))
        schema = _object(properties, list(properties))
    else:
        if len(message.parts) > 1:
            raise UnsupportedMessage("document-style message with several body parts")
        if not message.parts:
            schema = None
        elif message.parts[0].element is None:
            raise UnsupportedMessage("document-style message part declared with `type`")
        else:
            schema = converter.convert(partial(converter.element, message.parts[0].element))
    return RequestSchema(
        schema=_with_definitions(schema, converter, omitted) if schema is not None else None,
        headers=_with_definitions(headers, converter, omitted) if headers["properties"] else None,
        omitted=dict(sorted(omitted.items())),
    )


def _headers(message: Message, converter: Converter) -> tuple[JsonSchemaObject, dict[str, str]]:
    """Schema of the SOAP headers of a message, and why some of them are left out."""
    omitted = {header.name: header.unsupported for header in message.headers if header.unsupported is not None}
    schema = converter.convert(partial(converter.particles, read_headers(message.headers), omitted))
    return schema, {f"{HEADERS_KEY}.{name}": reason for name, reason in omitted.items()}


def _with_definitions(schema: JsonSchemaObject, converter: Converter, omitted: dict[str, str]) -> JsonSchemaObject:
    """Schema with the definitions it uses; records what they leave out."""
    # Types that only unsupported parts of the message refer to are not needed.
    referenced = sorted(_referenced_names(schema, converter.definitions))
    for name in referenced:
        omitted.update({f"{name}.{member}": reason for member, reason in converter.omitted[name].items()})
    return {**schema, "$defs": {name: converter.definitions[name] for name in referenced}} if referenced else schema


def _object(properties: dict[str, JsonSchemaObject], required: list[str]) -> JsonSchemaObject:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _referenced_names(schema: JsonSchemaObject, definitions: dict[str, JsonSchemaObject]) -> set[str]:
    """Names of the definitions `schema` uses, directly or through other definitions."""
    names: set[str] = set()
    stack: list[object] = [schema]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            reference = item.get("$ref")
            if isinstance(reference, str):
                name = unquote(reference.removeprefix(DEFINITIONS))
                if name not in names:
                    names.add(name)
                    stack.append(definitions[name])
            stack.extend(item.values())
    return names


class Converter:
    """Converts the components of one message, keeping its complex types as shared definitions."""

    def __init__(self) -> None:
        self.definitions: dict[str, JsonSchemaObject] = {}
        self._names: dict[int, str] = {}
        # Why optional members of each definition are never generated.
        self.omitted: dict[str, dict[str, str]] = {}
        # Why a type cannot be generated, by its identity.
        self._failed: dict[int, UnsupportedMessage] = {}
        # Types to convert. Nested calls would exceed the recursion limit on long chains of types.
        self._pending: list[XsdComplexType] = []
        self._current: XsdComplexType | None = None
        # Types that refer to a type, by its identity.
        self._dependents: dict[int, dict[int, XsdComplexType]] = {}

    def convert(self, build: Callable[[], JsonSchemaObject]) -> JsonSchemaObject:
        """Result of `build` with every type it refers to converted."""
        build()
        while self._pending:
            self._define(self._pending.pop())
        # Some of the types may have turned out to be unsupported.
        return build()

    def _define(self, type_: XsdComplexType) -> None:
        if id(type_) in self._failed:
            return
        name = self._names[id(type_)]
        self._current = type_
        self.omitted[name] = {}
        try:
            self.definitions[name] = self._complex(type_, self.omitted[name])
        except UnsupportedMessage as exc:
            self._failed[id(type_)] = exc
            # Types that refer to this one need another form.
            self._pending.extend(self._dependents.get(id(type_), {}).values())
        finally:
            self._current = None

    def element(self, element: XsdElement) -> JsonSchemaObject:
        if element.abstract:
            raise UnsupportedMessage("abstract element")
        if element.identities:
            raise UnsupportedMessage("identity constraint")
        if element.alternatives:
            raise UnsupportedMessage("type alternatives")
        if element.fixed is not None:
            fixed: JsonSchemaObject = {"const": element.fixed}
            if element.type.is_simple():
                return fixed
            type_ = element.type
            # An empty element, which is how `xs:anyType` is sent, takes the fixed value.
            if isinstance(type_, XsdComplexType) and type_.name != ANY_TYPE and isinstance(type_.content, XsdGroup):
                raise UnsupportedMessage("fixed value of mixed content")
            return {"allOf": [self.of_type(type_), {"properties": {TEXT_KEY: fixed}}]}
        schema = self.of_type(element.type)
        # An element without content still needs its required attributes, which `null` has no place for.
        if element.nillable and not any(attribute.use == "required" for attribute in element.attributes.values()):
            return {"anyOf": [schema, {"type": "null"}]}
        return schema

    def of_type(self, type_: XsdType) -> JsonSchemaObject:
        if isinstance(type_, XsdSimpleType):
            return simple_type(type_)
        assert isinstance(type_, XsdComplexType)
        if type_.name == ANY_TYPE:
            # Sent as an empty element.
            return _object({}, [])
        return self._reference(type_)

    def _reference(self, type_: XsdComplexType) -> JsonSchemaObject:
        if self._current is not None:
            self._dependents.setdefault(id(type_), {})[id(self._current)] = self._current
        if id(type_) in self._failed:
            raise self._failed[id(type_)]
        name = self._names.get(id(type_))
        if name is None:
            # An anonymous type goes by the element that declares it.
            named = type_ if type_.local_name or type_.parent is None else type_.parent
            base = name = named.local_name or "Anonymous"
            suffix = 1
            while name in self.definitions:
                suffix += 1
                name = f"{base}{suffix}"
            self._names[id(type_)] = name
            self.definitions[name] = {}
            self._pending.append(type_)
        return {"$ref": f"{DEFINITIONS}{quote(name)}"}

    def _complex(self, type_: XsdComplexType, omitted: dict[str, str]) -> JsonSchemaObject:
        if type_.abstract:
            raise UnsupportedMessage("abstract type")
        if type_.assertions:
            raise UnsupportedMessage("type with assertions")
        properties: dict[str, JsonSchemaObject] = {}
        required: list[str] = []
        for name, attribute in type_.attributes.items():
            if not isinstance(attribute, XsdAttribute) or attribute.use == "prohibited":
                continue
            key = f"{ATTRIBUTE_PREFIX}{name}"
            try:
                properties[key] = _attribute(attribute)
            except UnsupportedMessage as exc:
                # A valid message can leave an optional attribute out.
                if attribute.use == "required":
                    raise
                omitted[key] = exc.reason
            else:
                if attribute.use == "required":
                    required.append(key)
        content = type_.content
        if isinstance(content, XsdGroup):
            particles = self.particles(read_content(content), omitted)
            return _object({**properties, **particles["properties"]}, [*required, *particles["required"]])
        return _object({**properties, TEXT_KEY: simple_type(content)}, [*required, TEXT_KEY])

    def particles(self, particles: list[Particle], omitted: dict[str, str]) -> JsonSchemaObject:
        """Object with the elements and groups that come together; records why optional ones are left out."""
        properties: dict[str, JsonSchemaObject] = {}
        required: list[str] = []
        for index, particle in enumerate(particles):
            key = particle.key if isinstance(particle, Member) else f"{GROUP_KEY}{index}"
            try:
                properties[key] = self._particle(particle, omitted)
            except UnsupportedMessage as exc:
                if particle.min_occurs:
                    raise
                _omit(particle, exc, omitted)
            else:
                if particle.min_occurs:
                    required.append(key)
        return _object(properties, required)

    def _particle(self, particle: Particle, omitted: dict[str, str]) -> JsonSchemaObject:
        if isinstance(particle, Member):
            return self._member(particle)
        if isinstance(particle, XsdAnyElement):
            raise UnsupportedMessage("required `xs:any`")
        if particle.min_occurs > 1 and not particle.has_lists:
            raise UnsupportedMessage(f"`xs:{particle.model}` group that occurs at least {particle.min_occurs} times")
        if particle.model == "choice":
            return self._choice(particle, omitted)
        return self.particles(particle.particles, omitted)

    def _choice(self, group: Group, omitted: dict[str, str]) -> JsonSchemaObject:
        reason = UnsupportedMessage("`xs:choice` without elements")
        branches = []
        for particle in group.particles:
            try:
                branches.append(self.particles([particle], omitted))
            except UnsupportedMessage as exc:
                reason = exc
                _omit(particle, exc, omitted)
        if not branches:
            raise reason
        if group.combines_elements:
            elements = {key: schema for branch in branches for key, schema in branch["properties"].items()}
            return {**_object(elements, []), "minProperties": 1}
        return {"anyOf": branches}

    def _member(self, member: Member) -> JsonSchemaObject:
        schema = self.element(member.element)
        if not member.is_list:
            return schema
        array: JsonSchemaObject = {"type": "array", "items": schema, "minItems": member.min_occurs}
        if member.max_occurs is not None:
            array["maxItems"] = member.max_occurs
        return array


def _omit(particle: Particle, exc: UnsupportedMessage, omitted: dict[str, str]) -> None:
    for member in members_of([particle]):
        omitted.setdefault(member.key, exc.reason)


def _attribute(attribute: XsdAttribute) -> JsonSchemaObject:
    return {"const": attribute.fixed} if attribute.fixed is not None else simple_type(attribute.type)
