"""WSDL 1.1 documents: SOAP bindings, their operations and the XML Schema components of their messages."""

from __future__ import annotations

import email.message
import functools
import io
import re
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import OpenerDirector, Request, url2pathname
from urllib.response import addinfourl
from xml.etree.ElementTree import ParseError

import xmlschema
from xmlschema.validators import XsdElement, XsdType

from schemathesis.core.errors import LoaderError
from schemathesis.specs.soap.library_texts import in_plain_words
from schemathesis.specs.soap.xml_schema import XMLSchema10, XMLSchema11

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from xml.etree.ElementTree import Element

WSDL_NAMESPACE = "http://schemas.xmlsoap.org/wsdl/"
XSD_NAMESPACE = "http://www.w3.org/2001/XMLSchema"
ENCODING_NAMESPACE = "http://schemas.xmlsoap.org/soap/encoding/"
WSDL = f"{{{WSDL_NAMESPACE}}}"
# Stands for the URL of the first document, which the parser gets as content.
TOP_DOCUMENT = ""
EMPTY_SCHEMA = f'<xs:schema xmlns:xs="{XSD_NAMESPACE}"/>'
XSD = f"{{{XSD_NAMESPACE}}}"
MIME = "{http://schemas.xmlsoap.org/wsdl/mime/}"
REMOTE_SCHEMES = ("http", "https")
IMPORT_WARNINGS = (xmlschema.XMLSchemaImportWarning, xmlschema.XMLSchemaIncludeWarning)
_SCHEMA_REFERENCES = tuple(f"{XSD}{name}" for name in ("import", "include", "redefine", "override"))
_ENCODING_DECLARATION = re.compile(
    rb"""(?P<start><\?xml\s[^>]*?)\s+encoding\s*=\s*["'](?P<encoding>[A-Za-z][A-Za-z0-9._-]*)["']"""
)
# Other kinds of spaces can be a part of a URI.
_WHITESPACE = re.compile("[ \t\r\n]+")
# Attributes of schema elements where whitespace is a part of the value.
_TEXT_ATTRIBUTES = frozenset({"value", "default", "fixed"})
SOAP_BINDINGS = {
    "{http://schemas.xmlsoap.org/wsdl/soap/}": "1.1",
    "{http://schemas.xmlsoap.org/wsdl/soap12/}": "1.2",
}


