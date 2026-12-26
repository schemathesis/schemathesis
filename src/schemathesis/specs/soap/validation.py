"""Conformance of SOAP messages in responses to the WSDL of the operation."""

from __future__ import annotations

import re
from decimal import Decimal
from itertools import islice
from typing import TYPE_CHECKING

from xmlschema.exceptions import XMLSchemaException
from xmlschema.validators import XsdAnyAttribute, XsdAnyElement, XsdComplexType, XsdElement, XsdSimpleType
from xmlschema.validators.helpers import decimal_validator

from schemathesis.core.output import truncate_text
from schemathesis.soap.checks import SoapSchemaViolation
from schemathesis.specs.soap.responses import XSI_TYPE
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from collections.abc import Iterator
    from xml.etree.ElementTree import Element

    from xmlschema import XMLSchemaValidationError
    from xmlschema.validators import XsdType

    from schemathesis.specs.soap.faults import Fault
    from schemathesis.specs.soap.responses import SoapMessage
    from schemathesis.specs.soap.wsdl import Operation

XOP_INCLUDE = "{http://www.w3.org/2004/08/xop/include}Include"
# Violations shown for one response, and the length of each.
MAX_VIOLATIONS = 3
MAX_VIOLATION_LENGTH = 200
# Elements nested deeper are not checked, as the validator is recursive.
MAX_DEPTH = 100
# What differs between paths of the same element: namespace prefixes and positions of repeated elements.
_PREFIXES = re.compile(r"\{[^}]*\}|[^/:\[\]]+:")
_POSITIONS = re.compile(r"\[\d+\]")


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
    if output is None or output.use != "literal" or output.has_attachments:
        return
    if any(part.missing is not None for part in output.parts):
        return
    if operation.style == "rpc":
        wrapper = f"{operation.name}Response"
        if output.namespace:
            _require_body(label, message, [f"{{{output.namespace}}}{wrapper}"])
        else:
            _require_body(label, message, [wrapper], is_qualified=False)
        accessors = {element.tag: element for element in message.payloads[0]}
        for part in output.parts:
            if part.name not in accessors:
                text = f"The response lacks the `{part.name}` part of the output message"
                raise SoapSchemaViolation(operation=label, location=part.name, message=text)
            if part.type is not None:
                _validate(label, part.type, accessors[part.name], message.namespaces)
    elif not output.parts:
        _require_body(label, message, [])
    elif len(output.parts) == 1 and output.parts[0].element is not None:
        element = output.parts[0].element
        _require_body(label, message, [element.name])
        _validate(label, element, message.payloads[0], message.namespaces)


def describe_violations(operation: Operation, message: SoapMessage) -> str | None:
    """How a request breaks the input message of the operation, or `None` if it does not."""
    assert operation.input is not None
    violations = []
    parts = operation.input.parts
    if operation.style == "rpc":
        accessors = {element.tag: element for payload in message.payloads for element in payload}
        types = {part.name: part.type for part in parts if part.type is not None}
        for name, type_ in types.items():
            if name in accessors:
                violations.extend(_read_violations(type_, accessors.pop(name), message.namespaces))
            else:
                violations.append((f"/{name}", f"- /{name}: The part is missing"))
        violations.extend((f"/{name}", f"- /{name}: The message has no such part") for name in accessors)
    else:
        elements = [part.element for part in parts if part.element is not None]
        for element, payload in zip(elements, message.payloads, strict=False):
            violations.extend(_read_violations(element, payload, message.namespaces))
    return "\n".join(text for _, text in violations[:MAX_VIOLATIONS]) or None


def has_declared_detail(operation: Operation, fault: Fault) -> bool:
    """Whether the operation declares an element in the detail of the fault."""
    declared = _declared_details(operation)
    return any(detail.tag in declared for detail in fault.detail)


def _declared_details(operation: Operation) -> dict[str, XsdElement]:
    return {element.name: element for element in operation.faults.values() if element is not None}


def _require_body(label: str, message: SoapMessage, expected: list[str], *, is_qualified: bool = True) -> None:
    tags = [payload.tag for payload in message.payloads]
    if (tags if is_qualified else [local_name(tag) for tag in tags]) != expected:
        text = f"The response has {_names(tags)} in its body, the output message declares {_names(expected)}"
        raise SoapSchemaViolation(operation=label, location="", message=text)


def _names(tags: list[str]) -> str:
    return ", ".join(f"`{tag}`" for tag in tags) or "nothing"


def _validate(label: str, declaration: XsdElement | XsdType, element: Element, namespaces: dict[str, str]) -> None:
    violations = _read_violations(declaration, element, namespaces)
    if violations:
        raise SoapSchemaViolation(
            operation=label,
            location=_POSITIONS.sub("", violations[0][0]),
            message="The response does not match its type in the WSDL:\n\n" + "\n".join(text for _, text in violations),
        )


def _read_violations(
    declaration: XsdElement | XsdType, element: Element, namespaces: dict[str, str]
) -> list[tuple[str, str]]:
    """Path and description of the first violations."""
    root = f"/{local_name(element.tag)}"
    violations = []
    for path, reason in islice(_violations(declaration, element, namespaces), MAX_VIOLATIONS):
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
            if isinstance(declaration, XsdComplexType) and XSI_TYPE in element.attrib:
                declaration = declaration.maps.get_instance_type(element.attrib[XSI_TYPE], declaration, namespaces)
            assert isinstance(declaration, (XsdElement, XsdComplexType))
            errors = declaration.iter_errors(
                element, namespaces=namespaces, max_depth=MAX_DEPTH, validation_hook=_is_attached
            )
        yield from (
            (error.path, error.reason) for error in errors if not _is_undeclared(error) and not _is_large_decimal(error)
        )
    # The response names a type the WSDL does not have, or one that does not fit.
    except (XMLSchemaException, KeyError, TypeError) as exc:
        yield None, str(exc.args[0]) if exc.args else str(exc)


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
