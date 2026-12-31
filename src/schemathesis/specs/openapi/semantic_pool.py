"""Pool of 2xx response values keyed by `(type, format)`, pattern and name, feeding same-shaped slots elsewhere."""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from schemathesis.core.jsonschema import get_types, iter_branches, resolve_ref_in_bundle_of
from schemathesis.core.jsonschema.types import JsonSchemaObject
from schemathesis.core.transforms import in_content_order
from schemathesis.specs.openapi.formats import HEADER_FORMAT
from schemathesis.specs.openapi.headers import KNOWN_HEADER_FORMATS
from schemathesis.specs.openapi.stateful.dependencies.naming import normalize_for_matching, to_singular

# Formats Schemathesis injects for headers: consumer slots with them are dropped, ingested values count as unformatted.
_INTERNAL_FORMATS: frozenset[str] = frozenset({HEADER_FORMAT, *KNOWN_HEADER_FORMATS.values()})

MAX_VALUES_PER_KEY = 100

# Share of bodies that take any values seen in responses; the rest keep the generated values.
SEMANTIC_OVERLAY_BODY_PROBABILITY = 0.9
# Per-leaf substitution probability within such a body; high enough that bodies needing several values get them all.
SEMANTIC_OVERLAY_PROBABILITY = 0.78

# Pool-eligible `(type, format)` pairs; identity formats (`uuid`, tokens) stay out so ids never cross resources.
ALLOWED_FORMATS: dict[str, frozenset[str]] = {
    "string": frozenset(
        {
            "email",
            "uri",
            "url",
            "hostname",
            "ipv4",
            "ipv6",
            "date",
            "date-time",
            "time",
            "duration",
            "phone",
            "color",
            "currency",
        }
    ),
    "integer": frozenset({"int32", "int64"}),
}


PoolValue = str | int | float


class SemanticCandidate(NamedTuple):
    value: PoolValue
    source_operation: str


@dataclass(slots=True)
class BoundedValues:
    """Ordered set of values with their source operation, capped at `max_size`; a value keeps its first source."""

    max_size: int = MAX_VALUES_PER_KEY
    _values: dict[PoolValue, str] = field(default_factory=dict)

    def add(self, value: PoolValue, source_operation: str) -> None:
        if value in self._values:
            return
        self._values[value] = source_operation
        if len(self._values) > self.max_size:
            del self._values[next(iter(self._values))]

    def values(self) -> tuple[PoolValue, ...]:
        return tuple(self._values)

    def entries(self) -> tuple[SemanticCandidate, ...]:
        return tuple(SemanticCandidate(value, op) for value, op in self._values.items())

    def __len__(self) -> int:
        return len(self._values)


@dataclass(slots=True)
class SemanticValueIndex:
    """Three-tier index of typed values collected from 2xx responses; lookup tries format, pattern, then name."""

    by_format: dict[tuple[str, str], BoundedValues] = field(default_factory=dict)
    by_pattern: dict[tuple[str, str], BoundedValues] = field(default_factory=dict)
    by_name: dict[tuple[str, str], BoundedValues] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _tiers(
        self, format_token: str | None, pattern_hash: str | None, normalized_name: str | None
    ) -> tuple[tuple[dict[tuple[str, str], BoundedValues], str | None], ...]:
        return (self.by_format, format_token), (self.by_pattern, pattern_hash), (self.by_name, normalized_name or None)

    def add(
        self,
        *,
        type_token: str,
        format_token: str | None,
        pattern_hash: str | None,
        normalized_name: str | None,
        value: PoolValue,
        source_operation: str,
    ) -> None:
        with self._lock:
            for index, key in self._tiers(format_token, pattern_hash, normalized_name):
                if key is not None:
                    index.setdefault((type_token, key), BoundedValues()).add(value, source_operation)
                    return

    def lookup(
        self,
        *,
        type_token: str,
        format_token: str | None,
        pattern_hash: str | None,
        normalized_name: str | None,
        name_only: bool = False,
    ) -> tuple[SemanticCandidate, ...]:
        # Stops name and pattern fallbacks from returning identity values, e.g. a UUID pooled without `format`.
        if format_token is not None and not is_pool_eligible(type_token=type_token, format_token=format_token):
            return ()
        with self._lock:
            tiers = self._tiers(format_token, pattern_hash, normalized_name)
            for index, key in tiers[-1:] if name_only else tiers:
                if key is not None and (bucket := index.get((type_token, key))):
                    return bucket.entries()
            return ()


