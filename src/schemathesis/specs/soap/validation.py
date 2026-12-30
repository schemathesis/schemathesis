"""Conformance of SOAP messages in responses to the WSDL of the operation."""

from __future__ import annotations

import re
from decimal import Decimal
from itertools import groupby, islice
from typing import TYPE_CHECKING

from xmlschema.exceptions import XMLSchemaException
from xmlschema.utils.qnames import get_extended_qname, get_prefixed_qname
from xmlschema.validators import (
    XMLSchemaDecodeError,
    XsdAnyAttribute,
    XsdAnyElement,
    XsdAtomicBuiltin,
    XsdAttribute,
    XsdComplexType,
    XsdElement,
    XsdEnumerationFacets,
    XsdFacet,
    XsdGroup,
    XsdPatternFacets,
    XsdSimpleType,
    XsdType,
)
from xmlschema.validators.helpers import decimal_validator

from schemathesis.core.output import truncate_text
from schemathesis.soap.checks import SoapSchemaViolation
from schemathesis.specs.soap.content import members_of, read_content
from schemathesis.specs.soap.converter import ANY_TYPE
from schemathesis.specs.soap.encoding import array_item_type, is_encoded_array
from schemathesis.specs.soap.library_texts import in_plain_words
from schemathesis.specs.soap.responses import XSI_TYPE
from schemathesis.specs.soap.wsdl import UnsupportedMessage, local_name
from schemathesis.transport.serialization import XML_SCHEMA_INSTANCE_NAMESPACE

if TYPE_CHECKING:
    from collections.abc import Iterator, MutableMapping
    from xml.etree.ElementTree import Element

    from xmlschema import XMLSchemaValidationError

    from schemathesis.specs.soap.faults import Fault
    from schemathesis.specs.soap.responses import SoapMessage
    from schemathesis.specs.soap.wsdl import Message, Operation

XSI_NIL = f"{{{XML_SCHEMA_INSTANCE_NAMESPACE}}}nil"
XOP_INCLUDE = "{http://www.w3.org/2004/08/xop/include}Include"
# Violations shown for one message, and the length of each.
MAX_VIOLATIONS = 3
MAX_VIOLATION_LENGTH = 200
# Elements nested deeper are not checked, as the validator is recursive.
MAX_DEPTH = 100
# What differs between paths of the same element: namespace prefixes and positions of repeated elements.
_PREFIXES = re.compile(r"\{[^}]*\}|[^/:\[\]]+:")
_POSITIONS = re.compile(r"\[\d+\]")
# How the validator starts errors about values of attributes, with the name of the attribute.
_ATTRIBUTE = re.compile(r"attribute (\S+?)=")


def validate_message(label: str, operation: Operation, message: SoapMessage) -> None:
    """Raise a failure if the message is not the output or a fault the operation declares."""
    if message.fault is not None:
        declared = _declared_details(operation)
        for detail in message.fault.detail:
            # Services can have faults the WSDL does not mention.
            if detail.tag in declared:
                _validate(label, declared[detail.tag], detail, message.namespaces)
        return
    output = operation.output
    if output is None or output.has_attachments or any(part.missing is not None for part in output.parts):
        return
    if output.use == "encoded":
        _validate_encoded(label, operation, output, message)
    if output.use != "literal":
        return
    if operation.style == "rpc":
        accessors = {element.tag: element for element in _require_output(label, operation, output, message)}
        for part in output.parts:
            if part.name not in accessors:
                text = f"The response lacks the `{part.name}` part of the output message"
                raise SoapSchemaViolation(operation=label, location=part.name, message=text)
            if part.declaration is not None:
                _validate(label, part.declaration, accessors[part.name], message.namespaces)
    elif not output.parts:
        if message.payloads:
            raise _unexpected_body(label, message, None)
    elif len(output.parts) == 1 and output.parts[0].element is not None:
        response = _require_output(label, operation, output, message)
        _validate(label, output.parts[0].element, response, message.namespaces)


