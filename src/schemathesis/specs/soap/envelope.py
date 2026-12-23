"""SOAP envelopes: writing requests from generated values and reading responses."""

from __future__ import annotations

import io
from base64 import b64encode
from dataclasses import dataclass, field
from decimal import Decimal
from email import message_from_bytes
from email.message import Message
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from xml.etree.ElementTree import ParseError

import xmlschema
from xmlschema.exceptions import XMLResourceForbidden
from xmlschema.validators import XsdComplexType, XsdGroup

from schemathesis.core.transport import response_content_type
from schemathesis.specs.soap.converter import (
    ANY_TYPE,
    ATTRIBUTE_PREFIX,
    TEXT_KEY,
    content_keys,
    particle_keys,
    repeats,
)
from schemathesis.specs.soap.wsdl import local_name, namespace_of, to_utf8

if TYPE_CHECKING:
    from collections.abc import Callable
    from xml.etree.ElementTree import Element

    from xmlschema.validators import XsdElement, XsdType

    from schemathesis.core.transport import Response
    from schemathesis.specs.soap.wsdl import Operation

    # Namespace prefixes in scope of an element.
    NamespaceLookup = Callable[[Element], dict[str, str] | None]

ENVELOPE_NAMESPACES = {
    "1.1": "http://schemas.xmlsoap.org/soap/envelope/",
    "1.2": "http://www.w3.org/2003/05/soap-envelope",
}
VERSIONS = {namespace: version for version, namespace in ENVELOPE_NAMESPACES.items()}
XSI_NAMESPACE = "http://www.w3.org/2001/XMLSchema-instance"
XSI_TYPE = f"{{{XSI_NAMESPACE}}}type"
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
# Stands for a binary value sent as a separate part of a multipart message.
XOP_INCLUDE = "{http://www.w3.org/2004/08/xop/include}Include"
# A parser turns a literal carriage return into a line feed, and whitespace in attributes into spaces.
_TEXT_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\r": "&#13;"})
_ATTRIBUTE_ESCAPES = str.maketrans(
    {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "\r": "&#13;", "\n": "&#10;", "\t": "&#9;"}
)


def write_envelope(operation: Operation, body: object) -> bytes:
    """Envelope for a request of `operation` with `body` as the value of its message."""
    message = operation.input
    assert message is not None
    if operation.style == "rpc":
        assert isinstance(body, dict)
        parts = "".join(
            _write(part.name, "", part.type, body[part.name], "")
            for part in message.parts
            if part.type is not None and part.name in body
        )
        # Parts have no namespace, so the wrapper's one is bound to a prefix.
        prefix, declaration = "", ""
        if message.namespace:
            prefix, declaration = "rpc:", f' xmlns:rpc="{_attribute(message.namespace)}"'
        payload = f"<{prefix}{operation.name}{declaration}>{parts}</{prefix}{operation.name}>"
    elif message.parts and message.parts[0].element is not None:
        payload = write_element(message.parts[0].element, body, "")
    else:
        payload = ""
    namespace = ENVELOPE_NAMESPACES[operation.soap_version]
    return (
        f'<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="{namespace}">'
        f"<soap:Body>{payload}</soap:Body></soap:Envelope>"
    ).encode()


def write_element(element: XsdElement, value: object, scope: str) -> str:
    """XML of `element` with `value`; `scope` is the default namespace where it is written."""
    is_local = element.ref is None and element.parent is not None
    namespace = "" if is_local and not element.qualified else namespace_of(element.name)
    return _write(local_name(element.name), namespace, element.type, value, scope)


def _write(name: str, namespace: str, type_: XsdType, value: object, scope: str) -> str:
    opening = f"<{name}" if namespace == scope else f'<{name} xmlns="{_attribute(namespace)}"'
    if value is None:
        return f'{opening} xmlns:xsi="{XSI_NAMESPACE}" xsi:nil="true"/>'
    if not isinstance(type_, XsdComplexType) or not isinstance(value, dict):
        return f"{opening}>{_text(_lexical(type_, value))}</{name}>"
    if type_.name == ANY_TYPE:
        return f"{opening}/>"
    attributes, content = _complex(type_, value, namespace)
    return f"{opening}{attributes}>{content}</{name}>"