@dataclass(frozen=True, slots=True)
class LeafDescriptor:
    """Lookup keys, body path, and slot schema for one substitutable leaf; the schema gates candidates."""

    path: tuple[str, ...]
    type: str
    format: str | None
    pattern_hash: str | None
    normalized_name: str
    schema: JsonSchemaObject = field(default_factory=dict)


def pattern_hash(regex: str) -> str:
    return hashlib.sha256(regex.encode("utf-8")).hexdigest()[:16]


def is_pool_eligible(*, type_token: str, format_token: str | None) -> bool:
    if format_token is None:
        return True
    allowed = ALLOWED_FORMATS.get(type_token)
    return allowed is not None and format_token in allowed


def _is_numeric_bounded(schema: JsonSchemaObject) -> bool:
    # Unbounded numerics are kept out of the pool: their domain (user ID vs counter, etc.) can't be told apart.
    return any(key in schema for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"))


DEFAULT_MAX_DEPTH = 8
DEFAULT_MAX_NODES = 10_000
# Items sampled per array: enough for value diversity without one long list draining the walk budget.
MAX_ARRAY_ITEMS = 10


# Order matters: more-specific patterns first so a date-time string is not classified as a date.
_SHAPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("uuid", re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)),
    ("date-time", re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")),
    ("date", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("email", re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")),
    ("ipv4", re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")),
    ("ipv6", re.compile(r"^[0-9a-fA-F:]+$")),
    ("uri", re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)),
)


def _infer_string_format(value: str) -> str | None:
    for fmt, pattern in _SHAPE_PATTERNS:
        if pattern.match(value):
            return fmt
    return None


class IngestionLeaf(NamedTuple):
    type_token: str
    format_token: str | None
    pattern_hash: str | None
    normalized_name: str | None
    value: PoolValue


def resolve_combinator(schema: JsonSchemaObject, root: JsonSchemaObject) -> JsonSchemaObject:
    """Merge ``allOf`` branches; for ``oneOf``/``anyOf``, pick the first branch with declared ``properties``."""
    parts = list(_iter_merged_parts(schema, root, frozenset(), set()))
    if len(parts) == 1:
        return parts[0]
    merged: JsonSchemaObject = {}
    merged_properties: dict[str, Any] = {}
    for part in reversed(parts):
        for key, value in part.items():
            if key == "properties" and isinstance(value, dict):
                merged_properties.update(value)
            else:
                merged[key] = value
    if merged_properties:
        merged["properties"] = merged_properties
    return merged


def _iter_merged_parts(
    schema: JsonSchemaObject, root: JsonSchemaObject, ancestors: frozenset[str], visited: set[str]
) -> Iterator[JsonSchemaObject]:
    """Schemas that make up `schema`, starting from the one whose keywords win; each reference is followed once."""
    if "allOf" in schema:
        # Keywords next to `allOf` win over the ones in its branches, and later branches over earlier ones.
        yield {key: value for key, value in schema.items() if key != "allOf"}
        branches = [branch for branch in reversed(schema["allOf"]) if isinstance(branch, dict)]
    else:
        branch = _pick_alternative(schema, root, ancestors)
        if branch is None:
            yield schema
            return
        branches = [branch]
    for branch in branches:
        reference = branch.get("$ref")
        inner = ancestors
        if isinstance(reference, str):
            if reference in visited:
                # Only the keywords next to the reference are new.
                branch = {key: value for key, value in branch.items() if key != "$ref"}
                if not branch:
                    continue
            visited.add(reference)
            inner = ancestors | {reference}
        yield from _iter_merged_parts(resolve_ref_in_bundle_of(branch, root), root, inner, visited)


def _pick_alternative(
    schema: JsonSchemaObject, root: JsonSchemaObject, ancestors: frozenset[str]
) -> JsonSchemaObject | None:
    for combinator in ("oneOf", "anyOf"):
        branches = [
            branch
            for branch in iter_branches(schema, (combinator,))
            if isinstance(branch, dict) and branch.get("$ref") not in ancestors
        ]
        for branch in branches:
            if isinstance(resolve_ref_in_bundle_of(branch, root).get("properties"), dict):
                return branch
        if branches:
            return branches[0]
    return None


def _first_non_null_type(schema: JsonSchemaObject) -> str | None:
    # `None` covers a missing or malformed `type`; `get_types` accepts only a string or a list.
    if not isinstance(schema.get("type"), (str, list)):
        return None
    return next((t for t in get_types(schema) if t != "null"), None)


def _is_primitive_value(value: object, type_token: str) -> bool:
    # `isinstance(True, int)` is True, so filter bools out before numeric checks.
    if isinstance(value, bool):
        return False
    if type_token == "string":
        return isinstance(value, str)
    if type_token == "integer":
        return isinstance(value, int)
    # Caller restricts `type_token` to one of "string", "integer", "number".
    return isinstance(value, (int, float))


def _reusable_shape(schema: JsonSchemaObject, type_token: str) -> tuple[str | None, str | None] | None:
    """`format` and hashed `pattern` that values of a primitive share, or `None` when operations cannot share them."""
    if type_token in ("integer", "number") and not _is_numeric_bounded(schema):
        return None
    # Values of `const` and `enum`, such as a `type` discriminator, name no resource and fit no other schema.
    if "const" in schema or "enum" in schema:
        return None
    format_token = schema.get("format")
    pattern = schema.get("pattern")
    return (
        format_token if isinstance(format_token, str) else None,
        pattern_hash(pattern) if isinstance(pattern, str) and pattern else None,
    )


@dataclass(slots=True)
class _Walk:
    """State shared by every node of one walk."""

    root: JsonSchemaObject
    max_depth: int
    nodes_left: int
    excluded: frozenset[str] = frozenset()


def iter_ingestion_leaves(
    schema: JsonSchemaObject | None,
    body: object,
    *,
    excluded_names: frozenset[str] = frozenset(),
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> Iterator[IngestionLeaf]:
    """Yield pool-eligible leaves of a 2xx body; without `schema`, only strings classify, by shape.

    Properties named in `excluded_names` (path parameters) are skipped so identifiers do not cross resources.
    """
    walk = _Walk(schema or {}, max_depth, max_nodes, excluded_names)
    yield from _walk_ingestion(walk, schema, body, None, 0)


def _walk_ingestion(
    walk: _Walk, schema: JsonSchemaObject | None, body: object, name: str | None, depth: int
) -> Iterator[IngestionLeaf]:
    if depth > walk.max_depth or walk.nodes_left <= 0:
        return
    walk.nodes_left -= 1
    if body is None:
        return
    if isinstance(schema, dict):
        schema = resolve_ref_in_bundle_of(schema, walk.root)
        schema = resolve_combinator(schema, walk.root)
        type_token = _first_non_null_type(schema)
        if type_token == "object" or (type_token is None and isinstance(body, dict)):
            properties = schema.get("properties")
            if not isinstance(properties, dict) or not isinstance(body, dict):
                return
            for property_name, property_schema in properties.items():
                if not isinstance(property_name, str) or normalize_for_matching(property_name) in walk.excluded:
                    continue
                if property_name not in body:
                    continue
                nested = property_schema if isinstance(property_schema, dict) else None
                yield from _walk_ingestion(walk, nested, body[property_name], property_name, depth + 1)
            return
        if type_token == "array" or (type_token is None and isinstance(body, list)):
            items = schema.get("items")
            if not isinstance(items, dict) or not isinstance(body, list):
                return
            items = resolve_combinator(resolve_ref_in_bundle_of(items, walk.root), walk.root)
            if _first_non_null_type(items) == "object" or "properties" in items:
                element_name = name
            elif name is not None:
                # A list of scalars is named for its collection; consumers write it in the singular.
                element_name = to_singular(name)
            else:
                return
            for element in in_content_order(body)[:MAX_ARRAY_ITEMS]:
                yield from _walk_ingestion(walk, items, element, element_name, depth + 1)
            return
        if type_token in ("string", "integer", "number"):
            if name is None or not _is_primitive_value(body, type_token):
                return
            shape = _reusable_shape(schema, type_token)
            if shape is None:
                return
            format_token, pattern_key = shape
            if format_token in _INTERNAL_FORMATS:
                format_token = None
            if format_token is not None and not is_pool_eligible(type_token=type_token, format_token=format_token):
                return
            normalized = normalize_for_matching(name) if name else None
            # mypy cannot see the primitive check above narrowing `body`.
            yield IngestionLeaf(type_token, format_token, pattern_key, normalized, body)  # type: ignore[arg-type]
            return
        return
    yield from _walk_ingestion_schemaless(walk, body, name, depth)


def _walk_ingestion_schemaless(walk: _Walk, body: object, name: str | None, depth: int) -> Iterator[IngestionLeaf]:
    if depth > walk.max_depth or walk.nodes_left <= 0:
        return
    if isinstance(body, dict):
        for key, value in body.items():
            if not isinstance(key, str) or normalize_for_matching(key) in walk.excluded:
                continue
            walk.nodes_left -= 1
            if walk.nodes_left < 0:
                return
            yield from _walk_ingestion_schemaless(walk, value, key, depth + 1)
        return
    if isinstance(body, list):
        # Items are unnamed, so a list of scalars borrows its collection's name in the singular.
        element_name = to_singular(name) if name is not None else None
        for element in in_content_order(body)[:MAX_ARRAY_ITEMS]:
            walk.nodes_left -= 1
            if walk.nodes_left < 0:
                return
            yield from _walk_ingestion_schemaless(walk, element, element_name, depth + 1)
        return
    if name is None:
        return
    if not isinstance(body, str):
        return
    inferred = _infer_string_format(body)
    if inferred is not None:
        if not is_pool_eligible(type_token="string", format_token=inferred):
            return
        yield IngestionLeaf("string", inferred, None, normalize_for_matching(name), body)
        return
    yield IngestionLeaf("string", None, None, normalize_for_matching(name), body)


def iter_consumer_leaves(
    schema: JsonSchemaObject,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> list[LeafDescriptor]:
    """One descriptor per substitutable slot; the format allowlist applies at lookup."""
    descriptors: list[LeafDescriptor] = []
    _walk_consumer(_Walk(schema, max_depth, max_nodes), schema, (), descriptors)
    return descriptors


def _walk_consumer(
    walk: _Walk, schema: JsonSchemaObject | None, path: tuple[str, ...], descriptors: list[LeafDescriptor]
) -> None:
    if len(path) > walk.max_depth or walk.nodes_left <= 0:
        return
    walk.nodes_left -= 1
    if not isinstance(schema, dict):
        return
    schema = resolve_ref_in_bundle_of(schema, walk.root)
    schema = resolve_combinator(schema, walk.root)
    type_token = _first_non_null_type(schema)
    properties = schema.get("properties")
    if type_token == "object" or (type_token is None and isinstance(properties, dict)):
        if not isinstance(properties, dict):
            return
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str):
                continue
            nested = property_schema if isinstance(property_schema, dict) else None
            _walk_consumer(walk, nested, (*path, property_name), descriptors)
        return
    if type_token in ("string", "integer", "number") and path:
        shape = _reusable_shape(schema, type_token)
        if shape is None or shape[0] in _INTERNAL_FORMATS:
            return
        format_token, pattern_key = shape
        descriptors.append(
            LeafDescriptor(
                path=path,
                type=type_token,
                format=format_token,
                pattern_hash=pattern_key,
                normalized_name=normalize_for_matching(path[-1]),
                schema=schema,
            )
        )
