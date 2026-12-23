"""Checks of SOAP responses against the envelope rules and the WSDL of the operation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from xmlschema import XMLSchemaException
from xmlschema.validators import XsdComplexType, XsdSimpleType

from schemathesis.soap.checks import MalformedSoapEnvelope, SoapSchemaViolation, UndeclaredSoapFault
from schemathesis.specs.soap.envelope import MalformedEnvelope, read_envelope
from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from xmlschema.validators import XsdElement

    from schemathesis.core.transport import Response
    from schemathesis.specs.soap.envelope import Fault, SoapMessage
    from schemathesis.specs.soap.wsdl import Message, Operation

# Errors shown for one response.
MAX_ERRORS = 3
# Prefixes in the path of an element, which every response can choose anew.
_PREFIXES = re.compile(r"\{[^}]*\}|[^/:\[\]]+:")
_INDEXES = re.compile(r"\[\d+\]")


def validate_response(label: str, operation: Operation, response: Response) -> None:
    try:
        message = read_envelope(response)
    except MalformedEnvelope as exc:
        # Without a body there is nothing to read. Errors without an envelope come from in front of the service.
        if exc.rule == "empty" and (operation.output is None or not 200 <= response.status_code < 300):
            return
        if exc.rule in ("empty", "not-xml", "root") and not 200 <= response.status_code < 300:
            return
        raise MalformedSoapEnvelope(operation=label, rule=exc.rule, message=exc.message) from None
    if message.version != operation.soap_version and message.fault is None:
        raise MalformedSoapEnvelope(
            operation=label,
            rule="version",
            message=f"The response is a SOAP {message.version} envelope, the binding declares SOAP "
            f"{operation.soap_version}",
        )
    if message.fault is not None:
        _validate_fault(label, operation, message.fault, message.prefixes)
    elif operation.output is not None:
        _validate_output(label, operation, message)


def _validate_output(label: str, operation: Operation, message: SoapMessage) -> None:
    output = operation.output
    assert output is not None
    if output.use != "literal" or any(part.missing is not None for part in output.parts):
        return
    is_rpc = operation.style == "rpc"
    if len(message.payloads) > 1 and (is_rpc or len(output.parts) <= 1):
        raise MalformedSoapEnvelope(
            operation=label,
            rule="body",
            message=f"`Body` has {len(message.payloads)} children, expected at most one",
        )
    if is_rpc:
        _validate_rpc_output(label, operation.name, output, message)
    else:
        _validate_document_output(label, output, message)


def _validate_rpc_output(label: str, name: str, output: Message, message: SoapMessage) -> None:
    expected = f"{name}Response"
    if output.namespace:
        expected = f"{{{output.namespace}}}{expected}"
    children = {child.tag: child for child in _require_element(label, message.payload, expected)}
    for part in output.parts:
        child = children.get(part.name)
        if child is None:
            raise SoapSchemaViolation(
                operation=label,
                location=part.name,
                message=f"The response lacks the `{part.name}` part of the output message",
            )
        if isinstance(part.type, (XsdComplexType, XsdSimpleType)):
            _raise_errors(label, part.name, part.type, child, message.prefixes)


def _validate_document_output(label: str, output: Message, message: SoapMessage) -> None:
    payload = message.payload
    if not output.parts:
        if payload is not None:
            raise SoapSchemaViolation(
                operation=label,
                location="",
                message=f"The response has `{payload.tag}` in its body, the output message declares an empty one",
            )
        return
    element = output.parts[0].element
    if len(output.parts) > 1 or element is None:
        return
    payload = _require_element(label, payload, element.name or "")
    _raise_errors(label, local_name(element.name), element, payload, message.prefixes)


def _require_element(label: str, payload: Element | None, expected: str) -> Element:
    if payload is None or payload.tag != expected:
        found = f"`{payload.tag}`" if payload is not None else "an empty body"
        raise SoapSchemaViolation(
            operation=label,
            location="",
            message=f"The response has {found}, the output message declares `{expected}`",
        )
    return payload


def _raise_errors(
    label: str,
    root: str,
    declaration: XsdElement | XsdComplexType | XsdSimpleType,
    element: Element,
    prefixes: dict[str, str],
) -> None:
    if isinstance(declaration, XsdSimpleType):
        errors = declaration.iter_errors(element.text or "", namespaces=prefixes)
    else:
        errors = declaration.iter_errors(element, namespaces=prefixes)
    found = []
    try:
        for error in errors:
            path = _PREFIXES.sub("", error.path or root)
            found.append((path, f"{path}: {error.reason}"))
            if len(found) == MAX_ERRORS:
                break
    except XMLSchemaException as exc:
        # The response names a type the WSDL does not have, or one that does not fit.
        found.append((root, f"{root}: {exc.args[0] if exc.args else exc}"))
    if found:
        raise SoapSchemaViolation(
            operation=label,
            location=_INDEXES.sub("", found[0][0]),
            message="The response does not match the schema of the output message\n\n"
            + "\n".join(f"- {text}" for _, text in found),
        )


def _validate_fault(label: str, operation: Operation, fault: Fault, prefixes: dict[str, str]) -> None:
    declared = {element.name: element for element in operation.faults.values() if element is not None}
    # A service that declares no faults says nothing about their details.
    if not declared or not fault.detail:
        return
    matched = [element for element in fault.detail if element.tag in declared]
    if not matched:
        if None in operation.faults.values():
            # It can be the fault with the unknown detail.
            return
        names = ", ".join(f"`{element.tag}`" for element in fault.detail)
        raise UndeclaredSoapFault(
            operation=label,
            detail=names,
            message=f"The fault detail is {names}, the operation declares "
            + ", ".join(f"`{name}`" for name in declared),
        )
    for element in matched:
        _raise_errors(label, local_name(element.tag), declared[element.tag], element, prefixes)
