import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import lru_cache
from itertools import count
from typing import Any, TypeVar, cast

import jsonschema_rs

from schemathesis.core.cache import MISSING, BoundedCache
from schemathesis.core.jsonschema.bundler import (
    BUNDLE_STORAGE_KEY,
    REFERENCE_TO_BUNDLE_PREFIX,
    BundleCache,
    BundleError,
    Bundler,
    bundle,
    unbundle,
    unbundle_path,
)
from schemathesis.core.jsonschema.keywords import ALL_KEYWORDS
from schemathesis.core.jsonschema.types import JsonSchema, JsonSchemaObject, JsonValue, get_types

T = TypeVar("T")

# ECMA-262 lookaround; the size limit fails fast on huge quantifiers, e.g. `{0,10000000}` from a large `maxLength`.
FANCY_REGEX_OPTIONS = jsonschema_rs.FancyRegexOptions(size_limit=150_000_000)

# Draft 3 predates the keyword semantics every conversion here assumes and is rejected outright
DRAFT_03_DIALECT = "http://json-schema.org/draft-03/schema#"


# `^X{m,n}$` over a one-character `X` compiles to `n` copies of `X`, so large bounds become huge automata.
_BOUNDED_SINGLE_CHARACTER = re.compile(r"\^(\.|\\[dDwWsS]|\[\^?(?:[^\]\[\\]|\\.)+\])\{(\d+)(?:(,)(\d*))?\}\$")


@lru_cache(maxsize=256)
def pattern_matcher(pattern: str) -> Callable[[str], bool] | None:
    """The validator's own `pattern` check, or `None` when the validator cannot compile the pattern."""
    try:
        is_valid = jsonschema_rs.Draft202012Validator(
            {"pattern": pattern}, pattern_options=FANCY_REGEX_OPTIONS
        ).is_valid
    except ValueError:
        # An invalid regular expression, or one with lone surrogates, which have no UTF-8 form.
        return None
    bounded = _BOUNDED_SINGLE_CHARACTER.fullmatch(pattern)
    if bounded is None:
        return is_valid
    # The same strings, with the repetition count checked as a length instead of compiled into the automaton.
    atom, minimum, comma, maximum = bounded.groups()
    unbounded = jsonschema_rs.Draft202012Validator(
        {"pattern": f"^{atom}*$"}, pattern_options=FANCY_REGEX_OPTIONS
    ).is_valid
    low = int(minimum)
    high = low if comma is None else (int(maximum) if maximum else None)

    def matches(value: str) -> bool:
        if not unbounded(value):
            return False
        return low <= len(value) and (high is None or len(value) <= high)

    return matches


def _matches_anything(_: str) -> bool:
    return True


def matches_pattern(pattern: str) -> Callable[[str], bool]:
    """The validator's own `pattern` check, for the places where Python `re` reads the pattern differently."""
    # A pattern the validator cannot compile is not enforced by it either.
    return pattern_matcher(pattern) or _matches_anything


# Generated bodies repeat the same identifiers in every case, each checked again.
@lru_cache(maxsize=1024)
def _is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


# RFC 3339 Appendix A `duration`, the grammar newer drafts check.
_DURATION_RE = re.compile(
    r"^P(?:\d+W"
    r"|(?:\d+Y(?:\d+M(?:\d+D)?)?|\d+M(?:\d+D)?|\d+D)(?:T(?:\d+H(?:\d+M(?:\d+S)?)?|\d+M(?:\d+S)?|\d+S))?"
    r"|T(?:\d+H(?:\d+M(?:\d+S)?)?|\d+M(?:\d+S)?|\d+S))$"
)


# Format checks only ever see strings - the validator skips them for every other instance type.
def _is_valid_duration(value: str) -> bool:
    return _DURATION_RE.match(value) is not None


# Formats newer drafts validate natively but Draft 4 (OpenAPI 2.0 / 3.0) does not; newer drafts keep their own checks.
DRAFT4_SUPPLEMENTAL_FORMATS: dict[str, Callable[[Any], bool]] = {
    "duration": _is_valid_duration,
    "uuid": _is_valid_uuid,
}


