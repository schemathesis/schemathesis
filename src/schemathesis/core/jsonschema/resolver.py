from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, TextIO, cast
from urllib.parse import quote, urldefrag, urljoin, urlsplit, urlunsplit
from urllib.request import urlopen

import jsonschema_rs

from schemathesis.core.deserialization import deserialize_yaml
from schemathesis.core.errors import (
    RefResolutionError,
    RemoteDocumentError,
    get_request_error_message,
    unresolvable_reference,
)
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, iter_objects
from schemathesis.core.transforms import UNRESOLVABLE, resolve_pointer
from schemathesis.core.transport import DEFAULT_RESPONSE_TIMEOUT, is_success_status

IN_MEMORY_BASE_URI = "urn:schemathesis:root"
_FRAGMENT_MISS = object()


def _find_anchor(root_schema: object, anchor: str) -> object:
    return next((node for node in iter_objects(root_schema) if node.get("$anchor") == anchor), UNRESOLVABLE)


class Resolver:
    """Wraps `jsonschema_rs.Resolver` with a bound schema and per-instance fragment cache.

    The bound schema lets us walk local fragments directly instead of going through
    `Registry.lookup()`, which deep-clones the result every call. The cache is per
    instance so multiple in-memory resolvers don't share or invalidate each other's
    walk results.
    """

    __slots__ = ("base_uri", "inner", "schema", "fragment_cache", "_ids", "document_resolver", "is_remote")

    def __init__(
        self,
        inner: jsonschema_rs.Resolver,
        schema: JsonSchema,
        *,
        base_uri: str | None = None,
        document_resolver: Resolver | None = None,
        is_remote: bool = False,
    ) -> None:
        self.inner = inner
        self.schema = schema
        # Frozen on the wrapper so hot-path callers don't pay a property+attribute hop.
        self.base_uri: str = inner.base_uri if base_uri is None else base_uri
        self.fragment_cache: dict[str, Any] = {}
        self._ids: dict[str, JsonSchema] | None = None
        # The document around `schema` when `schema` declares its own URI; it resolves what `schema` does not hold.
        self.document_resolver = document_resolver
        # Whether the document came over HTTP. A document can set its base URI to anything via `$self` or `$id`.
        self.is_remote = is_remote

    def enter(self, schema: JsonSchemaObject) -> Resolver:
        """The resolver for references inside `schema`, whose fragments point into it once it declares its own URI."""
        for keyword in ("$id", "id"):
            value = schema.get(keyword)
            if isinstance(value, str) and _is_schema_name(keyword, value):
                if schema is self.schema:
                    return self
                base_uri = urldefrag(resolve_reference_uri(self.base_uri, value))[0]
                return Resolver(
                    self.inner,
                    schema,
                    base_uri=base_uri,
                    document_resolver=self.document_resolver or self,
                    is_remote=self.is_remote,
                )
        return self

    @property
    def ids(self) -> dict[str, JsonSchema]:
        """Names the document gives itself and its subschemas, so a reference to one stays in-document."""
        if self._ids is None:
            self._ids = collect_ids(self.schema, self.base_uri)
        return self._ids

    def resolve_local_fragment(self, fragment: str) -> Any:
        """Walk the bound schema to `fragment`. Returns `UNRESOLVABLE` if the walk fails."""
        cache = self.fragment_cache
        cached = cache.get(fragment, _FRAGMENT_MISS)
        if cached is not _FRAGMENT_MISS:
            return cached
        # `#` and `#/` both reference the document root in common OpenAPI usage, even though
        # strictly RFC 6901 says `/` is `schema[""]`. Real-world multi-file YAML schemas
        # rely on the lenient interpretation.
        if not fragment or fragment == "/":
            value: Any = self.schema
        elif not fragment.startswith("/"):
            value = _find_anchor(self.schema, fragment)
            if value is UNRESOLVABLE:
                # Tolerate refs like `#components/parameters/X` (no leading `/`) that schemas
                # in the wild produce.
                value = resolve_pointer(self.schema, f"/{fragment}")
        else:
            value = resolve_pointer(self.schema, fragment)
        cache[fragment] = value
        return value