def _complex(type_: XsdComplexType, value: dict[str, Any], scope: str) -> tuple[str, str]:
    attributes = []
    for key, item in value.items():
        if not key.startswith(ATTRIBUTE_PREFIX):
            continue
        name = key[len(ATTRIBUTE_PREFIX) :]
        text = _attribute(_lexical(type_.attributes[name].type, item))
        namespace = namespace_of(name)
        if not namespace:
            attributes.append(f' {name}="{text}"')
        elif namespace == XML_NAMESPACE:
            attributes.append(f' xml:{local_name(name)}="{text}"')
        else:
            prefix = f"a{len(attributes)}"
            attributes.append(f' xmlns:{prefix}="{_attribute(namespace)}" {prefix}:{local_name(name)}="{text}"')
    content = type_.content
    if not isinstance(content, XsdGroup):
        body = _text(_lexical(content, value[TEXT_KEY])) if TEXT_KEY in value else ""
        return "".join(attributes), body
    members = content_keys(content)
    known = {key for key, _ in members}
    for key in value:
        if not key.startswith(ATTRIBUTE_PREFIX) and key not in known:
            raise ValueError(f"`{key}` is not a member of `{type_.name or 'the type'}`; it has {sorted(known)}")
    body = "".join(_particle(particle, value[key], scope) for key, particle in members if key in value)
    return "".join(attributes), body


def _group(group: XsdGroup, value: dict[str, Any], scope: str) -> str:
    written = [_particle(particle, value[key], scope) for key, particle in particle_keys(group) if key in value]
    # One branch of a choice is present.
    return "".join(written[:1] if group.model == "choice" else written)


def _particle(particle: XsdElement | XsdGroup, value: Any, scope: str) -> str:
    items = value if repeats(particle) else [value]
    if isinstance(particle, XsdGroup):
        return "".join(_group(particle, item, scope) for item in items)
    return "".join(write_element(particle, item, scope) for item in items)


def _lexical(type_: XsdType | None, value: object) -> str:
    """Text of a value as its simple type writes it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        item_type = getattr(type_, "item_type", type_)
        return " ".join(_lexical(item_type, item) for item in value)
    if isinstance(value, float):
        primitive = getattr(type_, "primitive_type", None)
        if primitive is not None and local_name(primitive.name) in ("float", "double"):
            return repr(value)
        # `xs:decimal` has no exponent form.
        return format(Decimal(repr(value)), "f")
    return str(value)


def _text(value: str) -> str:
    return value.translate(_TEXT_ESCAPES)


def _attribute(value: str) -> str:
    return value.translate(_ATTRIBUTE_ESCAPES)


@dataclass(slots=True)
class Fault:
    # Local name of the fault code, without the part after a dot.
    code: str
    code_namespace: str
    # Subcodes of SOAP 1.2, and the part after the dot of a SOAP 1.1 code.
    subcodes: list[str]
    reason: str
    # Element children of `detail`.
    detail: list[Element] = field(default_factory=list)


@dataclass(slots=True)
class SoapMessage:
    version: str
    # Children of `Body`.
    payloads: list[Element]
    fault: Fault | None
    # Namespace prefixes of the values in the body.
    prefixes: dict[str, str]

    @property
    def payload(self) -> Element | None:
        return self.payloads[0] if self.payloads else None


class MalformedEnvelope(Exception):
    """A response that breaks a rule every SOAP envelope follows."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule
        self.message = message


