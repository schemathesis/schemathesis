"""SOAP messages in HTTP responses."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from email import message_from_bytes
from email.message import Message
from functools import lru_cache
from typing import TYPE_CHECKING, TypeAlias
from xml.etree.ElementTree import ParseError

import xmlschema
from xmlschema.exceptions import XMLResourceExceeded, XMLResourceForbidden

from schemathesis.core.transport import response_content_type
from schemathesis.soap.checks import MalformedSoapEnvelope
from schemathesis.specs.soap.envelope import ENVELOPE_NAMESPACES
from schemathesis.specs.soap.faults import Fault
from schemathesis.specs.soap.wsdl import local_name, namespace_of, to_utf8
from schemathesis.transport.serialization import XML_SCHEMA_INSTANCE_NAMESPACE

if TYPE_CHECKING:
    from collections.abc import Callable
    from xml.etree.ElementTree import Element

    from schemathesis.core.transport import Response
    from schemathesis.specs.soap.wsdl import Operation

NamespaceLookup: TypeAlias = "Callable[[Element], dict[str, str] | None]"
XSI_TYPE = f"{{{XML_SCHEMA_INSTANCE_NAMESPACE}}}type"
_FIRST_TAG = re.compile(rb"<(?:[\w.-]+:)?(\w+)")
VERSIONS = {namespace: version for version, namespace in ENVELOPE_NAMESPACES.items()}


class MalformedEnvelope(Exception):
    """A response that breaks a rule every SOAP envelope follows."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule
        self.message = message


@dataclass(slots=True)
class SoapMessage:
    version: str
    # Children of `Body`.
    payloads: list[Element]
    fault: Fault | None
    # Namespaces of the prefixes in the values of the body.
    namespaces: dict[str, str]


def validate_envelope(label: str, operation: Operation, response: Response) -> SoapMessage | None:
    """The SOAP message of a response, or `None` if it has none for a good reason. Otherwise raises a failure."""
    message = read_message(response)
    if isinstance(message, MalformedEnvelope):
        if is_sent_before_service(message, response):
            return None
        if operation.output is None and message.rule == "empty":
            return None
        # Its envelope may be valid.
        if message.rule == "too-large":
            return None
        raise MalformedSoapEnvelope(operation=label, rule=message.rule, message=message.message)
    # A service refuses a request of a version it does not support in its own version.
    if message.version != operation.soap_version and message.fault is None:
        raise MalformedSoapEnvelope(
            operation=label,
            rule="version",
            message=f"The response is a SOAP {message.version} envelope, "
            f"the binding declares SOAP {operation.soap_version}",
        )
    return message


def is_sent_before_service(message: MalformedEnvelope, response: Response) -> bool:
    """Whether the response is an error without an envelope, e.g. from a proxy or for an unknown path."""
    return not 200 <= response.status_code < 300 and message.rule in ("empty", "not-xml", "root")


def is_read_by_checks(response: Response) -> bool:
    """Whether the service sent the response, and it is small enough to read."""
    message = read_message(response)
    return not isinstance(message, MalformedEnvelope) or (
        message.rule != "too-large" and not is_sent_before_service(message, response)
    )


def read_fault(response: Response) -> Fault | None:
    message = read_message(response)
    return message.fault if isinstance(message, SoapMessage) else None


def read_message(response: Response) -> SoapMessage | MalformedEnvelope:
    """The SOAP message of a response, or which rule of SOAP envelopes it breaks."""
    return _read_message(response.content, response_content_type(response) or "")


def read_envelope(content: bytes) -> SoapMessage | MalformedEnvelope:
    """The SOAP message of a request, or which rule of SOAP envelopes it breaks."""
    return _read_message(content, "")


def sent_values(response: Response) -> list[str]:
    """Texts and attributes in the envelope that the response answers; none if the request has no envelope."""
    content = response.request.body
    if not isinstance(content, bytes):
        return []
    try:
        root = _load(content, "").root
    except MalformedEnvelope:
        return []
    return [*root.itertext(), *(value for element in root.iter() for value in element.attrib.values())]


# Several checks read the same response.
@lru_cache(maxsize=8)
def _read_message(content: bytes, content_type: str) -> SoapMessage | MalformedEnvelope:
    try:
        document = _load(content, content_type)
        version, body = _open_envelope(document.root)
        fault = _find_fault(version, body, document.get_nsmap)
        namespaces = _collect_namespaces(body, document.get_nsmap)
        return SoapMessage(version=version, payloads=list(body), fault=fault, namespaces=namespaces)
    except MalformedEnvelope as exc:
        return exc.with_traceback(None)