class UnsupportedMessage(Exception):
    """A message Schemathesis cannot generate or read, with the reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UndeclaredMessage(UnsupportedMessage):
    """A message that refers to a component none of the loaded documents declares."""


class InvalidWsdl(Exception):
    """A document that is not a readable WSDL 1.1 description."""


@dataclass(slots=True)
class RemoteDocument:
    content: bytes
    # Where it was found, after redirects.
    url: str


@dataclass(slots=True)
class Part:
    name: str
    # The global element a document-style part names.
    element: XsdElement | None
    # The type an rpc-style part names.
    type: XsdType | None
    # Why neither is available.
    missing: str | None = None
    # The element with a value of the type in rpc/literal messages.
    declaration: XsdElement | None = None


@dataclass(slots=True)
class Header:
    # Local name of its element, or the name of its part when there is no element.
    name: str
    element: XsdElement | None
    # Why requests cannot have it.
    unsupported: str | None = None


@dataclass(slots=True)
class Message:
    parts: list[Part]
    use: str
    # Namespace of the wrapper element in rpc style.
    namespace: str
    headers: list[Header]
    has_attachments: bool


@dataclass(slots=True)
class Operation:
    # `None` for a binding no service exposes.
    service: str | None
    port: str | None
    binding: str
    port_type: str
    name: str
    soap_version: str
    address: str | None
    action: str
    style: str
    input: Message | None
    output: Message | None
    # Detail elements of the declared faults by fault name; `None` when the loaded schemas do not say what it is.
    faults: dict[str, XsdElement | None] = field(default_factory=dict)
    # Whether its port type declares several operations with this name.
    overloaded: bool = False

    @property
    def owner(self) -> str:
        """Name the operation is grouped under: its service, or its binding when no service exposes it."""
        return self.service if self.service is not None else self.binding


@dataclass(slots=True)
class Definitions:
    name: str
    operations: list[Operation]


def local_name(qualified: str) -> str:
    return qualified.rpartition("}")[2]


def namespace_of(qualified: str) -> str:
    return qualified[1:].partition("}")[0] if qualified.startswith("{") else ""


def _collapse_whitespace(value: str) -> str:
    return _WHITESPACE.sub(" ", value).strip(" ")


def _collapse_attributes(nodes: Iterable[Element]) -> None:
    """Remove the whitespace that names and URIs in attributes can have around them."""
    for node in nodes:
        for name, value in node.attrib.items():
            if name not in _TEXT_ATTRIBUTES:
                node.set(name, _collapse_whitespace(value))


def to_utf8(content: bytes) -> bytes:
    """The document in UTF-8 if its declaration names another encoding, as the parser reads only some of them."""
    match = _ENCODING_DECLARATION.match(content)
    if match is None or match["encoding"].lower() == b"utf-8":
        return content
    try:
        text = content.decode(match["encoding"].decode())
    except (LookupError, UnicodeDecodeError):
        # The parser reports what is wrong with it.
        return content
    declaration = match["start"].decode()
    return text.replace(match[0].decode(), declaration, 1).encode() if text.startswith(declaration) else content


class _DocumentOpener(OpenerDirector):
    """Reads the documents the XML library asks for: through the loader's own HTTP client or from local files."""

    def __init__(self, fetch: Callable[[str], RemoteDocument]) -> None:
        super().__init__()
        # Schemas can be built twice, which reads every document again.
        self.fetch = functools.cache(fetch)
        # The library escapes URLs, which can change their meaning. Keys are its URLs, values are the ones to request.
        self.unescaped_urls: dict[str, str] = {}
        # Where each downloaded document was found, which can differ from its URL after a redirect.
        self.addresses: dict[str, str] = {}
        # Where the loaded WSDL documents were found.
        self.wsdl_addresses: set[str | None] = set()
        # Why imported schemas could not be loaded, each reason once and in order.
        self.failed_imports: dict[str, None] = {}

    def open(self, fullurl: str | Request, data: Any = None, timeout: float | None = None) -> addinfourl:
        url = fullurl if isinstance(fullurl, str) else fullurl.full_url
        parts = urlsplit(url)
        if parts.scheme == "file":
            try:
                content = Path(url2pathname(parts.path)).read_bytes()
            except OSError as exc:
                raise URLError(exc.strerror or str(exc)) from exc
        else:
            try:
                document = self.fetch(self.unescaped_urls.get(url, url))
            except LoaderError as exc:
                raise URLError(exc.message) from exc
            self.addresses[url] = document.url
            content = document.content
        return addinfourl(io.BytesIO(to_utf8(content)), email.message.Message(), url, 200)

    def resolve(self, location: str, document_url: str | None) -> str:
        """Full URL of `location` in the document at `document_url`. Only local files can refer to local files."""
        location = location.strip()
        address = self.addresses.get(document_url or TOP_DOCUMENT)
        try:
            if address is not None:
                url = urljoin(address, location)
            elif urlsplit(location).scheme in REMOTE_SCHEMES:
                url = location
            else:
                url = xmlschema.normalize_url(location, document_url and document_url.rpartition("/")[0])
            scheme = urlsplit(url).scheme
        except ValueError:
            raise InvalidWsdl(f"`{location}` is not a valid URL") from None
        if scheme in REMOTE_SCHEMES:
            self.unescaped_urls[xmlschema.normalize_url(url)] = url
        elif scheme != "file":
            raise InvalidWsdl(f"`{location}` is neither an HTTP URL nor a file")
        elif document_url is None or not document_url.startswith("file:"):
            raise InvalidWsdl(f"refused to read the local file {url}")
        return url

    def _is_loaded_wsdl(self, url: str) -> bool:
        return self.addresses.get(xmlschema.normalize_url(url), url) in self.wsdl_addresses

    def resolve_schema_locations(self, schema: Element, document_url: str | None) -> None:
        """Replace locations in a downloaded schema with full URLs, and drop the ones that cannot be loaded."""
        _collapse_attributes(node for node in schema.iter() if node.tag.startswith(XSD))
        _include_own_namespace(schema)
        # The library resolves locations against the directory of the document, not its URL.
        for node in list(schema):
            location = node.get("schemaLocation")
            if location is None or node.tag not in _SCHEMA_REFERENCES:
                continue
            try:
                url = self.resolve(location, document_url)
            except InvalidWsdl as exc:
                self.failed_imports[str(exc)] = None
                if node.tag == f"{XSD}import":
                    del node.attrib["schemaLocation"]
                else:
                    schema.remove(node)
            else:
                if node.tag == f"{XSD}import" and self._is_loaded_wsdl(url):
                    # Schemas embedded in a WSDL document are imported by their namespace alone.
                    del node.attrib["schemaLocation"]
                elif (document_url or TOP_DOCUMENT) in self.addresses:
                    node.set("schemaLocation", url)