def read_envelope(response: Response) -> SoapMessage:
    """Read a response as a SOAP message, checking the structure of the envelope and of a fault in it."""
    result = _read_envelope(response.content, response_content_type(response) or "")
    if isinstance(result, MalformedEnvelope):
        # An exception collects the frames of every place it is raised from, and the cache outlives them.
        raise MalformedEnvelope(result.rule, result.message)
    return result


# Several checks read the same response.
@lru_cache(maxsize=8)
def _read_envelope(content: bytes, content_type: str) -> SoapMessage | MalformedEnvelope:
    try:
        return _parse(content, content_type)
    except MalformedEnvelope as exc:
        return exc.with_traceback(None)


def _load(content: bytes, charset: str | None) -> xmlschema.XMLResource:
    # Entity declarations are refused, and nothing a response refers to is fetched.
    # Content given directly could be read as the location of a document.
    try:
        return xmlschema.XMLResource(io.BytesIO(to_utf8(content)), defuse="always", allow="none")
    # The parser raises the last two for encodings it cannot read.
    except (ParseError, LookupError, ValueError):
        if charset is None:
            raise
        try:
            text = content.decode(charset)
        except (LookupError, UnicodeDecodeError):
            text = None
        if text is None:
            raise
        # The encoding can be given only in the `Content-Type` header.
        return xmlschema.XMLResource(io.StringIO(text), defuse="always", allow="none")


def _split_multipart(content: bytes, content_type: str) -> tuple[bytes, dict[str, bytes]]:
    """The envelope of a multipart response, and its other parts by ID."""
    message = message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + content)
    parts = {}
    for index, part in enumerate(message.walk()):
        if not part.is_multipart():
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            # The header is not text when it contains other characters than ASCII.
            parts[str(part.get("Content-ID", index)).strip(" <>")] = payload
    # The first part has the envelope when the header does not name another one.
    start = str(message.get_param("start", "")).strip(" <>")
    return parts.pop(start if start in parts else next(iter(parts))), parts


def _inline_attachments(root: Element, attachments: dict[str, bytes]) -> None:
    """Put attached binary values in the places that refer to them."""
    for element in root.iter():
        if len(element) == 1 and element[0].tag == XOP_INCLUDE:
            identifier = unquote(element[0].get("href", "").removeprefix("cid:"))
            element.text = b64encode(attachments.get(identifier, b"")).decode()
            del element[0]


def _collect_prefixes(root: Element, nsmap: NamespaceLookup) -> dict[str, str]:
    """Namespace prefixes of all elements in one map.

    A prefix can mean different things in different elements, so types named in the response get prefixes of their own.
    """
    prefixes: dict[str, str] = {}
    types: dict[str, str] = {}
    for element in root.iter():
        scope = nsmap(element) or {}
        for prefix, namespace in scope.items():
            prefixes.setdefault(prefix, namespace)
        name = element.get(XSI_TYPE)
        if name is not None:
            prefix, _, local = name.strip().rpartition(":")
            if prefix in scope:
                own = types.setdefault(scope[prefix], f"type{len(types)}")
                element.set(XSI_TYPE, f"{own}:{local}")
    return {**prefixes, **{prefix: namespace for namespace, prefix in types.items()}}


def _parse(content: bytes, content_type: str) -> SoapMessage:
    resource, attachments = _load_message(content, content_type)
    version, body = _open_envelope(resource.root)
    nsmap = resource.get_nsmap
    fault = _read_fault(version, body, nsmap)
    if attachments:
        _inline_attachments(body, attachments)
    return SoapMessage(version=version, payloads=list(body), fault=fault, prefixes=_collect_prefixes(body, nsmap))


