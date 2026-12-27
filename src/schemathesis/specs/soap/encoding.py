"""Arrays of the SOAP 1.1 encoding."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeGuard

from xmlschema.validators import XsdAttribute, XsdComplexType

from schemathesis.specs.soap.wsdl import ENCODING_NAMESPACE, WSDL, UnsupportedMessage

if TYPE_CHECKING:
    from xmlschema.validators import XsdType

ARRAY_TYPE = f"{{{ENCODING_NAMESPACE}}}arrayType"


def is_encoded_array(type_: XsdType) -> TypeGuard[XsdComplexType]:
    return isinstance(type_, XsdComplexType) and ARRAY_TYPE in type_.attributes


def array_item_type(type_: XsdComplexType) -> XsdType:
    """Type of the items of an encoded array; raises `UnsupportedMessage` if they cannot be generated or read."""
    attribute = type_.attributes[ARRAY_TYPE]
    assert isinstance(attribute, XsdAttribute)
    # The WSDL adds the type to the declaration of the attribute.
    declared = attribute.elem.get(f"{WSDL}arrayType")
    if declared is None:
        raise UnsupportedMessage("array that does not say what its items are")
    name, _, dimensions = declared.partition("[")
    prefix, _, local = name.rpartition(":")
    namespace = (attribute.schema.source.get_nsmap(attribute.elem) or {}).get(prefix)
    items = type_.maps.types.get(f"{{{namespace}}}{local}" if namespace else local)
    if items is None or dimensions != "]":
        raise UnsupportedMessage(f"array of `{declared}`")
    return items
