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

from schemathesis.specs.soap.content import (
    GROUP_KEY,
    Group,
    Member,
    members_of,
    read_attributes,
    read_content,
    read_headers,
)
from schemathesis.specs.soap.derived_types import TYPE_KEY, concrete_types
from schemathesis.specs.soap.encoding import array_item_type, is_encoded_array
from schemathesis.specs.soap.simple_types import fixed_text, simple_type
from schemathesis.specs.soap.wsdl import XSD, UnsupportedMessage, request_message

if TYPE_CHECKING:
    from collections.abc import Callable, Set

    from xmlschema.validators import XsdType

    from schemathesis.core.jsonschema.types import JsonSchemaObject
    from schemathesis.specs.soap.content import Particle
    from schemathesis.specs.soap.wsdl import Message, Operation

ANY_TYPE = f"{XSD}anyType"
DEFINITIONS = "#/$defs/"
# Property with the text of an element that also has attributes.
TEXT_KEY = "$value"
# Property of a request body with the SOAP headers. Bodies that are not objects go next to it as the text content.
HEADERS_KEY = "$header"
# Kinds of derivation that a declaration can block.
DERIVATIONS = frozenset({"extension", "restriction"})


@dataclass(slots=True)
class RequestSchema:
    # Values of the message in the SOAP body; `None` if the body is empty.
    schema: JsonSchemaObject | None
    # Values of its SOAP headers; `None` if it has none.
    headers: JsonSchemaObject | None
    # Why optional parts of the request are never generated, by `Type.member` or `$header.name`.
    omitted: dict[str, str]

    def takes_any_value(self, path: list[str]) -> bool:
        """Whether the message has the path and takes every value of the declared type there."""
        assert self.schema is not None
        definitions = self.schema.get("$defs", {})
        places = _schemas_at(self.schema, path, definitions)
        # The fixed text of an element with attributes has a key of its own.
        texts = _schemas_at(self.schema, [*path, TEXT_KEY], definitions)
        # Types derived from the declared one can allow fewer values.
        return (
            bool(places)
            and all(place == places[0] for place in places)
            and not any("const" in place for place in (*places, *texts))
        )


def _schemas_at(
    schema: JsonSchemaObject, path: list[str], definitions: dict[str, JsonSchemaObject]
) -> list[JsonSchemaObject]:
    """Schemas of the values at the path, one for each branch that has it."""
    if not path:
        return [schema]
    if "$ref" in schema:
        return _schemas_at(referenced_definition(schema, definitions), path, definitions)
    properties = schema.get("properties", {})
    if path[0] in properties:
        return _schemas_at(properties[path[0]], path[1:], definitions)
    groups = [member for key, member in properties.items() if key.startswith(GROUP_KEY)]
    branches = [*schema.get("anyOf", []), *schema.get("allOf", []), *groups]
    return [found for branch in branches for found in _schemas_at(branch, path, definitions)]


def referenced_definition(schema: JsonSchemaObject, definitions: dict[str, JsonSchemaObject]) -> JsonSchemaObject:
    return definitions[unquote(schema["$ref"].removeprefix(DEFINITIONS))]