def _load_message(content: bytes, content_type: str) -> tuple[xmlschema.XMLResource, dict[str, bytes]]:
    """The XML document of a response and the parts attached to it."""
    if not content.strip():
        raise MalformedEnvelope("empty", "The response has no body")
    header = Message()
    header["Content-Type"] = content_type
    attachments: dict[str, bytes] = {}
    if header.get_content_type() == "multipart/related":
        content, attachments = _split_multipart(content, content_type)
    try:
        return _load(content, header.get_content_charset()), attachments
    except XMLResourceForbidden as exc:
        raise MalformedEnvelope("forbidden", f"The response uses XML features SOAP forbids: {exc}") from None
    except (ParseError, xmlschema.XMLSchemaException, LookupError, ValueError) as exc:
        raise MalformedEnvelope("not-xml", f"The response is not well-formed XML: {exc}") from None


def _open_envelope(root: Element) -> tuple[str, Element]:
    """SOAP version of an envelope and its body."""
    namespace = namespace_of(root.tag)
    if local_name(root.tag) != "Envelope" or namespace not in VERSIONS:
        raise MalformedEnvelope("root", f"The root element is `{root.tag}`, not a SOAP `Envelope`")
    children = [child.tag for child in root]
    body_tag = f"{{{namespace}}}Body"
    if children not in ([body_tag], [f"{{{namespace}}}Header", body_tag]):
        names = ", ".join(f"`{local_name(tag)}`" for tag in children) or "nothing"
        raise MalformedEnvelope(
            "structure", f"`Envelope` contains {names}, expected an optional `Header` and one `Body`"
        )
    return VERSIONS[namespace], root[-1]


def _read_fault(version: str, body: Element, nsmap: NamespaceLookup) -> Fault | None:
    namespace = ENVELOPE_NAMESPACES[version]
    if not len(body) or body[0].tag != f"{{{namespace}}}Fault":
        return None
    return _fault_11(body[0], nsmap) if version == "1.1" else _fault_12(body[0], namespace, nsmap)


def _resolve(element: Element, nsmap: NamespaceLookup) -> tuple[str, str]:
    """Namespace and local name of the qualified name in an element's text."""
    prefix, _, name = (element.text or "").strip().rpartition(":")
    return (nsmap(element) or {}).get(prefix, ""), name


def _fault_11(fault: Element, nsmap: NamespaceLookup) -> Fault:
    allowed = ("faultcode", "faultstring", "faultactor", "detail")
    unexpected = [child.tag for child in fault if child.tag not in allowed]
    if unexpected:
        raise MalformedEnvelope(
            "fault", f"`Fault` contains `{unexpected[0]}`, expected only unqualified {', '.join(allowed)}"
        )
    code = fault.find("faultcode")
    reason = fault.find("faultstring")
    if code is None or reason is None:
        raise MalformedEnvelope("fault", "`Fault` lacks `faultcode` or `faultstring`")
    namespace, name = _resolve(code, nsmap)
    name, _, subcode = name.partition(".")
    detail = fault.find("detail")
    return Fault(
        code=name,
        code_namespace=namespace,
        subcodes=[subcode] if subcode else [],
        reason=(reason.text or "").strip(),
        detail=list(detail) if detail is not None else [],
    )


def _fault_12(fault: Element, namespace: str, nsmap: NamespaceLookup) -> Fault:
    soap = f"{{{namespace}}}"
    value = fault.find(f"{soap}Code/{soap}Value")
    text = fault.find(f"{soap}Reason/{soap}Text")
    if value is None or text is None:
        raise MalformedEnvelope("fault", "`Fault` lacks `Code/Value` or `Reason/Text`")
    code_namespace, name = _resolve(value, nsmap)
    subcodes = []
    subcode = fault.find(f"{soap}Code/{soap}Subcode")
    while subcode is not None:
        nested = subcode.find(f"{soap}Value")
        if nested is not None:
            subcodes.append(_resolve(nested, nsmap)[1])
        subcode = subcode.find(f"{soap}Subcode")
    detail = fault.find(f"{soap}Detail")
    return Fault(
        code=name,
        code_namespace=code_namespace,
        subcodes=subcodes,
        reason=(text.text or "").strip(),
        detail=list(detail) if detail is not None else [],
    )