# RFC 3986 §3.3 path characters plus `%` so already percent-encoded sequences pass through.
_SAFE_URI_PATH_CHARS = "/:@!$&'()*+,;=%-._~"


def _quote_unsafe_uri_path(uri: str) -> str:
    """Percent-encode reserved characters in a URI's path component.

    `urljoin` does not percent-encode, so a relative `$ref` like
    `./paths/{id}/op.yaml` produces a URI with raw `{`/`}` that
    `jsonschema_rs.Registry` rejects as an invalid URI reference.
    """
    parts = urlsplit(uri)
    quoted_path = quote(parts.path, safe=_SAFE_URI_PATH_CHARS)
    if quoted_path == parts.path:
        return uri
    return urlunsplit(parts._replace(path=quoted_path))


def _normalize_location(location: str) -> str:
    """Convert a plain filesystem path to a `file://` URI so relative refs resolve via urljoin.

    Without this, `jsonschema_rs.Registry` rewrites plain paths to `json-schema:///...`,
    a scheme that `urljoin` does not treat as relative-aware.
    """
    if "://" in location or location.startswith("urn:"):
        return _quote_unsafe_uri_path(location)
    return Path(os.path.abspath(location)).as_uri()


def _parse_document(content: bytes | TextIO | BinaryIO, location: str) -> Any:
    import yaml

    try:
        data = content if isinstance(content, bytes) else content.read()
        # YAML refuses some valid JSON, e.g. an emoji written as two escapes.
        # Deep nesting exceeds the recursion limit of the JSON parser on some Python versions.
        with suppress(ValueError, RecursionError):
            return json.loads(data)
        return deserialize_yaml(data)
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        # The parser calls the document "<byte string>" or similar, and splits the message into several lines
        problem = " ".join(re.sub(r'in "[^"]*", (?=line|position)', "at ", str(exc)).split())
        raise RemoteDocumentError(f"Failed to parse {location} ({problem})") from exc


def load_file_impl(location: str, opener: Callable) -> dict[str, Any]:
    """Load a schema from the given file."""
    try:
        fd = opener(location)
    except ValueError as exc:
        # A reference is arbitrary text, and text with a null byte in it names no file.
        raise OSError(str(exc)) from exc
    with fd:
        return _parse_document(fd, location)


@lru_cache
def load_file(location: str) -> dict[str, Any]:
    """Load a schema from the given file."""
    return load_file_impl(location, open)


@lru_cache
def load_file_uri(location: str) -> dict[str, Any]:
    """Load a schema from the given file URI."""
    return load_file_impl(location, urlopen)


_HTML_MARKERS = (b"<!doctype", b"<html", b"<head", b"<body")


def _looks_like_html(content_type: str | None, body: bytes) -> bool:
    if content_type and "html" in content_type.lower():
        return True
    head = body.lstrip()[:64].lower()
    return any(head.startswith(marker) for marker in _HTML_MARKERS)


# A broken document fails the same way for every reference into it, so loading it again only waits again.
_REMOTE_FAILURES: dict[str, Exception] = {}


@lru_cache
def _load_remote_uri(uri: str) -> Any:
    """Load the resource and parse it as YAML / JSON."""
    import requests

    try:
        response = requests.get(uri, timeout=DEFAULT_RESPONSE_TIMEOUT)
    except requests.RequestException as exc:
        raise RemoteDocumentError(f"Failed to fetch {uri} ({get_request_error_message(exc)})") from exc
    content_type = response.headers.get("Content-Type", "")
    body = response.content or b""

    def _suffix() -> str:
        return f"(HTTP {response.status_code}, Content-Type={content_type}, size={len(body)})"

    if not is_success_status(response.status_code):
        raise RemoteDocumentError(f"Failed to fetch {uri} {_suffix()}")

    if _looks_like_html(content_type, body):
        raise RemoteDocumentError(f"Expected YAML/JSON, got HTML from {uri} {_suffix()}")

    document = _parse_document(response.content, uri)

    if not isinstance(document, (dict, list)):
        raise RemoteDocumentError(
            f"Remote document at {uri} is parsed as {type(document).__name__}, but an object/array is expected "
            f"{_suffix()}"
        )

    return document