def supplemental_formats(validator_cls: type) -> dict[str, Callable[[Any], bool]] | None:
    return DRAFT4_SUPPLEMENTAL_FORMATS if validator_cls is jsonschema_rs.Draft4Validator else None


# Formats with a standard definition; servers validate them that way whatever draft the schema declares.
STANDARD_FORMATS = frozenset(
    {
        "date",
        "date-time",
        "duration",
        "email",
        "hostname",
        "idn-email",
        "idn-hostname",
        "ipv4",
        "ipv6",
        "iri",
        "iri-reference",
        "json-pointer",
        "regex",
        "relative-json-pointer",
        "time",
        "uri",
        "uri-reference",
        "uri-template",
        "uuid",
    }
)

# Formats each validator class checks, Draft 4 supplements included; others are annotations no negative value violates.
VALIDATED_FORMATS_BY_DRAFT: dict[type[jsonschema_rs.Validator], frozenset[str]] = {
    jsonschema_rs.Draft4Validator: frozenset(
        {
            "date",
            "date-time",
            "duration",
            "email",
            "hostname",
            "idn-email",
            "ipv4",
            "ipv6",
            "regex",
            "time",
            "uri",
            "uuid",
        }
    ),
    jsonschema_rs.Draft6Validator: frozenset(
        {
            "date",
            "date-time",
            "email",
            "hostname",
            "idn-email",
            "ipv4",
            "ipv6",
            "json-pointer",
            "regex",
            "time",
            "uri",
            "uri-reference",
            "uri-template",
        }
    ),
    jsonschema_rs.Draft7Validator: frozenset(
        {
            "date",
            "date-time",
            "email",
            "hostname",
            "idn-email",
            "idn-hostname",
            "ipv4",
            "ipv6",
            "iri",
            "iri-reference",
            "json-pointer",
            "regex",
            "relative-json-pointer",
            "time",
            "uri",
            "uri-reference",
            "uri-template",
        }
    ),
    jsonschema_rs.Draft201909Validator: STANDARD_FORMATS,
    jsonschema_rs.Draft202012Validator: STANDARD_FORMATS,
}


validator_cache: BoundedCache = BoundedCache(maxsize=1024)
_validator_failure_cache: BoundedCache = BoundedCache(maxsize=1024)
_validator_cache_by_key: BoundedCache = BoundedCache(maxsize=16)
# Entries pin the bundle whose `id()` is part of the key so GC can't reuse the id.
_bundle_registry_cache: BoundedCache = BoundedCache(maxsize=16)
_bundle_uri_counter = count()
_REFERENCE_INTO_BUNDLE = f"{REFERENCE_TO_BUNDLE_PREFIX}/"


def _absolute_bundle_refs(node: JsonValue, uri: str) -> JsonValue:
    """Point `#/x-bundled/...` at `uri` so it resolves in the registry rather than in this document."""
    if isinstance(node, dict):
        result: dict[str, JsonValue] = {}
        changed = False
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith(_REFERENCE_INTO_BUNDLE):
                result[key] = f"{uri}{value}"
                changed = True
            else:
                rewritten = _absolute_bundle_refs(value, uri)
                result[key] = rewritten
                changed = changed or rewritten is not value
        return result if changed else node
    if isinstance(node, list):
        items: list[JsonValue] = []
        changed = False
        for item in node:
            rewritten = _absolute_bundle_refs(item, uri)
            items.append(rewritten)
            changed = changed or rewritten is not item
        if changed:
            return items
    return node


def _bundle_registry(bundled: dict[str, Any], validator_cls: type) -> tuple[str, jsonschema_rs.Registry]:
    """The registry holding `bundled`, built once per bundle and draft."""
    cache_key = (id(bundled), validator_cls)
    cached = _bundle_registry_cache.get(cache_key)
    if cached is not MISSING:
        return cached[0], cached[1]
    uri = f"urn:schemathesis:bundle:{next(_bundle_uri_counter)}"
    registry = jsonschema_rs.Registry(
        [(uri, {BUNDLE_STORAGE_KEY: bundled})],
        draft=CANONICALIZE_DRAFT_BY_VALIDATOR[validator_cls],
    )
    _bundle_registry_cache[cache_key] = (uri, registry, bundled)
    return uri, registry


