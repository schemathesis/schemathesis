"""Counting the distinct behaviors of each API operation, separately for every source of evidence."""

from __future__ import annotations

import codecs
import json
import re
import threading
from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from xml.parsers import expat

from schemathesis.core.transport import is_success_status

if TYPE_CHECKING:
    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case

# Deeper values are not descended into.
MAX_DEPTH = 8
# Elements of a list share their structure, so the first few stand for the rest.
MAX_LIST_ITEMS = 8
# Names for bodies without a structure to read.
TEXT = "<text>"
VALUE = "<value>"
# Path segment for list elements.
ELEMENT = "[]"
# Tells an XML attribute from a child element with the same name.
ATTRIBUTE_PREFIX = "@"
# What an XML document may begin with.
XML_STARTS = (b"<", codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
# Enough of a failure message to tell two apart without a stack trace making every response unique.
TEXT_PREFIX_LENGTH = 120
# A message is read this far, so a long stack trace costs no more than a short one.
MAX_MESSAGE_BYTES = 1024

# A quote opens after a non-word character and closes before one, so `'text' or 'data'` is two spans
# and `'ab'cd'` is one.
QUOTED_TEXT = re.compile(r"(?<!\w)'.*?'(?!\w)|(?<!\w)\".*?\"(?!\w)")
HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
# A minus is a sign only where it does not join two words or numbers: `-1` but not `1-10`.
NUMBERS = re.compile(r"(?<!\w)-?\d+|\d+")
WHITESPACE = re.compile(r"\s+")

Path = tuple[str, ...]
# What a hook may report as a feature: values a report can write as JSON.
BehaviorFeature = str | int | float | bool | None | tuple["BehaviorFeature", ...]


@dataclass(slots=True)
class Exchange:
    """What one request and its response tell about the operation."""

    case: Case
    response: Response
    # Declared query parameters the request sent.
    query_parameters: frozenset[str]


@dataclass(slots=True, frozen=True)
class Source:
    """One kind of evidence. Sources are counted apart, so their numbers are never added together."""

    name: str
    # Features past this many per operation are ignored: a source that never stops finding new ones tells nothing.
    limit: int
    features: Callable[[Exchange], Iterable[Hashable]]


def _mask(text: str) -> str:
    """Replace what varies inside a message while its wording stays the same."""
    return NUMBERS.sub("N", HEX.sub("<hex>", QUOTED_TEXT.sub("<q>", text)))


def _paths(value: object, path: Path, depth: int) -> Iterator[Path]:
    if path:
        yield path
    if depth == MAX_DEPTH:
        return
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _paths(item, (*path, name), depth + 1)
    elif isinstance(value, list):
        for item in value[:MAX_LIST_ITEMS]:
            yield from _paths(item, (*path, ELEMENT), depth + 1)


def _refuse_declarations(name: str, system_id: str | None, public_id: str | None, has_declarations: int) -> None:
    # Entities and default attributes may expand to far more than the response holds.
    if has_declarations:
        raise ValueError("Declarations inside the document")


def _xml_paths(content: bytes) -> set[Path]:
    """Paths of elements and attributes, or nothing if the content is not XML that is safe to read."""
    paths: set[Path] = set()
    # Path of each open element with the number of its children by name.
    opened: list[tuple[Path, dict[str, int]]] = [((), {})]
    # Open elements that are not descended into.
    skipped = 0

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal skipped
        if skipped:
            skipped += 1
            return
        parent, children = opened[-1]
        # Whether HTML parses as XML depends on the page, so it always counts as text.
        if not parent and name.rpartition(" ")[2].lower() == "html":
            raise ValueError("HTML")
        seen = children.get(name, 0)
        if seen == MAX_LIST_ITEMS or len(parent) == MAX_DEPTH:
            skipped = 1
            return
        children[name] = seen + 1
        path = (*parent, name)
        paths.add(path)
        if len(path) < MAX_DEPTH:
            paths.update((*path, ATTRIBUTE_PREFIX + attribute) for attribute in attributes)
        opened.append((path, {}))

    def end(_: str) -> None:
        nonlocal skipped
        if skipped:
            skipped -= 1
        else:
            opened.pop()

    # Namespaces are resolved, as servers may generate a new prefix for every response.
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = _refuse_declarations
    try:
        parser.Parse(content, True)
    except (expat.ExpatError, LookupError, ValueError):
        # An unknown encoding is a `LookupError`.
        return set()
    return paths


def _status(exchange: Exchange) -> Iterator[Hashable]:
    yield exchange.response.status_code


def _structure(exchange: Exchange) -> Iterator[Hashable]:
    response = exchange.response
    if not response.content or not response.content.strip():
        return
    try:
        # Parsed apart from the response's own cache: checks read that cache through custom deserializers.
        payload = json.loads(response.content)
    except (ValueError, RecursionError):
        content = response.content.lstrip()
        paths = _xml_paths(content) if content.startswith(XML_STARTS) else ()
        for path in paths or ((TEXT,),):
            yield (response.status_code, path)
        return
    if isinstance(payload, (dict, list)):
        for path in _paths(payload, (), 0):
            yield (response.status_code, path)
    else:
        yield (response.status_code, (VALUE,))


def _failure(exchange: Exchange) -> Iterator[Hashable]:
    response = exchange.response
    if response.status_code >= 500 and response.content:
        # Masked before it is shortened, so masks do not shift the cut.
        text = _mask(WHITESPACE.sub(" ", response.content[:MAX_MESSAGE_BYTES].decode("utf-8", "replace")))
        message = text[:TEXT_PREFIX_LENGTH].strip()
        if message:
            yield (response.status_code, message)


def _parameters(exchange: Exchange) -> Iterator[Hashable]:
    # A refused request says nothing about which parameters the operation acts on.
    if is_success_status(exchange.response.status_code):
        yield exchange.query_parameters


SOURCES = (
    Source(name="status", limit=64, features=_status),
    Source(name="structure", limit=256, features=_structure),
    Source(name="failure", limit=32, features=_failure),
    Source(name="parameters", limit=16, features=_parameters),
)


class BehaviorSources:
    """Built-in sources and the ones hooks add."""

    __slots__ = ("all", "_lock")

    def __init__(self) -> None:
        # Replaced as a whole on each addition, so a reader never sees it change mid-iteration.
        self.all: tuple[Source, ...] = SOURCES
        self._lock = threading.Lock()

    def add(self, source: Source) -> None:
        """Add a source, replacing the one with the same name: a reused schema runs its setup hooks again."""
        with self._lock:
            self.all = (*(existing for existing in self.all if existing.name != source.name), source)


def is_writable(feature: object) -> bool:
    """Whether a feature can be written to a report as JSON."""
    if feature is None or isinstance(feature, (str, int, float)):
        return True
    return isinstance(feature, tuple) and all(map(is_writable, feature))


@dataclass(slots=True)
class _SeenFeature:
    # Responses containing the feature.
    count: int
    # Number of the response that first contained it, starting from 1.
    first: int


@dataclass(slots=True)
class SourceCounts:
    """Raw counts of one source for one operation."""

    # Distinct features.
    distinct: int
    # Features contained in exactly one response, and in exactly two.
    singletons: int
    doubletons: int
    # Responses containing at least one singleton.
    discovering: int
    # Number of the response that first contained each feature, in ascending order.
    discoveries: list[int]


@dataclass(slots=True)
class BehaviorCounts:
    """Raw counts for one operation."""

    responses: int
    # Sources that found nothing are left out.
    sources: dict[str, SourceCounts]


@dataclass(slots=True)
class OperationBehaviors:
    """Distinct features of the responses of one operation, by source."""

    responses: int = 0
    # Number of the response that last contained a feature not seen before.
    last_discovery: int = 0
    # Number of the last response before the operation's current turn in the phase.
    turn_start: int = 0
    _features: dict[str, dict[Hashable, _SeenFeature]] = field(default_factory=dict)

    def record(self, found: dict[Source, set[Hashable]]) -> None:
        self.responses += 1
        for source, features in found.items():
            self.add(source.name, features, limit=source.limit)

    def add(self, source: str, features: Iterable[Hashable], *, limit: int) -> None:
        """Count the features one source found in the latest response."""
        seen_by_source = self._features.get(source)
        for feature in set(features):
            if seen_by_source is None:
                seen_by_source = self._features[source] = {}
            seen = seen_by_source.get(feature)
            if seen is not None:
                seen.count += 1
            elif len(seen_by_source) < limit:
                seen_by_source[feature] = _SeenFeature(count=1, first=self.responses)
                self.last_discovery = self.responses

    def counts(self) -> BehaviorCounts:
        sources = {}
        for name, features in self._features.items():
            singletons = doubletons = 0
            discovering = set()
            for seen in features.values():
                if seen.count == 1:
                    singletons += 1
                    discovering.add(seen.first)
                elif seen.count == 2:
                    doubletons += 1
            sources[name] = SourceCounts(
                distinct=len(features),
                singletons=singletons,
                doubletons=doubletons,
                discovering=len(discovering),
                discoveries=sorted(seen.first for seen in features.values()),
            )
        return BehaviorCounts(responses=self.responses, sources=sources)


@dataclass(slots=True)
class BehaviorStore:
    """Behaviors of every operation that received a response."""

    sources: BehaviorSources = field(default_factory=BehaviorSources)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _by_operation: dict[str, OperationBehaviors] = field(default_factory=dict)

    def record(self, *, operation_label: str, exchange: Exchange) -> None:
        # Sources run outside the lock, so a slow one does not hold up other workers.
        found = {source: set(source.features(exchange)) for source in self.sources.all}
        with self._lock:
            self._by_operation.setdefault(operation_label, OperationBehaviors()).record(found)

    def start_turn(self, operation_label: str) -> None:
        """Count repeating responses afresh: a later turn may send values learned since the last one."""
        with self._lock:
            behaviors = self._by_operation.get(operation_label)
            if behaviors is not None:
                behaviors.turn_start = behaviors.responses

    def repeating(self, operation_label: str) -> int:
        """Responses in the operation's current turn since one last showed a new feature."""
        with self._lock:
            behaviors = self._by_operation.get(operation_label)
            if behaviors is None:
                return 0
            return behaviors.responses - max(behaviors.last_discovery, behaviors.turn_start)

    def distinct(self, operation_label: str) -> int:
        """Distinct features of one operation over all sources."""
        with self._lock:
            behaviors = self._by_operation.get(operation_label)
            return 0 if behaviors is None else sum(len(features) for features in behaviors._features.values())

    def was_accepted(self, operation_label: str) -> bool:
        """Whether the operation has responded with a 2xx."""
        with self._lock:
            behaviors = self._by_operation.get(operation_label)
            return behaviors is not None and any(
                isinstance(status, int) and is_success_status(status)
                for status in behaviors._features.get("status", ())
            )

    def counts(self) -> dict[str, BehaviorCounts]:
        with self._lock:
            return {label: behaviors.counts() for label, behaviors in sorted(self._by_operation.items())}