def is_remote_uri(uri: str) -> bool:
    return uri.lower().startswith(("http://", "https://"))


def retrieve(uri: str) -> Any:
    failure = _REMOTE_FAILURES.get(uri)
    if failure is not None:
        # Drop the previous traceback so repeated failures do not keep growing it
        raise failure.with_traceback(None)
    try:
        if uri.startswith("file://"):
            return load_file_uri(uri)
        if is_remote_uri(uri):
            return _load_remote_uri(uri)
        return load_file(uri)
    except OSError:
        # A missing file may appear later, and looking for it again costs nothing
        raise
    except Exception as exc:
        _REMOTE_FAILURES[uri] = exc
        raise


def retrieve_for_remote(uri: str) -> Any:
    """Load a document on behalf of one that came over HTTP, whose author must not choose local files to read."""
    if not is_remote_uri(uri):
        raise RemoteDocumentError("Schemas loaded over HTTP can not reference local files")
    return retrieve(uri)


def build_registry(
    root_schema: dict[str, Any],
    *,
    location: str | None = None,
    draft: int | None = None,
    is_remote: bool = False,
) -> jsonschema_rs.Registry:
    retriever = retrieve_for_remote if is_remote else retrieve
    base_uri = _normalize_location(location) if location else IN_MEMORY_BASE_URI
    try:
        return jsonschema_rs.Registry([(base_uri, root_schema)], draft=draft, retriever=retriever)
    except ValueError:
        # Schema content can fail registry construction in ways we want to defer:
        # YAML can parse bare `on:`/`off:` as bool keys, and a single broken external
        # `$ref` (e.g. `./other.json#/...` from an in-memory schema) trips eager ref
        # resolution. Registering an empty schema lets loading succeed; local fragment
        # lookups go through the resolver's bound schema, and unresolvable refs surface
        # per-operation.
        return jsonschema_rs.Registry([(base_uri, {})], draft=draft, retriever=retriever)


def _is_schema_name(keyword: str, value: str) -> bool:
    """Whether a string under `$id` / `id` is the name of the schema holding it."""
    # A relative `id` is far more often an ordinary field of example data than a schema name, so only an absolute
    # one names a schema.
    return keyword == "$id" or "://" in value or value.startswith("urn:")


# The same names repeat: a document is scanned for them once per reference into it.
@lru_cache(maxsize=4096)
def _name_key(uri: str) -> str:
    """Name without dot segments, so `./a`, `x/../a` and `../a` all match `a` in a document without a location."""
    # References keep their dot segments, so a file outside the document still loads from where they point.
    return urljoin(".", uri)