def output_element(operation: Operation, message: SoapMessage) -> Element | None:
    """Element of the body with the output of the operation, in any namespace; `None` if it has none."""
    output = operation.output
    assert output is not None
    tag = _output_tag(operation, output)
    for payload in message.payloads:
        if tag is not None and local_name(payload.tag) == local_name(tag):
            return payload
    if output.use != "encoded":
        return None
    # The SOAP encoding gives no meaning to the name. A fault may come in the namespace of another SOAP version.
    return next((payload for payload in message.payloads if local_name(payload.tag) != "Fault"), None)


def _output_tag(operation: Operation, output: Message) -> str | None:
    if operation.style == "rpc":
        wrapper = f"{operation.name}Response"
        return f"{{{output.namespace}}}{wrapper}" if output.namespace else wrapper
    return output.parts[0].element.name if len(output.parts) == 1 and output.parts[0].element is not None else None


def _require_output(label: str, operation: Operation, output: Message, message: SoapMessage) -> Element:
    """The output of the operation; raises a failure if the body has something else."""
    tag = _output_tag(operation, output)
    response = output_element(operation, message)
    # A wrapper without a declared namespace can have any.
    is_any_namespace = operation.style == "rpc" and not output.namespace
    if response is None or len(message.payloads) != 1 or not (is_any_namespace or response.tag == tag):
        raise _unexpected_body(label, message, tag)
    return response


def _validate_encoded(label: str, operation: Operation, output: Message, message: SoapMessage) -> None:
    """Raise a failure if a value in an encoded response is not of its type."""
    # Other elements in the body are values that the response refers to.
    if (operation.style, operation.soap_version, len(message.payloads)) != ("rpc", "1.1", 1):
        return
    (response,) = message.payloads
    values = {local_name(element.tag): element for element in response}
    if len(output.parts) == len(response) == 1:
        # The name of the return value means nothing.
        values = {output.parts[0].name: response[0]}
    for part in output.parts:
        if part.type is not None and part.name in values:
            _validate(label, part.type, values[part.name], message.namespaces, is_encoded=True)


def describe_violations(operation: Operation, message: SoapMessage) -> str | None:
    """How a request breaks the input message of the operation, or `None` if it does not."""
    assert operation.input is not None
    violations = []
    parts = operation.input.parts
    if operation.style == "rpc":
        accessors = {element.tag: element for payload in message.payloads for element in payload}
        is_encoded = operation.input.use == "encoded"
        declarations = {
            part.name: declaration
            for part in parts
            if (declaration := part.type if is_encoded else part.declaration) is not None
        }
        for name, declaration in declarations.items():
            if name in accessors:
                violations.extend(_read_violations(declaration, accessors.pop(name), message.namespaces, is_encoded))
            elif not is_encoded:
                violations.append((f"/{name}", f"- /{name}: The part is missing"))
        if not is_encoded:
            violations.extend((f"/{name}", f"- /{name}: The message has no such part") for name in accessors)
    else:
        elements = [part.element for part in parts if part.element is not None]
        for element, payload in zip(elements, message.payloads, strict=False):
            violations.extend(_read_violations(element, payload, message.namespaces))
    return _list_violations(violations) or None


def has_declared_detail(operation: Operation, fault: Fault) -> bool:
    """Whether the operation declares an element in the detail of the fault."""
    declared = _declared_details(operation)
    return any(detail.tag in declared for detail in fault.detail)


def _declared_details(operation: Operation) -> dict[str, XsdElement]:
    return {element.name: element for element in operation.faults.values() if element is not None}


def _unexpected_body(label: str, message: SoapMessage, expected: str | None) -> SoapSchemaViolation:
    found = _names([payload.tag for payload in message.payloads])
    declared = _names([expected] if expected is not None else [])
    text = f"The response has {found} in its body, the output message declares {declared}"
    return SoapSchemaViolation(operation=label, location="", message=text)


def _names(tags: list[str]) -> str:
    return ", ".join(f"`{tag}`" for tag in tags) or "nothing"


def _validate(
    label: str,
    declaration: XsdElement | XsdType,
    element: Element,
    namespaces: dict[str, str],
    is_encoded: bool = False,
) -> None:
    violations = _read_violations(declaration, element, namespaces, is_encoded)
    if violations:
        raise SoapSchemaViolation(
            operation=label,
            location=_POSITIONS.sub("", violations[0][0]),
            message=f"The response does not match its type in the WSDL:\n\n{_list_violations(violations)}",
        )