def _split_bundle(schema: JsonSchema, validator_cls: type) -> tuple[JsonSchema, jsonschema_rs.Registry | None]:
    """Move the bundle into a shared registry, compiled once instead of inside every validator."""
    schema, uri, registry = _detach_bundle(schema, validator_cls)
    if uri is None:
        return schema, registry
    return cast("JsonSchema", _absolute_bundle_refs(schema, uri)), registry


def _detach_bundle(
    schema: JsonSchema, validator_cls: type
) -> tuple[JsonSchema, str | None, jsonschema_rs.Registry | None]:
    """The schema without its bundle, with the URI its references into the bundle resolve against."""
    if not isinstance(schema, dict):
        return schema, None, None
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    if not isinstance(bundled, dict) or validator_cls not in CANONICALIZE_DRAFT_BY_VALIDATOR:
        return schema, None, None
    uri, registry = _bundle_registry(bundled, validator_cls)
    without_bundle = {key: value for key, value in schema.items() if key != BUNDLE_STORAGE_KEY}
    return without_bundle, uri, registry


def _build_validator(
    schema: JsonSchema, validator_cls: type, registry: jsonschema_rs.Registry | None = None
) -> jsonschema_rs.Validator:
    # References arrive bundled, so a build never needs the network; a `$schema` URL would otherwise be fetched.
    kwargs: dict[str, Any] = {
        "validate_formats": True,
        "pattern_options": FANCY_REGEX_OPTIONS,
        "offline": True,
        "formats": supplemental_formats(validator_cls),
    }
    if registry is not None:
        kwargs["registry"] = registry
    return validator_cls(schema, **kwargs)


def make_validator(schema: JsonSchema, validator_cls: type) -> jsonschema_rs.Validator:
    """Build a validator with project-wide kwargs: format/pattern checks and Draft 4 supplements."""
    schema, uri, registry = _detach_bundle(schema, validator_cls)
    # The URI identifies one bundle, so the schema can be keyed before its references are rewritten to point there.
    try:
        cache_key: tuple[str, str | None, type] | None = (
            jsonschema_rs.canonical.json.to_string(schema),
            uri,
            validator_cls,
        )
    except (TypeError, ValueError):
        cache_key = None
    if cache_key is not None:
        cached = validator_cache.get(cache_key)
        if cached is not MISSING:
            return cached
        failure = _validator_failure_cache.get(cache_key)
        if failure is not MISSING:
            raise failure.with_traceback(None)
    if uri is not None:
        schema = cast("JsonSchema", _absolute_bundle_refs(schema, uri))
    try:
        validator = _build_validator(schema, validator_cls, registry)
    except jsonschema_rs.ValidationError as exc:
        if cache_key is not None:
            _validator_failure_cache[cache_key] = exc
        raise
    if cache_key is not None:
        validator_cache[cache_key] = validator
    return validator


def try_make_validator(schema: JsonSchema, validator_cls: type) -> jsonschema_rs.Validator | None:
    """Like `make_validator`, but `None` for a malformed schema, so checks against it can be skipped."""
    try:
        return make_validator(schema, validator_cls)
    except jsonschema_rs.ValidationError:
        return None


def passes_validator(value: object, validator: jsonschema_rs.Validator | None) -> bool:
    if validator is None:
        return True
    try:
        return validator.is_valid(value)
    except Exception:
        return True


def make_validator_with_key(
    schema_builder: Callable[[], JsonSchema],
    validator_cls: type,
    key: tuple[Any, ...],
    keep_alive: tuple[Any, ...] = (),
) -> jsonschema_rs.Validator:
    """Cache a validator by `key` directly, skipping canonical-JSON serialization."""
    cache_key = (key, validator_cls)
    cached = _validator_cache_by_key.get(cache_key)
    if cached is not MISSING:
        return cached[0]
    schema, registry = _split_bundle(schema_builder(), validator_cls)
    validator = _build_validator(schema, validator_cls, registry)
    _validator_cache_by_key[cache_key] = (validator, keep_alive)
    return validator