def _include_own_namespace(schema: Element) -> None:
    """Make imports of the schema's own namespace includes, as only these can add to it."""
    for node in schema.findall(f"{XSD}import"):
        if node.get("namespace", "") != schema.get("targetNamespace"):
            continue
        if node.get("schemaLocation") is None:
            schema.remove(node)
        else:
            node.tag = f"{XSD}include"
            del node.attrib["namespace"]


def _uses_http(transport: str | None) -> bool:
    """Whether a binding's transport is HTTP, which each SOAP version names by its own URI."""
    return transport is None or transport.rstrip("/").rpartition("/")[2].lower() in REMOTE_SCHEMES


class _SchemaLoader(xmlschema.SchemaLoader):
    """Loads what schemas import and include by the URLs the documents mean."""

    def load_declared_schemas(self, schema: xmlschema.XMLSchemaBase, other_sources: list[Any] | None = None) -> None:
        source = schema.source
        # Schemas embedded in a WSDL document have no URL of their own; their locations are already resolved.
        if source.url is not None:
            opener = self.maps.settings.opener
            assert isinstance(opener, _DocumentOpener)
            opener.resolve_schema_locations(source.root, source.url)
        # Schemas start in the mode of the whole set. Only its check for ambiguous content may be lax.
        if schema.errors:
            raise schema.errors[0]
        schema.validation = "strict"
        super().load_declared_schemas(schema, other_sources)
        # Services use arrays of the SOAP encoding without importing its schema.
        if ENCODING_NAMESPACE in schema.namespaces.values():
            schema.imported_namespaces.append(ENCODING_NAMESPACE)
            if self.is_missing(ENCODING_NAMESPACE):
                self.import_namespace(schema, ENCODING_NAMESPACE)

    def load_namespace(self, namespace: str, build: bool = True) -> bool:
        # Elements in responses can have any namespace, and nothing is downloaded for them.
        return namespace in self.maps.namespaces


def read(
    source: io.StringIO | io.BytesIO | Path | RemoteDocument, *, fetch: Callable[[str], RemoteDocument]
) -> Definitions:
    """Read a WSDL document, given as its content, its path or a downloaded document, with everything it imports.

    `fetch` downloads the HTTP documents it refers to. Local files are read only for documents that are local files.
    """
    opener = _DocumentOpener(fetch)
    if isinstance(source, RemoteDocument):
        opener.addresses[TOP_DOCUMENT] = source.url
        source = io.BytesIO(source.content)
    try:
        if isinstance(source, io.BytesIO):
            source = io.BytesIO(to_utf8(source.getvalue()))
        return _Reader(source, opener).definitions()
    # The parser raises the last two for encodings it cannot read.
    except (xmlschema.XMLSchemaException, ParseError, OSError, LookupError, ValueError) as exc:
        message = in_plain_words(str(exc))
        if opener.failed_imports:
            message += "\n\nSchemas it imports could not be loaded:\n" + "\n".join(opener.failed_imports)
        raise InvalidWsdl(message) from exc


@dataclass(slots=True)
class _Binding:
    """SOAP binding with the port type it exposes."""

    name: str
    node: Element
    # The document that declares it.
    document: xmlschema.XMLResource
    # Namespace of its SOAP elements, in braces.
    soap: str
    style: str
    port_type_name: str
    # `None` if none of the documents declares it.
    port_type: Element | None
    # The document that declares the port type.
    port_type_document: xmlschema.XMLResource


def _schema_nodes(document: xmlschema.XMLResource) -> list[Element]:
    """Schemas embedded in a WSDL document, or the document itself if a WSDL imports a schema directly."""
    if document.root.tag == f"{XSD}schema":
        return [document.root]
    return document.root.findall(f"{WSDL}types/{XSD}schema")