def _list_violations(violations: list[tuple[str, str]]) -> str:
    lines = [text for _, text in violations[:MAX_VIOLATIONS]]
    if len(violations) > MAX_VIOLATIONS:
        lines.append("- ... and more")
    return "\n".join(lines)


def _read_violations(
    declaration: XsdElement | XsdType, element: Element, namespaces: dict[str, str], is_encoded: bool = False
) -> list[tuple[str, str]]:
    """Path and description of the violations to show, and of one more if there are others."""
    root = f"/{local_name(element.tag)}"
    violations = []
    read = _encoded_violations if is_encoded else _violations
    for path, reason in islice(read(declaration, element, namespaces), MAX_VIOLATIONS + 1):
        path = _PREFIXES.sub("", path or root)
        violations.append((path, truncate_text(f"- {path}: {reason}", MAX_VIOLATION_LENGTH)))
    return violations


def _violations(
    declaration: XsdElement | XsdType, element: Element, namespaces: dict[str, str]
) -> Iterator[tuple[str | None, str | None]]:
    try:
        errors: Iterator[XMLSchemaValidationError]
        if isinstance(declaration, XsdSimpleType):
            errors = declaration.iter_errors(element.text or "", namespaces=namespaces)
        else:
            assert isinstance(declaration, XsdElement)
            errors = declaration.iter_errors(
                element, namespaces=namespaces, max_depth=MAX_DEPTH, validation_hook=_is_attached
            )
        described = (
            (error.path, _describe(error))
            for error in errors
            if not _is_undeclared(error) and not _is_large_decimal(error) and not _is_misread_name(error)
        )
        # The validator can refuse one value several times for the same reason.
        yield from (violation for violation, _ in groupby(described))
    except KeyError as exc:
        yield None, _unknown_type(exc.args[0])
    # The message names a type that does not fit.
    except (XMLSchemaException, TypeError) as exc:
        yield None, in_plain_words(str(exc.args[0]) if exc.args else str(exc))
    # The validator stops at valid dates and durations that Python cannot hold, without the errors found before.
    except OverflowError:
        return


def _describe(error: XMLSchemaValidationError) -> str:
    """What is wrong, naming the refused value."""
    # Conflicting declarations of an element are reported with the text in place of the value.
    if error.reason is None:
        return in_plain_words(str(error.obj))
    # The text of a `KeyError` is quoted.
    if isinstance(error.validator, XsdElement) and error.reason.startswith('"'):
        return _unknown_type(error.reason.strip('"'))
    type_: object = None
    if isinstance(error.validator, XsdPatternFacets):
        type_ = error.validator.parent
    elif isinstance(error, XMLSchemaDecodeError):
        type_ = error.validator
    if isinstance(type_, XsdAtomicBuiltin):
        attribute, separator, _ = error.reason.partition(f"={error.obj!r}: ")
        prefix = f"{attribute}{separator}" if separator else ""
        return f"{prefix}invalid value {error.obj!r} for xs:{type_.local_name}"
    reason = in_plain_words(error.reason)
    # Errors in attributes start with the name of the attribute and its value.
    is_value = isinstance(error.obj, (str, int, float)) or isinstance(error.validator, XsdFacet)
    if reason.startswith("attribute ") or not is_value or isinstance(error.obj, list):
        return reason
    value = repr(error.obj) if isinstance(error.obj, str) else str(error.obj)
    return reason if reason == f"invalid value {value}" else f"{reason}, got {value}"


def _unknown_type(reason: str) -> str:
    return f"An element has an unknown `xsi:type`: {reason}"


def _encoded_violations(
    declaration: XsdElement | XsdType, element: Element, namespaces: dict[str, str]
) -> Iterator[tuple[str | None, str | None]]:
    """Values that no variation of the SOAP encoding allows.

    A message can leave out values that are null or a default, write them elsewhere and not say which types they have.
    """
    assert isinstance(declaration, XsdType)
    pending = [(f"/{local_name(element.tag)}", declaration, element)]
    while pending:
        path, type_, element = pending.pop()
        if "href" in element.attrib or element.get(XSI_NIL) in ("true", "1") or type_.name == ANY_TYPE:
            continue
        simple = type_.content if isinstance(type_, XsdComplexType) else type_
        if isinstance(simple, XsdSimpleType):
            if len(element):
                yield path, "The element has other elements inside, its type allows only text"
            else:
                yield from ((path, reason) for _, reason in _violations(simple, element, namespaces))
            continue
        assert isinstance(type_, XsdComplexType)
        named = _named_type(type_, element, namespaces)
        if named is None:
            continue
        text = (element.text or "").strip()
        if text and not named.mixed:
            yield path, f"The element has the text `{text}`, its type allows only elements"
        pending.extend(reversed(_encoded_children(path, named, element)))