def validator_cls_for(schema: JsonSchema) -> type[jsonschema_rs.Validator]:
    """The validator class for the draft in `$schema`; Draft 2020-12 when it is missing or unknown."""
    try:
        return jsonschema_rs.validator_cls_for(schema)
    except jsonschema_rs.ReferencingError:
        return jsonschema_rs.Draft202012Validator


def make_validator_for(schema: JsonSchema) -> jsonschema_rs.Validator:
    """Like `make_validator`, but auto-detects the draft from `$schema` (defaults to Draft 2020-12)."""
    return make_validator(schema, validator_cls_for(schema))


def build_validator_for(schema: JsonSchema) -> jsonschema_rs.Validator:
    """Like `make_validator_for`, but for callers already memoized on a cheaper key."""
    validator_cls = validator_cls_for(schema)
    schema, registry = _split_bundle(schema, validator_cls)
    return _build_validator(schema, validator_cls, registry)


def schema_with_bundle(schema: JsonSchema, root_schema: JsonSchema) -> JsonSchema:
    """Splice `x-bundled` from `root_schema` into `schema` so nested `$ref`s resolve at the per-schema root."""
    if not isinstance(schema, dict) or not isinstance(root_schema, dict):
        return schema
    bundled = root_schema.get(BUNDLE_STORAGE_KEY)
    if bundled is None or BUNDLE_STORAGE_KEY in schema:
        return schema
    return {**schema, BUNDLE_STORAGE_KEY: bundled}


def property_schemas(schema: JsonSchema) -> dict[str, JsonSchema]:
    """Property schemas by name, each keeping the bundle its references point into."""
    if not isinstance(schema, dict):
        return {}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    if BUNDLE_STORAGE_KEY not in schema:
        return properties
    return {name: schema_with_bundle(subschema, schema) for name, subschema in properties.items()}


def collect_object_properties(
    schema: JsonSchemaObject, *, ref_siblings_apply: bool = True
) -> tuple[dict[str, JsonSchema], list[str]]:
    """Properties and required names an object schema declares, following a root `$ref` and `allOf` branches.

    Keywords of the first declaration win over those of a repeated one. Without branches, the result is the schema's
    own containers; do not modify it.
    """
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    schema = resolve_ref_in_own_bundle(schema, ref_siblings_apply=ref_siblings_apply)
    if "allOf" not in schema:
        declared, names = schema.get("properties"), schema.get("required")
        return (declared if isinstance(declared, dict) else {}), (names if isinstance(names, list) else [])
    properties: dict[str, JsonSchema] = {}
    required: list[str] = []
    resolve = resolve_ref_with_siblings if ref_siblings_apply else resolve_bundled_ref
    for node in iter_composed(schema, bundled, ("allOf",), ref_siblings_apply=ref_siblings_apply):
        declared = node.get("properties")
        if isinstance(declared, dict):
            repeated = {
                name: merge_keywords(resolve(first, bundled), resolve(subschema, bundled))
                for name, subschema in declared.items()
                if isinstance(subschema, dict) and isinstance(first := properties.get(name), dict)
            }
            properties = declared | properties | repeated
        names = node.get("required")
        if isinstance(names, list):
            required.extend(names)
    return properties, required


def require_property(schema: JsonSchemaObject, name: str) -> None:
    required = schema.setdefault("required", [])
    if name not in required:
        required.append(name)


def resolve_ref_in_own_bundle(schema: dict[str, Any], *, ref_siblings_apply: bool = True) -> dict[str, Any]:
    """Follow `$ref` into a sibling `x-bundled` map; return `schema` as-is when not a bundled-ref node."""
    bundled = schema.get(BUNDLE_STORAGE_KEY)
    return resolve_ref_with_siblings(schema, bundled) if ref_siblings_apply else resolve_bundled_ref(schema, bundled)


