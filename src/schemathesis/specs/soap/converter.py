"""JSON Schemas for the values of XML Schema components, with one property per element and attribute."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from xmlschema.validators import (
    XsdAnyElement,
    XsdAtomic,
    XsdAttribute,
    XsdComplexType,
    XsdElement,
    XsdGroup,
    XsdSimpleType,
)

from schemathesis.specs.soap import formats
from schemathesis.specs.soap.wsdl import XSD, UnsupportedMessage, local_name, request_message

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from xmlschema.validators import XsdType

    from schemathesis.core.jsonschema.types import JsonSchemaObject
    from schemathesis.specs.soap.wsdl import Operation

ANY_TYPE = f"{XSD}anyType"
DEFINITIONS = "#/$defs/"
# Property name prefix of attributes.
ATTRIBUTE_PREFIX = "@"
# Property with the text of an element that also has attributes.
TEXT_KEY = "$value"
_FLOAT_LIMIT = 3.4028234e38


def repeats(element: XsdElement) -> bool:
    return element.max_occurs is None or element.max_occurs > 1


def element_keys(content: XsdGroup) -> list[tuple[str, XsdElement]]:
    """Property name of each element of a type's content, in document order.

    Elements go by local name, numbered when a name repeats.
    """
    keys = []
    used: Counter[str] = Counter()
    for particle in _particles(content):
        if isinstance(particle, XsdElement):
            name = particle.local_name or ""
            used[name] += 1
            keys.append((name if used[name] == 1 else f"{name}#{used[name]}", particle))
    return keys


def _particles(content: XsdGroup) -> Iterator[XsdElement | XsdAnyElement | XsdGroup]:
    """Particles of a type's content, with the ones of nested sequences that occur once in their place."""
    if content.model == "choice" or content.min_occurs != 1 or content.max_occurs != 1:
        # An empty sequence adds nothing, while nothing satisfies an empty choice.
        if content.max_occurs != 0 and (len(content) or content.model == "choice"):
            yield content
        return
    for particle in content:
        if isinstance(particle, XsdGroup) and particle.model == "sequence":
            yield from _particles(particle)
        elif particle.max_occurs != 0:
            yield particle


@dataclass(slots=True)
class RequestSchema:
    # Values the operation accepts as its request body; `None` for an empty SOAP body.
    schema: JsonSchemaObject | None
    # Why optional parts of the message are never generated, by `Type.member`.
    omitted: dict[str, str]


def request_schema(operation: Operation) -> RequestSchema:
    """Schema of the request body values of an operation; raises `UnsupportedMessage`."""
    message = request_message(operation)
    converter = Converter()
    if operation.style == "rpc":
        properties = {}
        for part in message.parts:
            if part.type is None:
                raise UnsupportedMessage(f"rpc message part `{part.name}` declared with `element`")
            properties[part.name] = converter.convert(partial(converter.of_type, part.type))
        schema = _object(properties, list(properties))
    else:
        if not message.parts:
            return RequestSchema(schema=None, omitted={})
        if len(message.parts) > 1:
            raise UnsupportedMessage("document-style message with several body parts")
        if message.parts[0].element is None:
            raise UnsupportedMessage("document-style message part declared with `type`")
        schema = converter.convert(partial(converter.element, message.parts[0].element))
    # Types that only unsupported parts of the message refer to are not needed.
    referenced = _referenced(schema, converter.definitions)
    omitted = {f"{name}.{member}": reason for name in referenced for member, reason in converter.omitted[name].items()}
    if referenced:
        schema = {**schema, "$defs": {name: converter.definitions[name] for name in sorted(referenced)}}
    return RequestSchema(schema=schema, omitted=dict(sorted(omitted.items())))