def _load(content: bytes, content_type: str) -> xmlschema.XMLResource:
    if not content.strip():
        raise MalformedEnvelope("empty", "The response has no body")
    header = Message()
    header["Content-Type"] = content_type
    if header.get_content_type() == "multipart/related":
        content = _envelope_part(content, content_type)
    try:
        return _parse(content, header.get_content_charset())
    except XMLResourceExceeded:
        raise MalformedEnvelope("too-large", "The response is too large or too deep to check") from None
    except XMLResourceForbidden as exc:
        raise MalformedEnvelope("forbidden", f"The response uses XML features SOAP forbids: {exc}") from None
    # The parser raises the last two for encodings it cannot read.
    except (ParseError, xmlschema.XMLSchemaException, LookupError, ValueError) as exc:
        # Only the service writes envelopes, so a broken one does not come from a proxy.
        tag = _FIRST_TAG.search(content)
        rule = "broken-xml" if tag is not None and tag[1] == b"Envelope" else "not-xml"
        raise MalformedEnvelope(rule, f"Cannot read the response as XML: {exc}") from None


def _parse(content: bytes, charset: str | None) -> xmlschema.XMLResource:
    # Entity declarations are refused, and nothing a response refers to is fetched.
    # Content given directly could be read as the location of a document.
    try:
        return xmlschema.XMLResource(io.BytesIO(to_utf8(content)), defuse="always", allow="none")
    except (ParseError, LookupError, ValueError):
        if charset is None:
            raise
        # The encoding can be given only in the `Content-Type` header.
        return xmlschema.XMLResource(io.StringIO(content.decode(charset)), defuse="always", allow="none")


def _envelope_part(content: bytes, content_type: str) -> bytes:
    """The part of a multipart response with the envelope."""
    message = message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + content)
    parts = [part for part in message.walk() if not part.is_multipart()]
    start = _part_id(message.get_param("start", ""))
    # The first part has the envelope when the header does not name another one.
    envelope = next((part for part in parts if start and _part_id(part["Content-ID"]) == start), parts[0])
    payload = envelope.get_payload(decode=True)
    assert isinstance(payload, bytes)
    return payload


def _part_id(value: object) -> str:
    # A header is not text when it has characters outside ASCII.
    return str(value).strip(" <>")


def _open_envelope(root: Element) -> tuple[str, Element]:
    """SOAP version of an envelope and its body."""
    namespace = namespace_of(root.tag)
    if local_name(root.tag) != "Envelope" or namespace not in VERSIONS:
        raise MalformedEnvelope("root", f"The root element is `{root.tag}`, not a SOAP `Envelope`")
    version = VERSIONS[namespace]
    header, body = f"{{{namespace}}}Header", f"{{{namespace}}}Body"
    tags = [child.tag for child in root]
    index = 1 if tags[:1] == [header] else 0
    # SOAP 1.1 allows elements of other namespaces after `Body`.
    if tags[index : index + 1] != [body] or any(
        version != "1.1" or namespace_of(tag) in ("", namespace) for tag in tags[index + 1 :]
    ):
        names = ", ".join(f"`{local_name(tag)}`" for tag in tags) or "nothing"
        raise MalformedEnvelope(
            "structure", f"`Envelope` contains {names}, expected an optional `Header` and one `Body`"
        )
    return version, root[index]


def _collect_namespaces(body: Element, namespaces_of: NamespaceLookup) -> dict[str, str]:
    """Namespaces of all prefixes in the body.

    A prefix can mean different things in different elements, so types named in the body get prefixes of their own.
    """
    namespaces: dict[str, str] = {}
    types: dict[str, str] = {}
    for element in body.iter():
        scope = namespaces_of(element) or {}
        for prefix, namespace in scope.items():
            # Only names of types depend on the default namespace.
            if prefix:
                namespaces.setdefault(prefix, namespace)
        name = element.get(XSI_TYPE)
        if name is not None:
            prefix, _, local = name.strip().rpartition(":")
            if scope.get(prefix):
                own = types.setdefault(scope[prefix], f"type{len(types)}")
                element.set(XSI_TYPE, f"{own}:{local}")
    return {**namespaces, **{prefix: namespace for namespace, prefix in types.items()}}


def _find_fault(version: str, body: Element, namespaces_of: NamespaceLookup) -> Fault | None:
    soap = f"{{{ENVELOPE_NAMESPACES[version]}}}"
    fault = body.find(f"{soap}Fault")
    if fault is None:
        return None
    if version == "1.1":
        code, reason, detail = fault.find("faultcode"), fault.find("faultstring"), fault.find("detail")
        required = "an unqualified `faultcode` or `faultstring`"
    else:
        code, reason = fault.find(f"{soap}Code/{soap}Value"), fault.find(f"{soap}Reason/{soap}Text")
        detail = fault.find(f"{soap}Detail")
        required = "`Code/Value` or `Reason/Text`"
    if code is None or reason is None:
        raise MalformedEnvelope("fault", f"`Fault` lacks {required}")
    namespaces, codes = [], []
    for value in (code, *fault.iterfind(f"{soap}Code//{soap}Subcode/{soap}Value")):
        prefix, _, name = (value.text or "").strip().rpartition(":")
        namespaces.append((namespaces_of(value) or {}).get(prefix, ""))
        codes.append(name)
    if version == "1.1":
        # Subcodes follow the code after dots.
        codes = codes[0].split(".")
    return Fault(
        namespaces=namespaces,
        codes=codes,
        reason=(reason.text or "").strip(),
        detail=list(detail) if detail is not None else [],
    )