def resolve_ref_keeping_bundle(schema: dict[str, Any], *, ref_siblings_apply: bool = True) -> dict[str, Any]:
    """Follow a root `$ref` into `x-bundled`, keeping the bundle so `$ref`s inside the target still resolve."""
    # `schema_with_bundle` preserves shape: dict in, dict out.
    return cast(
        "dict[str, Any]",
        schema_with_bundle(resolve_ref_in_own_bundle(schema, ref_siblings_apply=ref_siblings_apply), schema),
    )


def resolve_ref_in_bundle_of(
    schema: dict[str, Any], root_schema: dict[str, Any], *, ref_siblings_apply: bool = True
) -> dict[str, Any]:
    """Follow a bundled `$ref` (e.g. `#/x-bundled/Foo`) by splicing `root_schema`'s bundle into `schema`."""
    # `schema_with_bundle` preserves shape: dict in, dict out.
    return resolve_ref_in_own_bundle(
        cast("dict[str, Any]", schema_with_bundle(schema, root_schema)), ref_siblings_apply=ref_siblings_apply
    )


def bundled_name(reference: object) -> str | None:
    """Name of the bundled schema `reference` points to, e.g. `schema1` for `#/x-bundled/schema1`."""
    if isinstance(reference, str) and reference.startswith(_REFERENCE_INTO_BUNDLE):
        return reference[len(_REFERENCE_INTO_BUNDLE) :]
    return None


def bundled_target(reference: str, bundled: Mapping[str, T]) -> T | None:
    """What `reference` names in the `bundled` map, or `None`; a target that is a reference itself is not followed."""
    return bundled.get(reference.rsplit("/", 1)[-1])


def iter_branches(schema: JsonSchemaObject, keywords: Iterable[str]) -> Iterator[JsonSchema]:
    """Members of every combinator among `keywords`, in that order; one that is not a list has none."""
    for keyword in keywords:
        branches = schema.get(keyword)
        if isinstance(branches, list):
            yield from branches


def resolve_bundled_ref(schema: dict[str, Any], bundled: object) -> dict[str, Any]:
    """Follow `$ref` chains into the `bundled` map; return `schema` as-is when it does not point into it."""
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not isinstance(bundled, dict):
        return schema
    target = bundled_target(ref, bundled)
    if not isinstance(target, dict):
        return schema
    ref = target.get("$ref")
    if not isinstance(ref, str):
        return target
    # Alias components chain `$ref`s; the hop bound stops reference cycles.
    for _ in range(len(bundled)):
        next_target = bundled_target(ref, bundled)
        if not isinstance(next_target, dict):
            return target
        target = next_target
        ref = target.get("$ref")
        if not isinstance(ref, str):
            return target
    return target


def is_bare_reference(schema: JsonSchemaObject) -> bool:
    """Whether `schema` is a `$ref` without keywords next to it."""
    return "$ref" in schema and schema.keys() <= {"$ref", BUNDLE_STORAGE_KEY}


def resolve_ref_with_siblings(schema: JsonSchemaObject, bundled: object) -> JsonSchemaObject:
    """The target of a bundled `$ref` with the keywords next to the reference on top.

    A bare reference gives the target itself, and `schema` is returned as-is when it does not point into `bundled`.
    """
    target = resolve_bundled_ref(schema, bundled)
    if target is schema:
        return schema
    references = [node for node in iter_composed(schema, bundled, ()) if "$ref" in node and not is_bare_reference(node)]
    for reference in reversed(references):
        target = merge_ref_siblings(reference, target)
    return target


def merge_ref_siblings(reference: Mapping[str, Any], target: JsonSchemaObject) -> JsonSchemaObject:
    """`target` with the keywords next to the `$ref` in `reference` on top."""
    return merge_keywords({key: value for key, value in reference.items() if key != "$ref"}, target)