def _named_type(type_: XsdComplexType, element: Element, namespaces: dict[str, str]) -> XsdComplexType | None:
    """Type of an element in the SOAP encoding; `None` if it names one that is unknown or does not fit its own."""
    if XSI_TYPE not in element.attrib:
        return type_
    prefix, _, name = element.attrib[XSI_TYPE].rpartition(":")
    named = type_.maps.types.get(f"{{{namespaces.get(prefix)}}}{name}")
    if is_encoded_array(type_):
        # Arrays name the type they all derive from.
        return type_ if named is not None and is_encoded_array(named) else None
    return named if isinstance(named, XsdComplexType) and named.is_derived(type_) else None


def _encoded_children(path: str, type_: XsdComplexType, element: Element) -> list[tuple[str, XsdType, Element]]:
    """Elements inside a value with their paths and types."""
    if is_encoded_array(type_):
        try:
            items = array_item_type(type_)
        except UnsupportedMessage:
            return []
        return [(f"{path}/{local_name(child.tag)}[{index}]", items, child) for index, child in enumerate(element, 1)]
    assert isinstance(type_.content, XsdGroup)
    members = {member.element.local_name: member.element for member in members_of(read_content(type_.content))}
    children: list[tuple[str, XsdType, Element]] = []
    for child in element:
        name = local_name(child.tag)
        # An empty element has the default value of its declaration.
        if name in members and (len(child) or child.text or members[name].value_constraint is None):
            children.append((f"{path}/{name}", members[name].type, child))
    return children


def _is_attached(element: Element, declaration: XsdElement) -> bool:
    """Whether another part of a multipart response has the value of the element."""
    return (
        len(element) == 1
        and element[0].tag == XOP_INCLUDE
        and (declaration.type.is_simple() or declaration.type.has_simple_content())
    )


def _is_undeclared(error: XMLSchemaValidationError) -> bool:
    """Whether the error is about data under a wildcard that the WSDL does not declare, so nothing tells if it fits."""
    if isinstance(error.validator, XsdAnyAttribute):
        # The value is absent when no schema with its namespace is loaded.
        return error.obj is None or error.validator.is_matching(error.obj[0])
    return isinstance(error.validator, XsdAnyElement)


def _is_large_decimal(error: XMLSchemaValidationError) -> bool:
    """Whether the error is about a valid decimal that a 64-bit float cannot hold, which the validator refuses."""
    return error.validator is decimal_validator and isinstance(error.obj, Decimal)


def _is_misread_name(error: XMLSchemaValidationError) -> bool:
    """Whether the error is only about the prefix of a default or fixed name.

    The validator reads the prefix as one of the message, or compares it as text, while it is one of the schema.
    """
    validator = error.validator
    if isinstance(validator, (XsdElement, XsdAttribute)):
        fixed = validator.fixed
        if fixed is None or not validator.type.is_qname() or not (error.reason or "").endswith(f"value {fixed!r}"):
            return False
        text = error.obj if isinstance(validator, XsdAttribute) else error.obj.text
        return _expand(text, error.namespaces) == _expand(fixed, validator.schema.namespaces)
    if not isinstance(validator, (XsdAtomicBuiltin, XsdEnumerationFacets)) or error.elem is None:
        return False
    attribute = _ATTRIBUTE.match(error.reason or "")
    if attribute is not None:
        return attribute[1] not in {get_prefixed_qname(name, error.namespaces) for name in error.elem.attrib}
    # An empty value is the one of the message.
    return not error.elem.text and bool(error.obj)


def _expand(name: str, namespaces: MutableMapping[str, str] | None) -> str:
    return get_extended_qname(name.strip(), namespaces)