class _Reader:
    def __init__(self, source: io.StringIO | io.BytesIO | Path, opener: _DocumentOpener) -> None:
        self.opener = opener
        self.policy: dict[str, Any] = {"allow": "all", "defuse": "always", "opener": opener}
        self.failed_imports = opener.failed_imports
        self.documents: list[xmlschema.XMLResource] = []
        self._load(xmlschema.XMLResource(source, **self.policy), set())
        root = self.documents[0].root
        if root.tag != f"{WSDL}definitions":
            raise InvalidWsdl(f"The root element is `{local_name(root.tag)}`, not WSDL 1.1 `definitions`")
        # Schemas that need XML Schema 1.1 fail to build as 1.0. Ambiguous content is invalid in both, but widely used
        # services have it.
        try:
            self.schema = self._build_schema(XMLSchema10, validation="strict")
        except xmlschema.XMLSchemaException:
            self.schema = self._build_schema(XMLSchema11, validation="lax")
        self.messages = self._index("message")

    def _load(self, document: xmlschema.XMLResource, seen: set[str | None]) -> None:
        # Documents can refer to each other, also through redirects.
        address = self.opener.addresses.get(document.url or TOP_DOCUMENT, document.url)
        if address in seen:
            return
        seen.add(address)
        self.documents.append(document)
        if document.root.tag == f"{WSDL}definitions":
            self.opener.wsdl_addresses.add(address)
            _collapse_attributes(node for node in document.root.iter() if node.tag.startswith((WSDL, *SOAP_BINDINGS)))
        for node in document.root.iterfind(f"{WSDL}import"):
            location = node.get("location")
            if location:
                url = self.opener.resolve(location, document.url)
                self._load(xmlschema.XMLResource(url, **self.policy), seen)

    def _build_schema(self, cls: type[xmlschema.XMLSchemaBase], *, validation: str) -> xmlschema.XMLSchemaBase:
        schema: xmlschema.XMLSchemaBase | None = None
        with warnings.catch_warnings(record=True) as caught:
            for category in IMPORT_WARNINGS:
                warnings.simplefilter("always", category)
            for document in self.documents:
                for node in _schema_nodes(document):
                    self.opener.resolve_schema_locations(node, document.url)
                    source = document.subresource(node)
                    if schema is None:
                        schema = inline = cls(
                            source, validation=validation, build=False, loader_class=_SchemaLoader, **self.policy
                        )
                    else:
                        # Inline schemas import each other without a location, so they form one set.
                        inline = cls(source, global_maps=schema.maps, build=False, **self.policy)
                    # One namespace may be split over several imported documents; only the first is loaded by default.
                    for imported in node.iterfind(f"{XSD}import"):
                        location = imported.get("schemaLocation")
                        if location:
                            try:
                                inline.import_schema(
                                    imported.get("namespace", ""), location, base_url=document.base_url, force=True
                                )
                            except (OSError, xmlschema.XMLResourceError) as exc:
                                self.failed_imports[f"{location}: {exc}"] = None
            # An import that failed both ways is reported once.
            forced = [entry.partition(": ")[0] for entry in self.failed_imports]
            self.failed_imports.update(
                (str(entry.message), None)
                for entry in caught
                if issubclass(entry.category, IMPORT_WARNINGS)
                and not any(location in str(entry.message) for location in forced)
            )
        if schema is None:
            # Built-in types only, for messages that use nothing else.
            return cls(EMPTY_SCHEMA)
        try:
            schema.maps.build()
        except AttributeError as exc:
            # The library fails this way on valid types, such as a simple type derived from mixed content with elements.
            raise InvalidWsdl("The `xmlschema` library cannot read the schemas") from exc
        return schema

    def _index(self, tag: str) -> dict[str, tuple[xmlschema.XMLResource, Element]]:
        return {
            f"{{{document.root.get('targetNamespace', '')}}}{node.get('name')}": (document, node)
            for document in self.documents
            for node in document.root.iterfind(WSDL + tag)
        }

    def _qname(self, document: xmlschema.XMLResource, node: Element, attribute: str) -> str | None:
        value = node.get(attribute)
        if value is None:
            return None
        prefix, _, local = value.rpartition(":")
        # Declarations of a namespace keep the whitespace that `targetNamespace` loses.
        namespace = _collapse_whitespace((document.get_nsmap(node) or {}).get(prefix, ""))
        return f"{{{namespace}}}{local}"

    def _parts(self, name: str | None) -> list[Part]:
        if name is None or name not in self.messages:
            return [
                Part(name="", element=None, type=None, missing=f"message `{local_name(name or '')}` is not declared")
            ]
        document, node = self.messages[name]
        parts = []
        for part in node.iterfind(f"{WSDL}part"):
            element_name = self._qname(document, part, "element")
            type_name = self._qname(document, part, "type")
            # Schema components without a namespace are stored under their bare names.
            element = self.schema.maps.elements.get(element_name.removeprefix("{}")) if element_name else None
            type_ = self.schema.maps.types.get(type_name.removeprefix("{}")) if type_name else None
            missing = None
            if element is None and type_ is None:
                missing = f"`{local_name(element_name or type_name or '')}` is not declared in the loaded schemas"
                if self.failed_imports:
                    missing += "; imported schemas could not be loaded: " + "; ".join(self.failed_imports)
            name = part.get("name", "")
            declaration = None
            if type_ is not None:
                # Another schema may not import the type. The schema of built-in types ignores `xsi:type`.
                schema = self.schema if type_.schema.meta_schema is None else type_.schema
                declaration = schema.create_element(name, type_, type=type_.name)
            parts.append(Part(name=name, element=element, type=type_, missing=missing, declaration=declaration))
        return parts

    def _message(self, binding: _Binding, declared: Element | None, bound: Element | None) -> Message | None:
        """Message of a port type's input or output, as the same element of the binding writes it."""
        if declared is None:
            return None
        message = self._qname(binding.port_type_document, declared, "message")
        parts = self._parts(message)
        nodes = list(bound.iter(f"{binding.soap}header")) if bound is not None else []
        # A message with attachments nests its SOAP elements in the parts of a multipart one.
        body = next(bound.iter(f"{binding.soap}body"), None) if bound is not None else None
        selected = body.get("parts") if body is not None else None
        if selected is not None:
            names = selected.split()
            parts = [part for part in parts if part.name in names]
        else:
            in_headers = {
                node.get("part") for node in nodes if self._qname(binding.document, node, "message") == message
            }
            parts = [part for part in parts if part.name not in in_headers]
        return Message(
            parts=parts,
            use=body.get("use", "literal") if body is not None else "literal",
            namespace=body.get("namespace", "") if body is not None else "",
            headers=self._headers(binding, nodes),
            has_attachments=bound is not None
            and any(part.find(f"{binding.soap}body") is None for part in bound.iter(f"{MIME}part")),
        )

    def _headers(self, binding: _Binding, nodes: list[Element]) -> list[Header]:
        headers: dict[str, Header] = {}
        for node in nodes:
            name = node.get("part", "")
            parts = self._parts(self._qname(binding.document, node, "message"))
            part = next((part for part in parts if part.name == name), None)
            if part is None:
                header = Header(name=name, element=None, unsupported="header with an undeclared part")
            elif part.element is None:
                reason = "header declared with `type`" if part.type is not None else "header with an undeclared element"
                header = Header(name=name, element=None, unsupported=reason)
            else:
                use = node.get("use", "literal")
                header = Header(
                    name=part.element.local_name or "",
                    element=part.element,
                    unsupported=None if use == "literal" else f'`use="{use}"`',
                )
            # Some documents declare the same header twice.
            headers.setdefault(part.element.name if part is not None and part.element is not None else name, header)
        return list(headers.values())

    def definitions(self) -> Definitions:
        root = self.documents[0].root
        return Definitions(name=root.get("name", ""), operations=list(self._operations()))

    def _operations(self) -> Iterator[Operation]:
        bindings: dict[str | None, _Binding] = {binding.name: binding for binding in self._bindings()}
        exposed = set()
        for document, service in self._index("service").values():
            for port in service.iterfind(f"{WSDL}port"):
                binding = bindings.get(self._qname(document, port, "binding"))
                if binding is not None:
                    exposed.add(binding.name)
                    yield from self._port_operations(binding, service, port)
        # Some documents publish only bindings and leave the address to the client.
        for binding in bindings.values():
            if binding.name not in exposed:
                yield from self._port_operations(binding, None, None)

    def _port_operations(self, binding: _Binding, service: Element | None, port: Element | None) -> Iterator[Operation]:
        declared = _operations_by_name(binding.port_type) if binding.port_type is not None else {}
        for name, (node, *_) in _operations_by_name(binding.node).items():
            yield self._operation(binding, service, port, node, declared.get(name, []))

    def _bindings(self) -> Iterator[_Binding]:
        """SOAP bindings that use HTTP."""
        port_types = self._index("portType")
        for name, (document, node) in self._index("binding").items():
            port_type_name = self._qname(document, node, "type") or ""
            port_type_document, port_type = port_types.get(port_type_name, (document, None))
            for soap in SOAP_BINDINGS:
                protocol = node.find(f"{soap}binding")
                if protocol is not None and _uses_http(protocol.get("transport")):
                    yield _Binding(
                        name=name,
                        node=node,
                        document=document,
                        soap=soap,
                        style=protocol.get("style") or "document",
                        port_type_name=port_type_name,
                        port_type=port_type,
                        port_type_document=port_type_document,
                    )
                    break

    def _operation(
        self,
        binding: _Binding,
        service: Element | None,
        port: Element | None,
        node: Element,
        declarations: list[Element],
    ) -> Operation:
        declared = declarations[0] if declarations else None
        address = port.find(f"{binding.soap}address") if port is not None else None
        settings = node.find(f"{binding.soap}operation")
        return Operation(
            service=service.get("name") if service is not None else None,
            port=port.get("name") if port is not None else None,
            binding=local_name(binding.name),
            port_type=binding.port_type_name,
            name=node.get("name", ""),
            soap_version=SOAP_BINDINGS[binding.soap],
            address=_address(address) if address is not None else None,
            action=settings.get("soapAction", "") if settings is not None else "",
            style=(settings.get("style") if settings is not None else None) or binding.style,
            input=self._message(binding, declared.find(f"{WSDL}input"), node.find(f"{WSDL}input"))
            if declared is not None
            else _undeclared_message(binding),
            output=self._message(binding, declared.find(f"{WSDL}output"), node.find(f"{WSDL}output"))
            if declared is not None
            else None,
            faults=self._faults(binding, declared) if declared is not None else {},
            overloaded=len(declarations) > 1,
        )

    def _faults(self, binding: _Binding, declared: Element) -> dict[str, XsdElement | None]:
        faults = {}
        for fault in declared.iterfind(f"{WSDL}fault"):
            parts = self._parts(self._qname(binding.port_type_document, fault, "message"))
            faults[fault.get("name", "")] = parts[0].element if parts else None
        return faults


