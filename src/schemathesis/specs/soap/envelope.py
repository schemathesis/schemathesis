"""SOAP envelopes for generated request values."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING

from xmlschema.validators import XsdAtomic, XsdAttribute, XsdComplexType, XsdGroup, XsdSimpleType

from schemathesis.specs.soap.content import Member, members_of, read_content
from schemathesis.specs.soap.converter import ANY_TYPE, ATTRIBUTE_PREFIX, TEXT_KEY
from schemathesis.specs.soap.simple_types import item_type
from schemathesis.specs.soap.wsdl import local_name, namespace_of
from schemathesis.transport.serialization import XML_SCHEMA_INSTANCE_NAMESPACE, escape_xml, escape_xml_attribute

if TYPE_CHECKING:
    from collections.abc import Collection

    from xmlschema.validators import XsdElement, XsdType

    from schemathesis.specs.soap.wsdl import Operation

ENVELOPE_NAMESPACES = {
    "1.1": "http://schemas.xmlsoap.org/soap/envelope/",
    "1.2": "http://www.w3.org/2003/05/soap-envelope",
}
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"


class InvalidValue(Exception):
    """A value that the message it is given for has no place for."""


def write_envelope(operation: Operation, body: object) -> bytes:
    """Envelope for a request of `operation` with `body` as the value of its message."""
    message = operation.input
    assert message is not None
    if operation.style == "rpc":
        types = {part.name: part.type for part in message.parts if part.type is not None}
        values = _members_of(body, types, operation.name)
        parts = "".join(_write(name, "", type_, values[name], "") for name, type_ in types.items() if name in values)
        # Parts have no namespace, so the wrapper's one is bound to a prefix.
        prefix, declaration = "", ""
        if message.namespace:
            prefix, declaration = "rpc:", f' xmlns:rpc="{escape_xml_attribute(message.namespace)}"'
        payload = f"<{prefix}{operation.name}{declaration}>{parts}</{prefix}{operation.name}>"
    else:
        payload = "".join(_element(part.element, body, "") for part in message.parts if part.element is not None)
    namespace = ENVELOPE_NAMESPACES[operation.soap_version]
    return (
        f'<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="{namespace}">'
        f"<soap:Body>{payload}</soap:Body></soap:Envelope>"
    ).encode()


def _members_of(value: object, known: Collection[str], name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InvalidValue(f"`{name}` takes an object, not {value!r}")
    for key in value:
        if key not in known:
            raise InvalidValue(f"`{key}` is not a member of `{name}`, which has {sorted(known)}")
    return value


def _element(element: XsdElement, value: object, scope: str) -> str:
    """XML of `element` with `value`; `scope` is the default namespace where it is written."""
    is_local = element.ref is None and element.parent is not None
    namespace = "" if is_local and not element.qualified else namespace_of(element.name)
    return _write(local_name(element.name), namespace, element.type, value, scope)


def _write(name: str, namespace: str, type_: XsdType, value: object, scope: str) -> str:
    opening = f"<{name}" if namespace == scope else f'<{name} xmlns="{escape_xml_attribute(namespace)}"'
    if value is None:
        return f'{opening} xmlns:xsi="{XML_SCHEMA_INSTANCE_NAMESPACE}" xsi:nil="true"/>'
    if type_.name == ANY_TYPE:
        return f"{opening}/>"
    if not isinstance(type_, XsdComplexType):
        return f"{opening}>{escape_xml(_value_text(type_, value))}</{name}>"
    attributes, content = _attributes_and_content(name, type_, value, namespace)
    return f"{opening}{attributes}>{content}</{name}>"


def _attributes_and_content(name: str, type_: XsdComplexType, value: object, scope: str) -> tuple[str, str]:
    """Attributes and content of an element with a complex type."""
    declared = {
        f"{ATTRIBUTE_PREFIX}{key}": attribute
        for key, attribute in type_.attributes.items()
        if isinstance(attribute, XsdAttribute)
    }
    content = type_.content
    members = (
        {member.key: member for member in members_of(read_content(content))} if isinstance(content, XsdGroup) else {}
    )
    values = _members_of(value, {*declared, *members} if isinstance(content, XsdGroup) else {*declared, TEXT_KEY}, name)
    attributes = []
    for key, attribute in declared.items():
        if key not in values:
            continue
        text = escape_xml_attribute(_value_text(attribute.type, values[key]))
        qualified = key.removeprefix(ATTRIBUTE_PREFIX)
        namespace, local = namespace_of(qualified), local_name(qualified)
        if not namespace:
            attributes.append(f' {local}="{text}"')
        elif namespace == XML_NAMESPACE:
            attributes.append(f' xml:{local}="{text}"')
        else:
            prefix = f"a{len(attributes)}"
            attributes.append(f' xmlns:{prefix}="{escape_xml_attribute(namespace)}" {prefix}:{local}="{text}"')
    if not isinstance(content, XsdGroup):
        body = escape_xml(_value_text(content, values[TEXT_KEY])) if TEXT_KEY in values else ""
    else:
        body = "".join(_member(member, values[key], scope) for key, member in members.items() if key in values)
    return "".join(attributes), body


def _member(member: Member, value: object, scope: str) -> str:
    if not member.is_list:
        return _element(member.element, value, scope)
    if not isinstance(value, list):
        raise InvalidValue(f"`{member.key}` takes a list, not {value!r}")
    return "".join(_element(member.element, item, scope) for item in value)


def _value_text(type_: XsdType | None, value: object) -> str:
    """Text of a value as its simple type writes it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        items = item_type(type_) if isinstance(type_, XsdSimpleType) and type_.is_list() else None
        return " ".join(_value_text(items, item) for item in value)
    if isinstance(value, float) and not (
        isinstance(type_, XsdAtomic) and local_name(type_.primitive_type.name or "") in ("float", "double")
    ):
        # `xs:decimal` has no exponent form.
        return format(Decimal(repr(value)), "f")
    return str(value)