def request_schema(operation: Operation) -> RequestSchema:
    """Schemas of the message and SOAP header values of an operation; raises `UnsupportedMessage`."""
    message = request_message(operation)
    converter = Converter(is_encoded=message.use == "encoded")
    # Only literal headers are supported, whatever the body uses.
    headers_converter = Converter(is_encoded=False)
    headers, omitted = _headers(message, headers_converter)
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
            # Linked values and hooks set elements of the declared type, which a restricted one may not have.
            schema = converter.convert(partial(converter.element, message.parts[0].element, blocked={"restriction"}))
    return RequestSchema(
        schema=_with_definitions(schema, converter, omitted) if schema is not None else None,
        headers=_with_definitions(headers, headers_converter, omitted) if headers["properties"] else None,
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
        omitted.update(converter.omitted[name])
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


@dataclass(slots=True, frozen=True)
class _Source:
    """What a definition describes: a type, or the choice between it and the types derived from it."""

    type: XsdComplexType
    # Kinds of derivation that the choice leaves out; `None` for the type alone.
    blocked: Set[str] | None = None
    # The only text that the element can have.
    fixed: str | None = None


class Converter:
    """Converts the components of one message, keeping its complex types as shared definitions."""

    def __init__(self, *, is_encoded: bool) -> None:
        self._is_encoded = is_encoded
        self.definitions: dict[str, JsonSchemaObject] = {}
        self._names: dict[_Source, str] = {}
        # Why optional parts of each definition are never generated.
        self.omitted: dict[str, dict[str, str]] = {}
        # Why a type cannot be generated.
        self._failed: dict[_Source, UnsupportedMessage] = {}
        # Definitions to write. Nested calls would exceed the recursion limit on long chains of types.
        self._pending: list[_Source] = []
        self._current: _Source | None = None
        # Definitions that refer to a definition.
        self._dependents: dict[_Source, dict[_Source, None]] = {}

    def convert(self, build: Callable[[], JsonSchemaObject]) -> JsonSchemaObject:
        """Result of `build` with every type it refers to converted."""
        build()
        while self._pending:
            self._define(self._pending.pop())
        # Some of the types may have turned out to be unsupported.
        return build()

    def _define(self, source: _Source) -> None:
        if source in self._failed:
            return
        name = self._names[source]
        self._current = source
        try:
            if source.blocked is None:
                members: dict[str, str] = {}
                if self._is_encoded and is_encoded_array(source.type):
                    self.definitions[name] = {"type": "array", "items": self.of_type(array_item_type(source.type))}
                else:
                    self.definitions[name] = self._complex(source.type, members, source.fixed)
                self.omitted[name] = {f"{name}.{member}": reason for member, reason in members.items()}
            else:
                self.definitions[name], reason = self._choice_of_types(source.type, source.blocked)
                self.omitted[name] = {name: reason} if reason is not None else {}
        except UnsupportedMessage as exc:
            self._failed[source] = exc
            # Definitions that refer to this one need another form.
            self._pending.extend(self._dependents.get(source, ()))
        finally:
            self._current = None

    def element(self, element: XsdElement, blocked: Set[str] = frozenset()) -> JsonSchemaObject:
        if element.abstract:
            raise UnsupportedMessage("abstract element")
        if element.identities:
            raise UnsupportedMessage("identity constraint")
        if element.alternatives:
            raise UnsupportedMessage("type alternatives")
        if element.fixed is not None:
            type_ = element.type
            if isinstance(type_, XsdSimpleType):
                return fixed_text(type_, element.fixed)
            assert isinstance(type_, XsdComplexType)
            if type_.name == ANY_TYPE:
                # An empty element takes the fixed value.
                return self.of_type(type_)
            if isinstance(type_.content, XsdGroup):
                raise UnsupportedMessage("fixed value of mixed content")
            # The fixed value may not be valid for a derived type.
            return self._reference(_Source(type_, fixed=element.fixed))
        schema = self.of_type(element.type, blocked | set(element.block.split()))
        # An element without content still needs its required attributes and the name of a type if the declared one is
        # abstract, which `null` has no place for.
        if (
            element.nillable
            and not element.type.abstract
            and not any(attribute.use == "required" for attribute in element.attributes.values())
        ):
            return {"anyOf": [schema, {"type": "null"}]}
        return schema

    def of_type(self, type_: XsdType, blocked: Set[str] = frozenset()) -> JsonSchemaObject:
        """Schema of the values of a type and the types derived from it, without the `blocked` kinds of derivation."""
        if isinstance(type_, XsdSimpleType):
            return simple_type(type_)
        assert isinstance(type_, XsdComplexType)
        if type_.name == ANY_TYPE:
            # Sent as an empty element.
            return _object({}, [])
        if is_encoded_array(type_):
            # Every array type is derived from the one without a type of its items.
            return self._reference(_Source(type_))
        blocked = DERIVATIONS & {*blocked, *type_.block.split()}
        has_derived = any(allowed is not type_ for allowed in _allowed_types(type_, blocked).values())
        return self._reference(_Source(type_, blocked if has_derived else None))

    def _reference(self, source: _Source) -> JsonSchemaObject:
        if self._current is not None:
            self._dependents.setdefault(source, {})[self._current] = None
        if source in self._failed:
            raise self._failed[source]
        name = self._names.get(source)
        if name is None:
            type_ = source.type
            # An anonymous type goes by the element that declares it.
            named = type_ if type_.local_name or type_.parent is None else type_.parent
            base = named.local_name or "Anonymous"
            if source.blocked is not None:
                base = f"{base}.{TYPE_KEY}"
            name = base
            suffix = 1
            while name in self.definitions:
                suffix += 1
                name = f"{base}{suffix}"
            self._names[source] = name
            self.definitions[name] = {}
            self._pending.append(source)
        return {"$ref": f"{DEFINITIONS}{quote(name)}"}

    def _choice_of_types(self, declared: XsdComplexType, blocked: Set[str]) -> tuple[JsonSchemaObject, str | None]:
        """Schema of the values of the declared type and the types derived from it, and why some are never generated."""
        own: JsonSchemaObject | None = None
        derived: list[JsonSchemaObject] = []
        failures: list[str] = []
        for name, type_ in _allowed_types(declared, blocked).items():
            try:
                members = self._reference(_Source(type_))
            except UnsupportedMessage as exc:
                failures.append(f"{exc.reason} in type `{name}`")
                continue
            if type_ is declared:
                own = members
            else:
                derived.append(_object({TYPE_KEY: {"const": name}, GROUP_KEY: members}, [TYPE_KEY, GROUP_KEY]))
        if own is None and not derived:
            # The error for the declared type, which this raises now or after converting it, is the one to report.
            own = self._reference(_Source(declared))
        # One reason stands for all of them, as hundreds of types can have the same problem.
        others = f" (and {len(failures) - 1} more)" if len(failures) > 1 else ""
        reason = f"{failures[0]}{others}" if failures else None
        branches = derived
        if own is not None:
            # A group with all derived types keeps the declared one as frequent as all of them together.
            branches = [own, *([_object({GROUP_KEY: {"anyOf": derived}}, [GROUP_KEY])] if derived else [])]
        return {"anyOf": branches}, reason

    def _complex(self, type_: XsdComplexType, omitted: dict[str, str], fixed: str | None) -> JsonSchemaObject:
        if type_.abstract:
            raise UnsupportedMessage("abstract type")
        if type_.assertions:
            raise UnsupportedMessage("type with assertions")
        properties: dict[str, JsonSchemaObject] = {}
        required: list[str] = []
        for key, attribute in read_attributes(type_).items():
            if attribute.use == "prohibited":
                continue
            try:
                properties[key] = self._attribute(attribute)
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
        text = simple_type(content) if fixed is None else fixed_text(content, fixed)
        return _object({**properties, TEXT_KEY: text}, [*required, TEXT_KEY])

    def _attribute(self, attribute: XsdAttribute) -> JsonSchemaObject:
        if self._is_encoded:
            # The encoding has a place only for elements.
            raise UnsupportedMessage('attribute in a message with `use="encoded"`')
        return simple_type(attribute.type) if attribute.fixed is None else fixed_text(attribute.type, attribute.fixed)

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


def _allowed_types(declared: XsdComplexType, blocked: Set[str]) -> dict[str, XsdComplexType]:
    """Types that an element can have, by the name in generated values."""
    return {
        name: type_
        for name, type_ in concrete_types(declared).items()
        if type_ is declared or not any(type_.is_derived(declared, kind) for kind in blocked)
    }


def _omit(particle: Particle, exc: UnsupportedMessage, omitted: dict[str, str]) -> None:
    for member in members_of([particle]):
        omitted.setdefault(member.key, exc.reason)