def collect_ids(root_schema: Any, base_uri: str) -> dict[str, JsonSchema]:
    """Map every name the document gives itself, resolved against the enclosing base URI, to the node that holds it."""
    ids: dict[str, JsonSchema] = {}
    base = base_uri
    # Below the subschemas of a named node sits the base URI to restore once they are all visited.
    stack: list[Any] = [root_schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for keyword in ("$id", "id"):
                value = node.get(keyword)
                # A non-string sits under a property named `$id`/`id`, not under the keyword.
                if isinstance(value, str) and _is_schema_name(keyword, value):
                    stack.append(base)
                    base = urldefrag(resolve_reference_uri(base, value))[0]
                    ids.setdefault(_name_key(base), node)
            stack.extend(value for value in node.values() if isinstance(value, (dict, list)))
        elif isinstance(node, list):
            stack.extend(value for value in node if isinstance(value, (dict, list)))
        else:
            base = node
    return ids


def make_root_resolver(
    root_schema: dict[str, Any],
    *,
    location: str | None = None,
    draft: int | None = None,
    is_remote: bool = False,
) -> Resolver:
    registry = build_registry(root_schema, location=location, draft=draft, is_remote=is_remote)
    base_uri = _normalize_location(location) if location else IN_MEMORY_BASE_URI
    return Resolver(registry.resolver(base_uri), root_schema, is_remote=is_remote)


@lru_cache(maxsize=4096)
def _resolve_reference_uri_with_document(base_uri: str, reference: str) -> tuple[str, str]:
    """Like `resolve_reference_uri`, but also returns the base document URI (without fragment).

    Cached because the bundler resolves the same `(base_uri, reference)` pair on every
    duplicate `$ref`.
    """
    document_uri = urldefrag(base_uri)[0]

    if not reference.strip():
        return base_uri, document_uri

    if reference.startswith("#"):
        return f"{document_uri}{reference}", document_uri

    if reference.startswith(("http://", "https://", "file://", "urn:")):
        return reference, document_uri

    if reference.startswith("//"):
        # A protocol-relative reference inherits the scheme of the document holding it; a document
        # loaded from disk or memory has none to give, so default to `https`.
        scheme = urlsplit(document_uri).scheme
        if scheme not in ("http", "https"):
            scheme = "https"
        return f"{scheme}:{reference}", document_uri

    # A relative `$id` in a document without a location leaves a relative path as the base, and it anchors relative
    # references like any other path. A URN has no path to anchor them, so `urljoin` returns them as written.
    return urljoin(document_uri, reference), document_uri


def resolve_reference_uri(base_uri: str, reference: str) -> str:
    return _resolve_reference_uri_with_document(base_uri, reference)[0]


def resolve_reference(resolver: Resolver, reference: str) -> tuple[Resolver, Any]:
    return resolve_reference_with_uri(resolver, reference)[1:]


def _resolve_document_fragment(target_resolver: Resolver, fragment: str, target_uri: str) -> tuple[str, Resolver, Any]:
    """Resolve a fragment inside an external document, reporting the full target URI on failure."""
    try:
        return resolve_reference_with_uri(target_resolver, f"#{fragment}")
    except RefResolutionError as exc:
        # A bare `#/fragment` note reads like a broken reference in the main schema; attribute
        # it to the document that actually missed the key.
        exc.__notes__ = [target_uri]
        raise


def resolve_reference_with_uri(resolver: Resolver, reference: object) -> tuple[str, Resolver, Any]:
    """Resolve a `$ref` and return `(target_uri, target_resolver, target_value)`.

    The bundler needs the absolute target URI for cycle and visited-set bookkeeping
    in addition to the resolved value, so both are returned together.
    """
    if not isinstance(reference, str):
        error = RefResolutionError(f"`$ref` must be a string, got {reference!r}")
        error.add_note(str(reference))
        raise error
    document_resolver = resolver.document_resolver
    if document_resolver is not None:
        if reference.startswith("#"):
            value = resolver.resolve_local_fragment(reference[1:])
            if value is not UNRESOLVABLE:
                return f"{resolver.base_uri}{reference}", resolver, value
        else:
            target_uri = resolve_reference_uri(resolver.base_uri, reference)
            # Names the document gives its schemas resolve against the `$id`, as JSON Schema specifies.
            if _name_key(target_uri.partition("#")[0]) in document_resolver.ids:
                reference = target_uri
        # Documents in the wild point at their components and files relative to the document, not to the `$id`.
        return resolve_reference_with_uri(document_resolver, reference)
    try:
        resolved_uri, current_document_uri = _resolve_reference_uri_with_document(resolver.base_uri, reference)
        document_uri, _, fragment = resolved_uri.partition("#")

        if document_uri and document_uri != current_document_uri:
            # A document that declares its own URI contains its own target; fetching it would look for
            # a copy that may not exist, or may differ from the loaded one.
            named = resolver.ids.get(_name_key(document_uri))
            if named is not None:
                named_resolver = Resolver(
                    resolver.inner,
                    named,
                    base_uri=document_uri,
                    document_resolver=resolver,
                    is_remote=resolver.is_remote,
                )
                if fragment:
                    return _resolve_document_fragment(named_resolver, fragment, resolved_uri)
                return resolved_uri, named_resolver, named
            document = retrieve_for_remote(document_uri) if resolver.is_remote else retrieve(document_uri)
            external_resolver = make_root_resolver(
                document, location=document_uri, is_remote=resolver.is_remote or is_remote_uri(document_uri)
            )
            if fragment:
                return _resolve_document_fragment(external_resolver, fragment, resolved_uri)
            return resolved_uri, external_resolver, document

        # Local fragment: walk the bound schema directly. `Registry.lookup()` deep-clones
        # the result on every call; walking the original returns a reference and is faster.
        value = resolver.resolve_local_fragment(fragment)
        if value is not UNRESOLVABLE:
            return resolved_uri, resolver, value

        resolved = resolver.inner.lookup(reference)
    except (jsonschema_rs.ReferencingError, OSError, RemoteDocumentError) as exc:
        error = RefResolutionError(str(exc))
        error.add_note(reference)
        raise error from exc
    # Bind `resolved.contents` so subsequent local-fragment walks resolve in the right document.
    # A reference may point at any JSON value, not only a schema.
    target_resolver = Resolver(resolved.resolver, cast(JsonSchema, resolved.contents), is_remote=resolver.is_remote)
    return resolved_uri, target_resolver, resolved.contents


NOT_IN_CYCLE = sys.maxsize


def find_unresolvable_reference(schema: JsonSchema, resolver: Resolver, memo: dict[str, str | None]) -> str | None:
    """The first reference under `schema` the resolver cannot follow, as written in the schema.

    `memo` holds the verdict for every reference target already walked, so a component shared by
    many schemas in the same document is inspected once instead of once per referring schema.
    """
    # Targets of one strongly connected group of references share one verdict, known only once the walk leaves
    # the group's first target. Until then they wait here, keyed by their position on the stack.
    pending: dict[str, int] = {}
    stack: list[str] = []
    # The earliest pending target the current target's walk ran into.
    earliest = NOT_IN_CYCLE

    def walk(node: JsonValue, current_resolver: Resolver) -> str | None:
        nonlocal earliest
        if isinstance(node, dict):
            if "$id" in node or "id" in node:
                current_resolver = current_resolver.enter(node)
            reference = node.get("$ref")
            # An empty reference points at the current scope, which always resolves.
            if isinstance(reference, str) and reference.strip():
                try:
                    uri, target_resolver, target = resolve_reference_with_uri(current_resolver, reference)
                except RefResolutionError as exc:
                    return unresolvable_reference(exc)
                if uri in memo:
                    if memo[uri] is not None:
                        return memo[uri]
                elif uri in pending:
                    earliest = min(earliest, pending[uri])
                else:
                    order = len(stack)
                    pending[uri] = order
                    stack.append(uri)
                    outer_earliest = earliest
                    earliest = NOT_IN_CYCLE
                    found = walk(target, target_resolver)
                    if found is not None:
                        memo[uri] = found
                        return found
                    if earliest >= order:
                        while True:
                            member = stack.pop()
                            del pending[member]
                            memo[member] = None
                            if member == uri:
                                break
                        earliest = outer_earliest
                    else:
                        earliest = min(outer_earliest, earliest)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    found = walk(value, current_resolver)
                    if found is not None:
                        return found
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    found = walk(item, current_resolver)
                    if found is not None:
                        return found
        return None

    return walk(schema, resolver)