def _address(node: Element) -> str | None:
    location = node.get("location", "").strip()
    try:
        urlsplit(location)
    except ValueError:
        # Tools that publish a WSDL leave placeholders in it.
        return None
    return location or None


def _operations_by_name(parent: Element) -> dict[str, list[Element]]:
    """Operations of a port type or a binding; overloaded ones share a name."""
    operations: dict[str, list[Element]] = {}
    for node in parent.iterfind(f"{WSDL}operation"):
        operations.setdefault(node.get("name", ""), []).append(node)
    return operations


def _undeclared_message(binding: _Binding) -> Message:
    """Request of an operation that only the binding mentions."""
    reason = "is not declared" if binding.port_type is None else "does not declare it"
    missing = f"port type `{local_name(binding.port_type_name)}` {reason}"
    part = Part(name="", element=None, type=None, missing=missing)
    return Message(parts=[part], use="literal", namespace="", headers=[], has_attachments=False)


def request_message(operation: Operation) -> Message:
    """Request message of an operation; raises `UnsupportedMessage` if Schemathesis cannot send it."""
    if operation.overloaded:
        raise UnsupportedMessage("overloaded operation")
    message = operation.input
    if message is None:
        raise UnsupportedMessage("operation without an input message")
    form = (message.use, operation.style, operation.soap_version)
    if message.use != "literal" and form != ("encoded", "rpc", "1.1"):
        raise UnsupportedMessage(
            f'{operation.style}-style SOAP {operation.soap_version} message with `use="{message.use}"`'
        )
    if message.has_attachments:
        raise UnsupportedMessage("request with attachments")
    for part in message.parts:
        if part.missing is not None:
            raise UndeclaredMessage(part.missing)
    return message


def tested_operations(definitions: Definitions) -> list[Operation]:
    """Operations of the first SOAP port of each port type in a service, so none is tested once per SOAP version."""
    chosen: dict[tuple[str, str], str | None] = {}
    selected = []
    for operation in definitions.operations:
        key = (operation.owner, operation.port_type)
        if chosen.setdefault(key, operation.port) == operation.port:
            selected.append(operation)
    return selected