def merge_keywords(schema: JsonSchemaObject, other: JsonSchemaObject) -> JsonSchemaObject:
    """`other` with the keywords of `schema` on top; `required`, `allOf` and `properties` add up."""
    merged = dict(other)
    for key, value in schema.items():
        existing = merged.get(key)
        if key == "properties" and isinstance(existing, dict) and isinstance(value, dict):
            repeated = {
                name: merge_keywords(subschema, existing[name])
                for name, subschema in value.items()
                if isinstance(subschema, dict) and isinstance(existing.get(name), dict)
            }
            merged[key] = existing | value | repeated
        elif key == "required" and isinstance(existing, list) and isinstance(value, list):
            # Validators reject repeated names.
            merged[key] = [*value, *(name for name in existing if name not in value)]
        elif key == "allOf" and isinstance(existing, list) and isinstance(value, list):
            merged[key] = [*value, *existing]
        else:
            merged[key] = value
    return merged


def resolve_bare_ref_keeping_bundle(schema: JsonSchemaObject) -> JsonSchemaObject:
    """Like `resolve_ref_keeping_bundle`, but a reference with keywords next to it stays, so no constraint is lost."""
    return resolve_ref_keeping_bundle(schema) if is_bare_reference(schema) else schema


COMBINATORS = ("allOf", "anyOf", "oneOf")


def iter_composed(
    schema: JsonSchemaObject,
    bundled: object,
    keywords: Iterable[str] = COMBINATORS,
    *,
    ref_siblings_apply: bool = True,
) -> Iterator[JsonSchemaObject]:
    """`schema` and every schema its references and branches under `keywords` reach, each once.

    References are yielded too, unless the draft ignores the keywords next to `$ref`.
    """
    seen: set[int] = set()
    pending = [schema]
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        reference = node.get("$ref")
        target = (
            bundled_target(reference, bundled) if isinstance(reference, str) and isinstance(bundled, dict) else None
        )
        if ref_siblings_apply or not isinstance(target, dict):
            yield node
            branches = [branch for branch in iter_branches(node, keywords) if isinstance(branch, dict)]
            pending.extend(reversed(branches))
        if isinstance(target, dict):
            pending.append(target)


def is_unsatisfiable(schema: object) -> bool:
    """True for a schema no value satisfies: `false`, or `not` against the schema that accepts everything."""
    return schema is False or (isinstance(schema, dict) and schema.get("not") == {})


def is_valid(value: object, schema: JsonSchema) -> bool:
    """Whether `value` satisfies `schema`; `True` when the check itself errors, so unverifiable values pass through."""
    try:
        return make_validator_for(schema).is_valid(value)
    except Exception:
        return True


CANONICALIZE_DRAFT_BY_VALIDATOR: dict[type[jsonschema_rs.Validator], int] = {
    jsonschema_rs.Draft4Validator: jsonschema_rs.Draft4,
    jsonschema_rs.Draft6Validator: jsonschema_rs.Draft6,
    jsonschema_rs.Draft7Validator: jsonschema_rs.Draft7,
    jsonschema_rs.Draft201909Validator: jsonschema_rs.Draft201909,
    jsonschema_rs.Draft202012Validator: jsonschema_rs.Draft202012,
}


__all__ = [
    "ALL_KEYWORDS",
    "BundleCache",
    "Bundler",
    "BundleError",
    "CANONICALIZE_DRAFT_BY_VALIDATOR",
    "DRAFT4_SUPPLEMENTAL_FORMATS",
    "supplemental_formats",
    "DRAFT_03_DIALECT",
    "STANDARD_FORMATS",
    "VALIDATED_FORMATS_BY_DRAFT",
    "FANCY_REGEX_OPTIONS",
    "is_bare_reference",
    "is_unsatisfiable",
    "is_valid",
    "make_validator",
    "make_validator_for",
    "validator_cls_for",
    "bundled_name",
    "collect_object_properties",
    "resolve_ref_in_own_bundle",
    "resolve_bundled_ref",
    "merge_ref_siblings",
    "resolve_ref_with_siblings",
    "resolve_bare_ref_keeping_bundle",
    "resolve_ref_keeping_bundle",
    "resolve_ref_in_bundle_of",
    "bundle",
    "schema_with_bundle",
    "REFERENCE_TO_BUNDLE_PREFIX",
    "BUNDLE_STORAGE_KEY",
    "get_types",
    "unbundle",
    "unbundle_path",
]