def _object(properties: dict[str, JsonSchemaObject], required: list[str]) -> JsonSchemaObject:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _referenced(schema: JsonSchemaObject, definitions: dict[str, JsonSchemaObject]) -> set[str]:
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
            return _simple(type_)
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

        def add(key: str, is_required: bool, build: Callable[[], JsonSchemaObject]) -> None:
            try:
                properties[key] = build()
            except UnsupportedMessage as exc:
                # A valid message can leave an optional member out.
                if is_required:
                    raise
                omitted[key] = exc.reason
            else:
                if is_required:
                    required.append(key)

        for name, attribute in type_.attributes.items():
            if isinstance(attribute, XsdAttribute) and attribute.use != "prohibited":
                add(f"{ATTRIBUTE_PREFIX}{name}", attribute.use == "required", partial(_attribute, attribute))
        content = type_.content
        if isinstance(content, XsdGroup):
            elements = dict(element_keys(content))
            omitted.update((key, reason) for key, reason in _unsupported_particles(content) if key not in elements)
            for key, element in elements.items():
                add(key, element.min_occurs > 0, partial(self._occurrences, element))
        else:
            add(TEXT_KEY, True, partial(_simple, content))
        return _object(properties, required)

    def _occurrences(self, element: XsdElement) -> JsonSchemaObject:
        schema = self.element(element)
        if not repeats(element):
            return schema
        array: JsonSchemaObject = {"type": "array", "items": schema, "minItems": element.min_occurs}
        if element.max_occurs is not None:
            array["maxItems"] = element.max_occurs
        return array


def _unsupported_particles(content: XsdGroup) -> Iterator[tuple[str, str]]:
    """Elements of the optional groups, with the reason they are left out; raises if a required one is unsupported."""
    for particle in _particles(content):
        if isinstance(particle, XsdElement):
            continue
        reason = f"`xs:{particle.model}` group" if isinstance(particle, XsdGroup) else "required `xs:any`"
        if particle.min_occurs:
            raise UnsupportedMessage(reason)
        if isinstance(particle, XsdGroup):
            for element in particle.iter_elements():
                if isinstance(element, XsdElement):
                    yield element.local_name or "", reason


def _attribute(attribute: XsdAttribute) -> JsonSchemaObject:
    return {"const": attribute.fixed} if attribute.fixed is not None else _simple(attribute.type)


def _simple(type_: XsdSimpleType) -> JsonSchemaObject:
    if type_.is_list():
        raise UnsupportedMessage("list type")
    if type_.is_union():
        raise UnsupportedMessage("union type")
    builtin = _builtin_name(type_)
    if builtin == "string":
        return {"type": "string"}
    if builtin == "boolean":
        return {"type": "boolean"}
    if builtin in ("decimal", "double"):
        return {"type": "number"}
    if builtin == "float":
        return {"type": "number", "minimum": -_FLOAT_LIMIT, "maximum": _FLOAT_LIMIT}
    format_name = formats.name_for(builtin)
    if format_name is not None:
        return {"type": "string", "format": format_name}
    # What is left are integers and types whose values depend on the rest of the document.
    if not isinstance(type_, XsdAtomic) or type_.primitive_type.name != f"{XSD}decimal":
        raise UnsupportedMessage(f"`xs:{builtin}`")
    schema: JsonSchemaObject = {"type": "integer"}
    if type_.min_value is not None:
        schema["minimum"] = type_.min_value
    if type_.max_value is not None:
        schema["maximum"] = type_.max_value
    return schema


def _builtin_name(type_: XsdSimpleType) -> str:
    """Name of the built-in type that `type_` is or restricts; raises if a restriction limits the values."""
    limit = None
    while type_.name is None or not type_.name.startswith(XSD):
        for name in type_.facets:
            # Receivers normalize whitespace themselves.
            if name != f"{XSD}whiteSpace":
                limit = local_name(name or "")
        base = type_.base_type
        # A restriction in simple content has a complex type as its base.
        content = base.content if isinstance(base, XsdComplexType) else base
        assert isinstance(content, XsdSimpleType)
        type_ = content
    builtin = local_name(type_.name)
    if limit is not None:
        raise UnsupportedMessage(f"`{limit}` on `xs:{builtin}`")
    return builtin
