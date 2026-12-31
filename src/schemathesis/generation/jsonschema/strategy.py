from __future__ import annotations

import base64
import json
import math
import re
import sys
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache, partial
from itertools import chain
from operator import itemgetter
from typing import TYPE_CHECKING, NamedTuple, TypedDict, TypeGuard, TypeVar, cast

import jsonschema_rs
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument
from hypothesis.internal.conjecture.data import MAX_DEPTH
from hypothesis.strategies._internal.deferred import DeferredStrategy
from hypothesis.strategies._internal.lazy import unwrap_strategies
from jsonschema_rs import canonical

from schemathesis.config import OutputConfig
from schemathesis.core import INTERNAL_BUFFER_SIZE, MAX_STRING_LENGTH
from schemathesis.core.errors import (
    InvalidSchema,
    UnsupportedRegexPattern,
    UnsupportedSchema,
)
from schemathesis.core.jsonschema import (
    CANONICALIZE_DRAFT_BY_VALIDATOR,
    FANCY_REGEX_OPTIONS,
    VALIDATED_FORMATS_BY_DRAFT,
    build_validator_for,
    make_validator,
    make_validator_for,
    matches_pattern,
    pattern_matcher,
)
from schemathesis.core.jsonschema.numeric import json_number
from schemathesis.core.jsonschema.patterns import (
    anchor_end_of_string,
    compile_ecma_pattern,
    negated_properties,
    normalize_regex,
    pattern_length_bounds,
    python_pattern,
    shorten_long_repeats,
    update_quantifier,
)
from schemathesis.core.output import truncate_json
from schemathesis.core.validation import has_surrounding_whitespace
from schemathesis.generation.jsonschema.context import Alphabet, StrategyContext
from schemathesis.generation.jsonschema.required_values import dictionaries_of, lists_of, subsets_of, tuples_of
from schemathesis.transport.serialization import Binary, binary_as_text, contains_binary

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from decimal import Decimal

    from hypothesis.internal.conjecture.data import ConjectureData
    from hypothesis.strategies import SearchStrategy

    from schemathesis.core.jsonschema.types import JsonSchema, JsonValue

    # A bound arrives as `Decimal` when no float represents it exactly.
    Numeric = int | float | Decimal

    # Values a position or `contains` rule can take, and how many distinct ones it needs. `None` when the values are not
    # listed, so they never run out.
    Need = tuple[frozenset[object] | None, int]


# Any JSON value, kept as the narrower type a caller passes in.
JsonT = TypeVar("JsonT", bound="JsonValue")
T = TypeVar("T")

# Upper bound on properties drawn beyond the ones the schema declares.
_EXTRA_KEYS = 5


class _SizeBounds(TypedDict, total=False):
    min_size: int
    max_size: int


_VALIDATOR_BY_CANONICALIZE_DRAFT = {draft: cls for cls, draft in CANONICALIZE_DRAFT_BY_VALIDATOR.items()}


def _compiled_pattern(pattern: str) -> re.Pattern[str] | None:
    """The pattern compiled for Python `re`, with Unicode property escapes translated to character ranges."""
    compiled = compile_ecma_pattern(pattern)
    if compiled is not None:
        return compiled
    translated = normalize_regex(pattern)
    if translated is None:
        return None
    # No `re.ASCII`: the translated ranges contain non-ASCII characters, and the flag would reject them.
    # `normalize_regex` returns only patterns that compile, so this cannot fail.
    return re.compile(anchor_end_of_string(translated))


def _size_bound(bound: int | None) -> int | None:
    """The size bound if Hypothesis accepts it, or `None` when it is too large."""
    # Hypothesis averages sizes as floats, and a larger bound fails that conversion.
    return bound if bound is None or bound <= sys.maxsize else None


def _drawable_size(bound: int | None) -> int | None:
    """The minimum size if one draw can reach it, or `None` when it exceeds the draw buffer."""
    return bound if bound is None or bound <= INTERNAL_BUFFER_SIZE else None


# Errors raised when a schema has no supported strategy; callers may try another branch.
UNSUPPORTED_SCHEMA_ERRORS = (UnsupportedSchema, UnsupportedRegexPattern)


class _Unrepresentable:
    """A multiple of `multipleOf` that no JSON number can represent; the caller filters it out."""


# Not `None`: that is a JSON value in its own right, so a leak would read as a valid `null`.
_UNREPRESENTABLE = _Unrepresentable()


class _PatternProperty(NamedTuple):
    """One `patternProperties` entry: the names it matches and the values it allows."""

    matches: Callable[[str], bool]
    values: SearchStrategy[JsonValue]
    schema: jsonschema_rs.CanonicalSchema


class _Node(DeferredStrategy):
    """One schema, printed by its kind instead of its full strategy."""

    # Without this, a schema used in many places, or by itself, repeats its whole strategy at every use, and Hypothesis
    # error messages grow too large to read.

    def __init__(
        self, strategy: SearchStrategy[JsonValue], schema: jsonschema_rs.CanonicalSchema, recursive: bool
    ) -> None:
        super().__init__(lambda: strategy)
        self.schema = schema
        # Whether a value from here can contain itself again, so nesting has no fixed limit.
        self.recursive = recursive

    def __repr__(self) -> str:
        return f"schema({self.schema.kind.value})"


def from_schema(schema: jsonschema_rs.CanonicalSchema, ctx: StrategyContext) -> _Node:
    cached = ctx.cache.get(schema)
    if cached is None:
        strategy, recursive = _build_and_track_cycles(partial(_build, schema, ctx), ctx)
        cached = _Node(strategy, schema, recursive)
        ctx.cache[schema] = cached
    elif cached.recursive:
        ctx.cyclic = True
    return cached


def _build_and_track_cycles(build: Callable[[], T], ctx: StrategyContext) -> tuple[T, bool]:
    """The result of `build`, and whether it refers back to a schema still being built."""
    outer = ctx.cyclic
    ctx.cyclic = False
    try:
        built = build()
    finally:
        recursive = ctx.cyclic
        ctx.cyclic = outer or recursive
    return built, recursive


def _simplest_first(value: JsonValue) -> tuple[int, float, str]:
    """Sort key putting the value a shrunk failure should report first: scalars, then short before long."""
    if value is None:
        return (0, 0, "")
    if isinstance(value, bool):
        return (1, int(value), "")
    if isinstance(value, (int, float)):
        return (2 if int(value) == value else 3, abs(value), "" if value >= 0 else "-")
    if isinstance(value, str):
        return (4, len(value), value)
    return (5 if isinstance(value, list) else 6, len(value), jsonschema_rs.canonical.json.to_string(value))


def _build(schema: jsonschema_rs.CanonicalSchema, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    view = schema.view()
    if isinstance(view, canonical.TrueView):
        return _anything(ctx)
    if isinstance(view, canonical.FalseView):
        return st.nothing()
    if isinstance(view, canonical.ConstView):
        return st.just(cast("JsonValue", view.value))
    if isinstance(view, canonical.EnumView):
        return st.sampled_from(sorted(cast("list[JsonValue]", view.values), key=_simplest_first))
    if isinstance(view, canonical.MultiTypeView):
        return st.one_of([_any_value_of_type(name, ctx) for name in view.types])
    if isinstance(view, canonical.TypedGroupView):
        # The node means "type is `type_name` and the body matches". Canonicalization already merges the type into the
        # body; the filter is a safety check.
        return from_schema(view.body, ctx).filter(_TYPE_CHECKS[view.type_name])
    if isinstance(view, canonical.AnyOfView):
        return _any_of(view, ctx)
    if isinstance(view, canonical.IntegerView):
        return _integer(view, ctx)
    if isinstance(view, canonical.NumberView):
        return _number(view)
    if isinstance(view, canonical.StringView):
        return _string(view, ctx)
    if isinstance(view, canonical.ObjectView):
        return _object(view, ctx)
    if isinstance(view, canonical.ArrayView):
        return _array(schema, view, ctx)
    if isinstance(view, canonical.ReferenceView):
        return _reference(schema, view, ctx)
    if isinstance(view, canonical.NotView):
        return _not(schema, view, ctx)
    if isinstance(view, canonical.AllOfView):
        return _all_of(view, ctx)
    if isinstance(view, canonical.OneOfView):
        return _one_of(schema, view, ctx)
    raise UnsupportedSchema.from_reason(f"this schema:\n\n{_schema_text(schema)}")


def _schema_text(schema: jsonschema_rs.CanonicalSchema) -> str:
    """The schema as the user wrote it, shortened for an error message."""
    raw = schema.to_json_schema()
    if isinstance(raw, dict):
        # Keys added by bundling, not by the user.
        raw = {key: value for key, value in raw.items() if key not in ("$schema", "$defs", "definitions")}
    return truncate_json(raw, config=OutputConfig())


def _any_of(view: jsonschema_rs.canonical.AnyOfView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """Values that match any branch."""
    strategies: list[_Node] = []
    declined: Exception | None = None
    for branch in view.branches:
        try:
            strategies.append(from_schema(branch, ctx))
        except UNSUPPORTED_SCHEMA_ERRORS as exc:
            # An unsupported branch removes one option; the other branches still work.
            declined = exc
    if not strategies:
        # No branch is supported, so report the last reason.
        assert declined is not None
        raise declined
    return _leaf_when_deep(
        st.one_of(strategies), _non_recursive(strategies, [strategy.recursive for strategy in strategies])
    )


def _non_recursive(
    strategies: Sequence[SearchStrategy[JsonValue]], recursive: Sequence[bool]
) -> SearchStrategy[JsonValue] | None:
    """The non-recursive branches, when only some branches are recursive."""
    leaves = [strategy for strategy, nests in zip(strategies, recursive, strict=True) if not nests]
    if not leaves or len(leaves) == len(strategies):
        return None
    return st.one_of(leaves)


def _resolved_ref(
    schema: jsonschema_rs.CanonicalSchema, uri: str, ctx: StrategyContext
) -> jsonschema_rs.CanonicalSchema:
    """The schema a `$ref` points to."""
    # `#` is not a definition: it refers to the whole document.
    if uri == "#":
        return ctx.root
    target = schema.definition(uri)
    # Canonicalization rejects unresolvable references, so the target exists.
    assert target is not None
    return target


def _reference(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ReferenceView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values valid against the schema the `$ref` points to."""
    target = _resolved_ref(schema, view.uri, ctx)
    pending = ctx.pending.get(view.uri)
    if pending is not None:
        # The `$ref` points back to a schema still being built. A lazy placeholder lets a draw stop going deeper, and
        # every `$ref` to this target shares it, so Hypothesis sees the cycle.
        ctx.cyclic = True
        return pending
    ctx.pending[view.uri] = st.deferred(lambda: from_schema(target, ctx))
    try:
        return from_schema(target, ctx)
    finally:
        del ctx.pending[view.uri]


def _not(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.NotView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values the schema inside `not` rejects."""
    # Canonicalization keeps `not` over a `$ref` as is; resolving the reference gives a schema to negate.
    excluded = view.schema
    excluded_view = excluded.view()
    if isinstance(excluded_view, canonical.ReferenceView):
        excluded = _resolved_ref(excluded, excluded_view.uri, ctx)
    negated = _negated_schema(excluded)
    if negated is None:
        # No schema describes the rejected values, so values are filtered against the whole schema instead. This works
        # only at the document root: deeper down, a `$ref` to `#` means something else.
        if schema != ctx.root:
            raise UnsupportedSchema.from_reason(
                f"`not` of this schema inside a property or array item:\n\n{_schema_text(excluded)}"
            )
        return _anything(ctx).filter(_validator(schema))
    negated_json = negated.to_json_schema()
    if _has_outside_ref(negated_json):
        # A `$ref` to a bundled definition still resolves inside the negated schema. A `$ref` to `#` should mean the
        # original document, but here it would mean the negated schema.
        if _refers_to_root(negated_json):
            raise UnsupportedSchema.from_reason('`not` of a schema containing `"$ref": "#"`')
        # A `not` that reaches itself again through its negated schema needs an infinitely deep value.
        if excluded in ctx.negating:
            raise UnsupportedSchema.from_reason("`not` of a recursive schema that refers back to itself")
        nested = StrategyContext(
            root=negated,
            alphabet=ctx.alphabet,
            formats=ctx.formats,
            format_lengths=ctx.format_lengths,
            negating=ctx.negating,
            whole_floats=ctx.whole_floats,
        )
        ctx.negating.add(excluded)
        try:
            strategy = from_schema(negated, nested)
        finally:
            ctx.negating.discard(excluded)
        ctx.cyclic = ctx.cyclic or nested.cyclic
        return strategy
    return from_schema(negated, ctx)


def _negation_failed(negated: jsonschema_rs.CanonicalSchema, excluded: jsonschema_rs.CanonicalSchema) -> bool:
    """Whether negation failed and returned `not` over the same schema."""
    view = negated.view()
    return isinstance(view, canonical.NotView) and view.schema == excluded


def _has_outside_ref(schema: object) -> bool:
    """Whether the schema has a `$ref` outside its bundled definitions."""
    if isinstance(schema, dict):
        return "$ref" in schema or any(
            _has_outside_ref(value) for key, value in schema.items() if key not in ("$defs", "definitions")
        )
    return isinstance(schema, list) and any(_has_outside_ref(item) for item in schema)


def _refers_to_root(schema: object) -> bool:
    """Whether the schema has a `$ref` to the whole document (`#`)."""
    if isinstance(schema, dict):
        return schema.get("$ref") == "#" or any(_refers_to_root(value) for value in schema.values())
    return isinstance(schema, list) and any(_refers_to_root(item) for item in schema)


def _all_of(view: jsonschema_rs.canonical.AllOfView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """Values valid against every branch.

    Canonicalization keeps an `allOf` whose branch is a `$ref`, because merging would expand the target.
    This resolves the references and merges again, until only references back into the same value remain.
    """
    followed = []
    opened = []
    for branch in view.branches:
        branch_view = branch.view()
        if isinstance(branch_view, canonical.ReferenceView) and branch_view.uri not in ctx.followed_refs:
            ctx.followed_refs.add(branch_view.uri)
            opened.append(branch_view.uri)
            followed.append(_resolved_ref(branch, branch_view.uri, ctx))
        else:
            followed.append(branch)
    try:
        if opened:
            try:
                overlap = _overlap(followed)
            except canonical.UnsupportedResult:
                pass
            else:
                # If a resolved branch has more `$ref`s, the result is still an `allOf`, and the next call resolves
                # them.
                return from_schema(overlap, ctx)
        for index, branch in enumerate(followed):
            branch_view = branch.view()
            if isinstance(branch_view, canonical.OneOfView):
                # `allOf[X, oneOf[A, B]]` accepts the same values as `oneOf[allOf[X, A], allOf[X, B]]`. With X inside
                # each branch, values match a branch by construction, not by chance.
                rest = followed[:index] + followed[index + 1 :]
                try:
                    in_each_branch = [_overlap([*rest, sub]) for sub in branch_view.branches]
                except canonical.UnsupportedResult:
                    # No schema describes a branch with X inside it, so the branches filter values below instead.
                    break
                return _exactly_one(branch, [from_schema(sub, ctx) for sub in in_each_branch])
        # Every branch is a `$ref` back into the value being built, so the value comes from the overlap of their
        # targets. Reaching the same overlap again is a cycle, and a placeholder stops it.
        resolved = []
        for branch in followed:
            branch_view = branch.view()
            if isinstance(branch_view, canonical.ReferenceView):
                resolved.append(_resolved_ref(branch, branch_view.uri, ctx))
            else:
                resolved.append(branch)
        try:
            merged: jsonschema_rs.CanonicalSchema | None = _overlap(resolved)
        except canonical.UnsupportedResult:
            merged = None
        if merged is not None and not isinstance(merged.view(), canonical.AllOfView):
            placeholder = ctx.merging.get(merged)
            if placeholder is not None:
                ctx.cyclic = True
                return placeholder
            ctx.merging[merged] = st.deferred(lambda: from_schema(merged, ctx))
            try:
                return from_schema(merged, ctx)
            finally:
                del ctx.merging[merged]
        # The branches could not be merged into one schema, so the first branch generates values and the others filter
        # them.
        driver, *rest = followed
        strategy: SearchStrategy[JsonValue] = from_schema(driver, ctx)
        for other in rest:
            strategy = strategy.filter(_validator(other))
        return strategy
    finally:
        ctx.followed_refs.difference_update(opened)


def _one_of(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.OneOfView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values that match exactly one branch."""
    return _exactly_one(schema, [from_schema(branch, ctx) for branch in view.branches])


def _exactly_one(node: jsonschema_rs.CanonicalSchema, strategies: list[_Node]) -> SearchStrategy[JsonValue]:
    """Values from each strategy that match no other branch."""
    # A value from a branch already matches that branch, so "no other branch matches" is the same as "exactly one branch
    # matches". One validator for the whole `oneOf` is enough.
    exactly_one = _validator(node)
    filtered = [strategy.filter(exactly_one) for strategy in strategies]
    return _leaf_when_deep(
        st.one_of(filtered), _non_recursive(filtered, [strategy.recursive for strategy in strategies])
    )


def _overlap(branches: list[jsonschema_rs.CanonicalSchema]) -> jsonschema_rs.CanonicalSchema:
    """One schema for the values all branches accept."""
    result = branches[0]
    for branch in branches[1:]:
        result = result.intersect(branch)
    return result


@dataclass(frozen=True, slots=True)
class _ContainsRule:
    """One `contains` rule, and the values an array can use to satisfy it."""

    schema: jsonschema_rs.CanonicalSchema
    minimum: int
    maximum: int | None
    # Values valid against both the rule and `items`, or `None` when no such value exists.
    element: SearchStrategy[JsonValue] | None = None
    # The distinct values the rule allows, when the rule lists them.
    allowed_values: frozenset[object] | None = None
    # Whether these values never match another rule with `maxContains`, so match counts stay exact.
    exact_counts: bool = True


@dataclass(slots=True)
class _RulePlacement:
    """Where one rule's matches go in an array."""

    rule: _ContainsRule
    # Prefix positions restricted to match the rule.
    in_prefix: int = 0
    # Matches appended after the prefix to reach `minContains`.
    appended: int = 0
    # Optional extra matches when no other value can fill the array.
    extra: int = 0


@dataclass(slots=True)
class _Layout:
    """One way to place every rule's matches in an array."""

    # The prefix positions, each restricted to match or not match the rules.
    entries: list[jsonschema_rs.CanonicalSchema]
    placements: list[_RulePlacement]
    # Whether every rule's match count is known exactly, so no final validation is needed.
    exact_counts: bool
    # Whether the array ends after the prefix positions.
    ends_after_prefix: bool


def _array(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ArrayView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    if view.min_items is not None and _drawable_size(view.min_items) is None:
        # No array can be that long.
        return st.nothing()
    if view.prefix_items or view.contains:
        if view.distinctness is not canonical.Distinctness.SOME_REPEATED:
            return _with_prefix_and_contains(schema, view, ctx)
        if not _can_repeat(view):
            return st.nothing()
        return _with_prefix_and_contains(schema, view, ctx).map(_with_valid_repeat(schema)).filter(_is_not_none)
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    try:
        element = _element(view.items, ctx)
    except UNSUPPORTED_SCHEMA_ERRORS:
        # No value fits an item, but an empty array is still valid.
        if view.min_items:
            raise
        return st.builds(list)
    kwargs: _SizeBounds = {}
    if view.min_items is not None:
        kwargs["min_size"] = view.min_items
    max_items = _size_bound(view.max_items)
    if max_items is not None:
        kwargs["max_size"] = max_items
    # `st.lists` rejects size bounds when the item strategy is empty, so handle that case here. Skip it while a `$ref`
    # target is still being built: `is_empty` would evaluate a strategy that does not exist yet.
    if kwargs and not ctx.building_cycle and element.is_empty:
        # No item value exists, so only the empty array can be valid.
        return st.nothing() if kwargs.get("min_size") else st.builds(list)
    min_size = view.min_items or 0
    if all_distinct and view.items is not None:
        values = _finite_values(view.items)
        if values is not None and min_size > len(values):
            # Fewer distinct item values exist than `minItems` needs.
            return st.nothing()
    leaf = None
    if isinstance(element, _Node) and element.recursive and min_size != max_items:
        # Every item above the minimum adds another nesting level.
        leaf = _sized_list(element, view.distinctness, {"min_size": min_size, "max_size": min_size})
    drawn = _leaf_when_deep(_sized_list(element, view.distinctness, kwargs), leaf)
    if kwargs and ctx.building_cycle:
        drawn = _ListsOrEmpty(element, drawn)
    return drawn


class _ListsOrEmpty(st.SearchStrategy):
    """Lists from `lists`, or only `[]` when no item can be drawn."""

    # In a recursive schema, whether an item can be drawn is known only once the whole cycle is built, and `st.lists`
    # with a positive `max_size` raises on an empty item strategy instead of generating `[]`.

    def __init__(self, items: SearchStrategy[JsonValue], lists: SearchStrategy[JsonValue]) -> None:
        super().__init__()
        self.items = items
        self.lists = lists

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.lists)

    def do_draw(self, data: ConjectureData) -> JsonValue:
        if self.items.is_empty:
            return []
        return data.draw(self.lists)


def _sized_list(
    element: SearchStrategy[JsonValue], distinctness: canonical.Distinctness, bounds: _SizeBounds
) -> SearchStrategy[JsonValue]:
    if distinctness is canonical.Distinctness.ALL_DISTINCT:
        return _items(element, bounds, unique=True)
    if distinctness is canonical.Distinctness.SOME_REPEATED:
        return _items(element, bounds, unique=False).map(_with_repeat)
    return _items(element, bounds, unique=False)


def _items(element: SearchStrategy[JsonValue], bounds: _SizeBounds, *, unique: bool) -> SearchStrategy[list[JsonValue]]:
    return lists_of(element, key=json_identity, is_unique=unique, listed=partial(_listed_values, element), **bounds)


def _listed_values(element: SearchStrategy[JsonValue]) -> list[JsonValue] | None:
    """Every value of the item, or `None` when there are too many to list."""
    if not isinstance(element, _Node):
        return None
    view = element.schema.view()
    if isinstance(view, canonical.EnumView):
        return cast("list[JsonValue]", view.values)
    if not isinstance(view, canonical.IntegerView) or view.minimum is None or view.maximum is None:
        return None
    if view.maximum - view.minimum > 2 * INTERNAL_BUFFER_SIZE:
        # The longest array takes under half of them, so random values reach it quickly.
        return None
    return list(filter(_validator(element.schema), range(view.minimum, view.maximum + 1)))


def _with_prefix_and_contains(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ArrayView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Arrays with `prefixItems` or `contains`, followed by other items."""
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    max_items = _size_bound(view.max_items)
    # Prefix schemas past `maxItems` describe positions no array can have.
    entries = list(view.prefix_items if max_items is None else view.prefix_items[:max_items])
    rules = [_ContainsRule(item.schema, _minimum_contains(item), item.max_contains) for item in view.contains]
    if all_distinct:
        # One item can satisfy several rules at once. Merging them avoids a repeated value in a unique array.
        rules = _merged_rules(rules, view.items)
    # Generating the matching items directly is better than filtering: values from `items` alone may rarely match.
    bounded = [rule.schema for rule in rules if rule.maximum is not None]
    resolved = []
    for rule in rules:
        avoid = [other for other in bounded if other is not rule.schema]
        element, exact_counts = _matching_values(view.items, rule.schema, avoid, ctx)
        allowed_values = _allowed_values(view.items, rule.schema) if all_distinct else None
        resolved.append(replace(rule, element=element, allowed_values=allowed_values, exact_counts=exact_counts))
    rules = resolved

    ends_after_prefix = False
    if all_distinct:
        # One item can count for several rules, and matches can always be appended, so each rule only needs enough
        # distinct values of its own.
        if any(rule.allowed_values is not None and len(rule.allowed_values) < rule.minimum for rule in rules):
            return st.nothing()
        limit = _distinct_prefix_length(entries, rules)
        if limit < len(entries):
            # After this position there are no distinct values left, so the array must end here.
            entries = entries[:limit]
            ends_after_prefix = True

    # Matching the rule in the prefix gives the shortest array; appending keeps prefix positions unrestricted. Both are
    # useful; `one_of` shrinks toward the first.
    candidates = [_layout_for(entries, rules, ends_after_prefix=ends_after_prefix, prefer_prefix=True)]
    if entries:
        candidates.append(_layout_for(entries, rules, ends_after_prefix=ends_after_prefix, prefer_prefix=False))
    layouts = [layout for layout in candidates if layout is not None]
    if len(layouts) == 2 and _prefix_counts(layouts[0]) == _prefix_counts(layouts[1]):
        # Both layouts put the same matches in the prefix, so they are identical.
        layouts.pop()
    # Arrays shorter than the prefix are valid too when the shorter prefix still satisfies every rule. They are the only
    # valid arrays when some prefix position accepts no value.
    shorter = [
        layout
        for length in range(view.min_items or 0, len(entries))
        if (layout := _layout_for(entries[:length], rules, ends_after_prefix=True, prefer_prefix=True)) is not None
    ]
    strategies, recursive = _build_and_track_cycles(
        lambda: [_arrays_for_layout(schema, view, layout, ctx) for layout in [*shorter, *layouts]], ctx
    )
    # The shortest array has the least nesting.
    return _leaf_when_deep(st.one_of(strategies), strategies[0] if recursive and shorter else None)


def _layout_for(
    entries: list[jsonschema_rs.CanonicalSchema],
    rules: list[_ContainsRule],
    *,
    ends_after_prefix: bool,
    prefer_prefix: bool,
) -> _Layout | None:
    """Place each rule's matches, or `None` when no valid array has this layout."""
    entries = list(entries)
    placements = []
    exact_counts = all(rule.exact_counts for rule in rules)
    for rule in rules:
        placement = _RulePlacement(rule)
        appendable = rule.element is not None and not ends_after_prefix
        covered = [_accepts_all(rule.schema, entry) for entry in entries]
        for index, entry in enumerate(entries):
            if covered[index]:
                # Every value this position accepts matches the rule, so it counts as one match.
                entries[index] = _restricted_schema(entry, rule.schema) or entry
                placement.in_prefix += 1
                continue
            # Later positions match the rule anyway; restricting this one too may force a repeat in a unique array.
            ahead = sum(covered[index + 1 :])
            if placement.in_prefix + ahead < rule.minimum and (prefer_prefix or not appendable):
                # Required when nothing can be appended; otherwise it gives the shortest array.
                narrowed = _restricted_schema(entry, rule.schema)
                if narrowed is not None:
                    entries[index] = narrowed
                    placement.in_prefix += 1
                    continue
            if rule.maximum is not None:
                # A position that matches by chance could exceed `maxContains`.
                avoiding = _restricted_schema(entry, rule.schema, exclude=True)
                if avoiding is None:
                    exact_counts = False
                else:
                    entries[index] = avoiding
        placement.appended = max(0, rule.minimum - placement.in_prefix)
        if rule.maximum is not None and placement.in_prefix + placement.appended > rule.maximum:
            # More positions match the rule than `maxContains` allows, so no array is valid.
            return None
        if placement.appended and not appendable:
            return None
        placements.append(placement)
    return _Layout(entries, placements, exact_counts=exact_counts, ends_after_prefix=ends_after_prefix)


def _arrays_for_layout(
    schema: jsonschema_rs.CanonicalSchema,
    view: jsonschema_rs.canonical.ArrayView,
    layout: _Layout,
    ctx: StrategyContext,
) -> SearchStrategy[JsonValue]:
    """Arrays for one layout, built by joining its parts."""
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    minimum = view.min_items or 0
    max_items = _size_bound(view.max_items)
    fixed = _fixed_length(layout)
    if max_items is not None and max_items < fixed:
        # The fixed items alone exceed `maxItems`.
        return st.nothing()
    # Values for the positions after the fixed items, or `None` when nothing can follow them.
    tail: SearchStrategy[JsonValue] | None = None
    free_values = None
    nests = False
    if not layout.ends_after_prefix and max_items != fixed:
        (free, free_values), nests = _build_and_track_cycles(partial(_tail_values, view, layout.placements, ctx), ctx)
        # Skip while a `$ref` target is still being built: `is_empty` would evaluate a strategy that does not exist yet.
        if free is not st.nothing() and (ctx.building_cycle or not free.is_empty):
            tail = free
    if layout.ends_after_prefix:
        # The array ends after the prefix, so `minItems` must fit within it.
        if minimum > fixed:
            return st.nothing()
    elif tail is None:
        # Only rule matches can add length: first the items `minItems` still needs, then optional extras up to
        # `maxContains`.
        if not _append_to_reach_minimum(layout.placements, minimum - fixed, unique=all_distinct):
            return st.nothing()
        fixed = _fixed_length(layout)
        headroom = None if max_items is None else max_items - fixed
        for placement in layout.placements:
            room = _room(placement, unique=all_distinct)
            if placement.rule.element is None or not room:
                continue
            placement.extra = room if headroom is None else min(room, headroom)
            if headroom is not None:
                headroom -= placement.extra
    elif all_distinct and free_values is not None and minimum - fixed > len(free_values):
        # The tail has fewer distinct values than `minItems` needs; rule matches provide the rest.
        if not _append_to_reach_minimum(layout.placements, minimum - fixed - len(free_values), unique=all_distinct):
            return st.nothing()
        fixed = _fixed_length(layout)

    # Skip an empty prefix: an empty `st.tuples` still costs a draw.
    parts: list[SearchStrategy[Sequence[JsonValue]]] = []
    if layout.entries:
        entries = [from_schema(entry, ctx) for entry in layout.entries]
        # Copies of one value would repeat in a unique array.
        parts.append(st.tuples(*entries) if all_distinct else tuples_of(entries))
    parts.extend(
        _rule_matches(placement, ctx, unique=all_distinct)
        for placement in layout.placements
        if placement.appended or placement.extra
    )
    if tail is None:
        # No tail part: `st.lists` rejects a positive `max_size` when the item strategy is empty.
        return _array_from_parts(parts, unique=all_distinct, exact_counts=layout.exact_counts, schema=schema)
    min_size = max(0, minimum - fixed)
    kwargs: _SizeBounds = {"min_size": min_size}
    if max_items is not None:
        kwargs["max_size"] = max_items - fixed
    # `unique_by` keeps tail items distinct; the filter in `_array_from_parts` catches duplicates across parts.
    drawn = _items(tail, kwargs, unique=all_distinct)
    if nests and min_size != kwargs.get("max_size"):
        # Every tail item above the minimum adds another nesting level.
        drawn = _LeafWhenDeep(drawn, _items(tail, {"min_size": min_size, "max_size": min_size}, unique=all_distinct))
    if max_items is not None and ctx.building_cycle:
        drawn = _ListsOrEmpty(tail, drawn)
    parts.append(drawn)
    return _array_from_parts(parts, unique=all_distinct, exact_counts=layout.exact_counts, schema=schema)


def _fixed_length(layout: _Layout) -> int:
    """How many positions the layout fixes before the tail."""
    return len(layout.entries) + sum(placement.appended for placement in layout.placements)


def _prefix_counts(layout: _Layout) -> list[int]:
    """How many prefix positions match each rule, in rule order."""
    return [placement.in_prefix for placement in layout.placements]


def _array_from_parts(
    parts: list[SearchStrategy[Sequence[JsonValue]]],
    *,
    unique: bool,
    exact_counts: bool,
    schema: jsonschema_rs.CanonicalSchema,
) -> SearchStrategy[JsonValue]:
    """One array made by joining the parts."""
    drawn: SearchStrategy = st.tuples(*parts)
    if unique:
        drawn = drawn.filter(_parts_unique)
    strategy: SearchStrategy[JsonValue] = drawn.map(_join_parts)
    if not exact_counts:
        # Some position could not be restricted away from a rule with `maxContains`, so the full schema checks the final
        # match count. Generated arrays are built to pass, so this rarely rejects.
        strategy = strategy.filter(_validator(schema))
    return strategy


def _merged_rules(rules: list[_ContainsRule], items: jsonschema_rs.CanonicalSchema | None) -> list[_ContainsRule]:
    """Rules that one item can satisfy together, merged into one."""
    merged: list[_ContainsRule] = []
    for rule in rules:
        for position, other in enumerate(merged):
            # `maxContains` counts matches of the original rule, which a merged rule would no longer track.
            if rule.minimum == other.minimum == 1 and rule.maximum is None and other.maximum is None:
                combined = _restricted_schema(other.schema, rule.schema)
                # The merged rule can be satisfiable alone and still share no value with `items`.
                if combined is not None and (items is None or _restricted_schema(items, combined) is not None):
                    merged[position] = replace(other, schema=combined)
                    break
            # A wider rule without `maxContains` and with no larger `minContains` is satisfied by the stricter rule's
            # matches.
            if rule.maximum is None and rule.minimum <= other.minimum and _accepts_all(rule.schema, other.schema):
                break
            if other.maximum is None and other.minimum <= rule.minimum and _accepts_all(other.schema, rule.schema):
                merged[position] = rule
                break
        else:
            merged.append(rule)
    return merged


def _distinct_prefix_length(entries: list[jsonschema_rs.CanonicalSchema], rules: list[_ContainsRule]) -> int:
    """How many prefix positions can hold distinct values."""
    limit = len(entries)
    values = [_finite_values(entry) for entry in entries]
    while limit and not _all_distinct_possible(
        [(entry, 1) for entry in values[:limit]] + _needs_after_prefix(values[:limit], rules)
    ):
        limit -= 1
    return limit


def _needs_after_prefix(values: list[frozenset[object] | None], rules: list[_ContainsRule]) -> list[Need]:
    """How many more distinct values each rule needs after the prefix positions that already match it."""
    needs: list[Need] = []
    for rule in rules:
        if rule.allowed_values is None:
            needs.append((None, rule.minimum))
            continue
        # A position whose values are all allowed by the rule always matches it. This check can miss matches; that only
        # makes the array shorter.
        in_prefix = sum(1 for entry in values if entry is not None and entry <= rule.allowed_values)
        needs.append((rule.allowed_values, max(0, rule.minimum - in_prefix)))
    return needs


def _all_distinct_possible(needs: list[Need]) -> bool:
    """Whether every position can get a different value."""
    # Only listed values can force a repeat. Values are assigned to positions one by one, because counting all values
    # together misses cases like `{1} {1} {2,3}`: three values for three positions, but the first two need the same one.
    units = [values for values, count in needs if values is not None for _ in range(count)]
    universe = {value for values in units for value in values}
    if len(units) > 16 or len(universe) > 64:
        # Too large to check cheaply; generation finds out.
        return True
    owner: dict[object, int] = {}

    def assign(unit: int, seen: set[object]) -> bool:
        for value in sorted(units[unit] - seen, key=repr):
            seen.add(value)
            if value not in owner or assign(owner[value], seen):
                owner[value] = unit
                return True
        return False

    return all(assign(unit, set()) for unit in range(len(units)))


def _append_to_reach_minimum(placements: list[_RulePlacement], missing: int, *, unique: bool) -> bool:
    """Append more rule matches to reach `minItems`, up to each rule's limit."""
    for placement in placements:
        if missing <= 0:
            break
        # A rule with no matching values cannot add items; the other rules may still fill the gap.
        if placement.rule.element is None:
            continue
        room = _room(placement, unique=unique)
        take = missing if room is None else min(missing, room)
        placement.appended += take
        missing -= take
    return missing <= 0


def _room(placement: _RulePlacement, *, unique: bool) -> int | None:
    """How many more matches of this rule fit, or `None` when there is no limit."""
    rule = placement.rule
    taken = placement.in_prefix + placement.appended
    room = None if rule.maximum is None else rule.maximum - taken
    if unique and rule.allowed_values is not None:
        # In a unique array, matches are also limited by the number of allowed values.
        left = len(rule.allowed_values) - taken
        room = left if room is None else min(room, left)
    return room


def _matching_values(
    items: jsonschema_rs.CanonicalSchema | None,
    rule: jsonschema_rs.CanonicalSchema,
    avoid: list[jsonschema_rs.CanonicalSchema],
    ctx: StrategyContext,
) -> tuple[SearchStrategy[JsonValue] | None, bool]:
    """Values valid against `items` and the rule, and whether they never match any schema in `avoid`."""
    exact_counts = not avoid
    try:
        schema = _overlap_with(items, rule)
    except canonical.UnsupportedResult:
        # No schema describes the overlap, so the rule filters the items instead.
        return _element(items, ctx).filter(_validator(rule)), exact_counts
    if schema.satisfiability() is canonical.Satisfiability.NO:
        return None, True
    outside_avoid: jsonschema_rs.CanonicalSchema | None = schema
    for other in avoid:
        outside_avoid = None if outside_avoid is None else _restricted_schema(outside_avoid, other, exclude=True)
    declined: UnsupportedRegexPattern | None = None
    if outside_avoid is not None:
        try:
            return from_schema(outside_avoid, ctx), True
        except UnsupportedRegexPattern as exc:
            declined = exc
        except UNSUPPORTED_SCHEMA_ERRORS:
            pass
    try:
        return from_schema(schema, ctx), exact_counts
    except UnsupportedRegexPattern as exc:
        declined = exc
    except UNSUPPORTED_SCHEMA_ERRORS:
        pass
    if declined is not None:
        # No generated value can match the rule, so a filter for it would never pass.
        raise declined
    # The overlap has no supported strategy, so the rule filters values from `items`.
    return _element(items, ctx).filter(_validator(rule)), exact_counts


def _tail_values(
    view: jsonschema_rs.canonical.ArrayView, placements: list[_RulePlacement], ctx: StrategyContext
) -> tuple[SearchStrategy[JsonValue], frozenset[object] | None]:
    """Values `items` allows that match no rule with `maxContains`, and those values when they are listed."""
    bounded = [placement.rule.schema for placement in placements if placement.rule.maximum is not None]
    if not bounded:
        values = None if view.items is None else _finite_values(view.items)
        return _element(view.items, ctx), values
    # Tail values that cannot match keep `maxContains` exact without a filter.
    remaining = view.items
    for rule in bounded:
        subtracted = _schema_without(remaining, rule)
        if subtracted is None:
            break
        remaining = subtracted
    else:
        # At least one rule has `maxContains`, so the loop assigned a schema.
        assert remaining is not None
        if isinstance(remaining.view(), canonical.FalseView):
            # The rules match every value `items` allows, so no tail value exists.
            return st.nothing(), None
        return from_schema(remaining, ctx), _finite_values(remaining)
    if any(_accepts_all(rule, view.items) for rule in bounded):
        # A rule accepts every `items` value, so the array has only rule matches.
        return st.nothing(), None
    # The remaining `items` schema has no supported strategy, so the rules become a filter.
    checks = [_validator(rule) for rule in bounded]
    return _element(view.items, ctx).filter(lambda value: not any(check(value) for check in checks)), None


# Small cache: layouts repeat few pairs. Schema equality includes definitions, so a cache hit is exact.
@lru_cache(maxsize=512)
def _accepts_all(rule: jsonschema_rs.CanonicalSchema, items: jsonschema_rs.CanonicalSchema | None) -> bool:
    """Whether the rule accepts every value `items` accepts."""
    if items is None:
        return isinstance(rule.view(), canonical.TrueView)
    # An unknown result counts as "no", which is the safe choice for layouts.
    return rule.covers(items) is canonical.Containment.YES


@lru_cache(maxsize=512)
def _restricted_schema(
    left: jsonschema_rs.CanonicalSchema, right: jsonschema_rs.CanonicalSchema, *, exclude: bool = False
) -> jsonschema_rs.CanonicalSchema | None:
    """`left` limited to values `right` accepts, or to values it rejects with `exclude`; `None` when no value is left."""
    try:
        schema = _schema_without(left, right) if exclude else _overlap_with(left, right)
    except canonical.UnsupportedResult:
        # No schema can express the result, so the caller keeps `left` unchanged.
        return None
    if schema is None or schema.satisfiability() is canonical.Satisfiability.NO:
        return None
    return schema


def _rule_matches(placement: _RulePlacement, ctx: StrategyContext, *, unique: bool) -> SearchStrategy[list[JsonValue]]:
    """All matches of one rule, as one list strategy instead of one strategy per position."""
    element = placement.rule.element
    # A placement only exists when the rule has matching values; `_layout_for` returns `None` otherwise.
    assert element is not None
    count = placement.appended
    # Skip while a `$ref` target is still being built: `is_empty` would evaluate a strategy that does not exist yet.
    if not ctx.building_cycle and element.is_empty:
        # Canonicalization missed a contradiction: no value matches the rule, so this layout has no valid array. Other
        # layouts or other branches may still work.
        return st.nothing()
    repeated = _items(element, {"min_size": count, "max_size": count + placement.extra}, unique=unique)
    try:
        repeated.validate()
    except InvalidArgument as exc:
        if unique and "distinct elements" in str(exc):
            # The rule allows fewer distinct values than `uniqueItems` needs, so no array fits this layout.
            return st.nothing()
        # `minContains` asks for more items than Hypothesis can generate in one value, and a shorter array would be
        # invalid.
        raise InvalidSchema(f"Cannot generate an array with {count} required elements") from exc
    return repeated


def _element(items: jsonschema_rs.CanonicalSchema | None, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    return _anything(ctx) if items is None else from_schema(items, ctx)


# The shared factory enables format checks and the same regex engine, so filters accept the same values as conformance
# checks.
@lru_cache(maxsize=4096)
def _validator(schema: jsonschema_rs.CanonicalSchema) -> Callable[[JsonValue], bool]:
    is_valid = build_validator_for(cast("JsonSchema", schema.to_json_schema())).is_valid

    def accepts(value: JsonValue) -> bool:
        # The validator raises an error on binary payloads.
        return is_valid(binary_as_text(value) if contains_binary(value) else value)

    return accepts


def _allowed_values(
    items: jsonschema_rs.CanonicalSchema | None, rule: jsonschema_rs.CanonicalSchema
) -> frozenset[object] | None:
    """The distinct values that match the rule and `items`, when the rule lists them."""
    view = rule.view()
    if isinstance(view, canonical.ConstView):
        raw = [cast("JsonValue", view.value)]
    elif isinstance(view, canonical.EnumView):
        raw = cast("list[JsonValue]", list(view.values))
    else:
        return None
    if items is not None:
        # An item must also be valid against `items`; drop listed values it rejects.
        accepts = _validator(items)
        raw = [value for value in raw if accepts(value)]
    return frozenset(json_identity(value) for value in raw)


@lru_cache(maxsize=512)
def _finite_values(schema: jsonschema_rs.CanonicalSchema) -> frozenset[object] | None:
    """The values this schema allows, as uniqueness keys, or `None` when it does not list them."""
    view = schema.view()
    if isinstance(view, canonical.ConstView):
        return frozenset({json_identity(cast("JsonValue", view.value))})
    if isinstance(view, canonical.EnumView):
        return frozenset(json_identity(value) for value in cast("list[JsonValue]", view.values))
    if isinstance(view, canonical.NumberView):
        return _integer_only_values(view)
    return None


def _integer_only_values(view: jsonschema_rs.canonical.NumberView) -> frozenset[object] | None:
    """The integers a `number` range allows when no float fits between its bounds and few enough of them exist."""
    if view.multiple_of or view.not_multiple_of or view.excludes_integers:
        return None
    if _representable_float_bounds(view) is not None:
        return None
    low = _lower_step(view.minimum, view.exclusive_minimum, Fraction(1))
    high = _upper_step(view.maximum, view.exclusive_maximum, Fraction(1))
    # Hypothesis turns integer ranges of up to 256 values into a fixed set and raises when `uniqueItems` needs more.
    if low is None or high is None or high - low > 255:
        return None
    return frozenset(json_identity(value) for value in range(low, high + 1))


def _minimum_contains(rule: jsonschema_rs.canonical.ContainsView) -> int:
    return 1 if rule.min_contains is None else rule.min_contains


def _overlap_with(
    left: jsonschema_rs.CanonicalSchema | None, right: jsonschema_rs.CanonicalSchema
) -> jsonschema_rs.CanonicalSchema:
    """One schema for the values both sides accept."""
    return right if left is None else left.intersect(right)


def _negated_schema(schema: jsonschema_rs.CanonicalSchema) -> jsonschema_rs.CanonicalSchema | None:
    """A schema for every value `schema` rejects, or `None` when no schema can express that."""
    try:
        negated = schema.negate()
    except canonical.CanonicalizationError:
        return None
    if _negation_failed(negated, schema):
        return None
    return negated


def _schema_without(
    left: jsonschema_rs.CanonicalSchema | None, right: jsonschema_rs.CanonicalSchema
) -> jsonschema_rs.CanonicalSchema | None:
    """`left` without the values `right` accepts, or `None` when no schema describes that."""
    negated = _negated_schema(right)
    if negated is None:
        return None
    try:
        return _overlap_with(left, negated)
    except canonical.UnsupportedResult:
        return None


def _join_parts(parts: tuple[Sequence[JsonValue], ...]) -> JsonValue:
    return [value for part in parts for value in part]


def _parts_unique(parts: tuple[Sequence[JsonValue], ...]) -> bool:
    # `unique_by` already made each part distinct; check only for duplicates across parts.
    seen: set[object] = set()
    for part in parts:
        keys = {json_identity(value) for value in part}
        if len(keys) != len(part) or keys & seen:
            return False
        seen |= keys
    return True


def _can_repeat(view: jsonschema_rs.canonical.ArrayView) -> bool:
    """Whether two positions accept a common value, which a repeated item needs."""
    max_items = _size_bound(view.max_items)
    positions: list[jsonschema_rs.CanonicalSchema | None] = list(
        view.prefix_items if max_items is None else view.prefix_items[:max_items]
    )
    # Two tail positions are enough to hold a repeated value.
    tail = 2 if max_items is None else min(2, max_items - len(positions))
    positions.extend([view.items] * tail)
    for index, left in enumerate(positions):
        for right in positions[index + 1 :]:
            # A position without a schema accepts a copy of any other value.
            if left is None or right is None or _may_overlap(left, right):
                return True
    return False


def _may_overlap(left: jsonschema_rs.CanonicalSchema, right: jsonschema_rs.CanonicalSchema) -> bool:
    """Whether the two schemas may accept a common value."""
    try:
        return left.intersect(right).satisfiability() is not canonical.Satisfiability.NO
    except canonical.UnsupportedResult:
        # No schema can express the overlap; the repeat filter decides.
        return True


def _with_valid_repeat(schema: jsonschema_rs.CanonicalSchema) -> Callable[[JsonValue], list[JsonValue] | None]:
    """Repeat an earlier item in a generated array, or return `None` when no repeat keeps it valid."""
    is_valid = _validator(schema)

    def repeat(value: JsonValue) -> list[JsonValue] | None:
        assert isinstance(value, list)
        if len({json_identity(item) for item in value}) < len(value):
            return value
        # Overwriting a later position keeps the length; appending a copy works when no position accepts the copy.
        overwritten = (
            [*value[:position], value[source], *value[position + 1 :]]
            for position in reversed(range(1, len(value)))
            for source in range(position)
        )
        appended = ([*value, item] for item in value)
        return next((candidate for candidate in chain(overwritten, appended) if is_valid(candidate)), None)

    return repeat


def _is_not_none(value: list[JsonValue] | None) -> bool:
    return value is not None


def _with_repeat(value: list[JsonValue]) -> list[JsonValue]:
    """The array, with one item repeated if all items differ."""
    # A repeat needs two items; the schema that asks for a repeat also requires at least two.
    assert len(value) >= 2
    seen = {json_identity(item) for item in value}
    if len(seen) < len(value):
        return value
    return [value[0], *value[:-1]]


def json_identity(value: JsonValue) -> object:
    """What `uniqueItems` counts as the same value."""
    # `True == 1` in Python, but `true` and `1` are different JSON values.
    if isinstance(value, bool):
        return ("boolean", value)
    # Numbers compare by value, so `1` and `1.0` are one element. Exact rationals, since rounding
    # to a float would merge distinct numbers that happen to share one.
    if isinstance(value, (int, float)):
        return ("number", json_number(value))
    # A binary payload stores its bytes outside the string, so compare the bytes; as strings, all payloads are equal.
    if isinstance(value, Binary):
        return ("binary", value.data)
    try:
        return ("json", canonical.json.to_string(value))
    except ValueError:
        # Containers with binary payloads are not JSON, so build their keys item by item.
        if isinstance(value, dict):
            return ("object", frozenset((key, json_identity(item)) for key, item in value.items()))
        if isinstance(value, list):
            return ("array", tuple(json_identity(item) for item in value))
        raise


def _object(view: jsonschema_rs.canonical.ObjectView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    if view.min_properties is not None and _size_bound(view.min_properties) is None:
        # No object can have that many properties.
        return st.nothing()
    # Every access to these attributes copies the whole collection.
    properties = view.properties
    required_names = view.required
    entries = {key: from_schema(entry, ctx) for key, entry in properties.items()}
    # Keys not listed in `properties` use `additionalProperties`, or take any value when it is absent.
    unnamed = _anything(ctx) if view.additional_properties is None else from_schema(view.additional_properties, ctx)
    value_for = _values_by_name(view, unnamed, ctx)
    # A key can be required without `properties` saying anything about its value.
    required = {key: entries[key] if key in entries else value_for(key) for key in required_names}
    # A property no value satisfies can only be absent, so it is never picked.
    optional: dict[str, SearchStrategy[JsonValue]] = {
        key: entry
        for key, entry in entries.items()
        if key not in required and properties[key].kind is not canonical.CanonicalKind.FALSE
    }
    known = set(properties) | set(required_names)
    names = None if view.property_names is None else _enumerated_names(view.property_names)
    if names is not None:
        # `propertyNames` lists every allowed name, so those names are the only optional keys. Sorted: set order differs
        # between processes, and replays need a stable draw order.
        optional.update({name: value_for(name) for name in sorted(names - set(required) - set(entries))})
        extra = None
    else:
        extra_names = _extra_names(view, ctx).filter(lambda key: key not in known)
        if view.pattern_properties:
            # The key name decides which `patternProperties` schemas apply, so generate the name first, then its value.
            extra = extra_names.flatmap(lambda name: st.tuples(st.just(name), value_for(name)))
        else:
            extra = st.tuples(extra_names, unnamed)
    max_properties = _size_bound(view.max_properties)
    minimum = view.min_properties or 0
    if view.violations:
        # Each violation adds one new key after the base object, so the base object gets size bounds reduced by that
        # many keys.
        minimum = max(0, minimum - len(view.violations))
        if max_properties is not None:
            max_properties -= len(view.violations)
            if max_properties < len(required):
                # A violation key is never a required key, so `maxProperties` must fit both. The canonical
                # satisfiability check does not account for this.
                return st.nothing()
    base = _keyed_object(required, optional, extra, minimum, max_properties)
    recursive = {key for key, entry in entries.items() if key in optional and entry.recursive}
    free = [*view.pattern_properties.values()]
    if view.additional_properties is not None:
        free.append(view.additional_properties)
    # Extra keys can be left out only when `minProperties` does not need them.
    free_recursive = extra is not None and minimum == 0 and any(from_schema(schema, ctx).recursive for schema in free)
    if recursive or free_recursive:
        shallow: dict[str, SearchStrategy[JsonValue]] = {
            key: entry for key, entry in optional.items() if key not in recursive
        }
        shallow_extra = None if free_recursive else extra
        # Without the recursive keys, the other keys must still reach `minProperties`.
        if shallow_extra is not None or len(required) + len(shallow) >= minimum:
            base = _LeafWhenDeep(base, _keyed_object(required, shallow, shallow_extra, minimum, max_properties))
    if not view.violations:
        return base
    entries_to_inject = [_violation_entry(violation, view, value_for, known, ctx) for violation in view.violations]
    return _with_violations(base, entries_to_inject)


def _keyed_object(
    required: dict[str, SearchStrategy[JsonValue]],
    optional: dict[str, SearchStrategy[JsonValue]],
    extra: SearchStrategy[tuple[str, JsonValue]] | None,
    minimum: int,
    max_properties: int | None,
) -> SearchStrategy[JsonValue]:
    """Every required key, some optional keys, and extra keys from `extra`."""
    # Sorted: set order differs between processes, and replays need a stable draw order.
    keys = sorted(optional)
    # Optional keys from the schema fill `minProperties` first; generated names fill only what remains.
    low = min(len(keys), max(0, minimum - len(required)))
    high = len(keys) if max_properties is None else min(len(keys), max_properties - len(required))
    # A coin flip per optional key would include half of them, and that grows at every nesting level. Built once here,
    # not once per generated value.
    picker = subsets_of(keys, min_size=low, max_size=high) if keys else None
    # One strategy per chosen key set, reused across draws; building one per value repeats Hypothesis' validation.
    object_for = lru_cache(maxsize=64)(partial(_fixed_object, required, optional))
    if extra is not None and minimum == 0 and max_properties is None:
        # No bound depends on the number of chosen keys, so the extra keys use one strategy built once. This is the most
        # common case.
        return st.tuples(_object_with_optional_keys(object_for, picker), _extra_entries(extra, 0, _EXTRA_KEYS)).map(
            lambda parts: {**parts[1], **parts[0]}
        )
    # With `minProperties` or `maxProperties`, the bounds depend on the chosen keys, so strategies are cached per bound
    # pair. The cache belongs to this strategy and is freed with it.
    collect = None if extra is None else lru_cache(maxsize=8)(partial(_extra_entries, extra))
    return _object_with_extra_keys(object_for, picker, collect, minimum, max_properties)


@lru_cache
def _string_schema(draft: int, pattern: str | None = None) -> jsonschema_rs.CanonicalSchema:
    """The canonical string schema for one draft, with `pattern` when given."""
    # Uses the same options as `builder.py`: `intersect` rejects schemas that disagree on whether `format` is validated.
    schema = {"type": "string"} if pattern is None else {"type": "string", "pattern": pattern}
    return jsonschema_rs.canonicalize(schema, draft=draft, pattern_options=FANCY_REGEX_OPTIONS, validate_formats=True)


def _violation_entry(
    violation: canonical.NameFailsView | canonical.UndeclaredValueFailsView | canonical.PatternValueFailsView,
    view: jsonschema_rs.canonical.ObjectView,
    value_for: Callable[[str], SearchStrategy[JsonValue]],
    known: set[str],
    ctx: StrategyContext,
) -> SearchStrategy[tuple[str, JsonValue]]:
    """One entry from `ObjectView.violations`, as a key/value pair added to the object last."""
    if isinstance(violation, canonical.NameFailsView):
        negated = _negated_schema(violation.schema)
        if negated is not None:
            key_schema = negated.intersect(_string_schema(ctx.root.draft))
            # The key is still in this object, so it must also match `propertyNames`.
            if view.property_names is not None:
                key_schema = key_schema.intersect(view.property_names)
            key = from_schema(key_schema, ctx).map(_key)
        else:
            allowed_key = _text(ctx) if view.property_names is None else from_schema(view.property_names, ctx).map(_key)
            key = _rejected_values(allowed_key, violation.schema)
        # A declared property name would also need that property's schema. A new key avoids this, but the added key
        # never reuses a declared name.
        key = key.filter(lambda candidate: candidate not in known)
        # `patternProperties` and `additionalProperties` still apply to the new key, so generate the name first, then
        # its value.
        return key.flatmap(lambda name: st.tuples(st.just(name), value_for(name)))
    if isinstance(violation, canonical.PatternValueFailsView):
        key_schema = _string_schema(ctx.root.draft, violation.pattern)
        # The key is still in this object, so it must also match `propertyNames`.
        if view.property_names is not None:
            key_schema = key_schema.intersect(view.property_names)
        key = from_schema(key_schema, ctx).map(_key).filter(lambda candidate: candidate not in known)
        # Other schemas for this key still apply, so take the value from them and filter out values the pattern schema
        # accepts.
        return key.flatmap(lambda name: st.tuples(st.just(name), _rejected_values(value_for(name), violation.schema)))
    names = frozenset(violation.names)
    # The validator decides which patterns match, so Python `re` and the validator cannot disagree here.
    matches = [_keyword_check("pattern", pattern) for pattern in (*violation.patterns, *view.pattern_properties)]
    # The key is still in this object, so it must also match `propertyNames`.
    drawn = _text(ctx) if view.property_names is None else from_schema(view.property_names, ctx).map(_key)
    key = drawn.filter(
        lambda candidate: (
            candidate not in names and candidate not in known and not any(match(candidate) for match in matches)
        )
    )
    negated = _negated_schema(violation.additional)
    if negated is None:
        allowed = _anything(ctx) if view.additional_properties is None else from_schema(view.additional_properties, ctx)
        return st.tuples(key, _rejected_values(allowed, violation.additional))
    if view.additional_properties is not None:
        negated = negated.intersect(view.additional_properties)
    return st.tuples(key, st.deferred(lambda: from_schema(negated, ctx)))


def _rejected_values(allowed: SearchStrategy[JsonT], schema: jsonschema_rs.CanonicalSchema) -> SearchStrategy[JsonT]:
    """Values from `allowed` that `schema` rejects, by filtering, when no schema describes the rejected values."""
    # `to_json_schema` keeps the draft, so keywords that only some drafts validate, like `contentEncoding`, are checked
    # the same way here.
    accepts = _validator(schema)
    return allowed.filter(lambda value: not accepts(value))


@st.composite
def _with_violations(
    draw: st.DrawFn, base: SearchStrategy[JsonValue], entries: list[SearchStrategy[tuple[str, JsonValue]]]
) -> JsonValue:
    """The base object plus one entry per violation, added last so nothing overwrites it."""
    drawn = draw(base)
    assert isinstance(drawn, dict), drawn
    result = dict(drawn)
    for entry in entries:
        # Each violation gets a new key; the size bounds assume this.
        key, value = draw(entry.filter(lambda pair: pair[0] not in result))
        result[key] = value
    return result


# Depth at which a recursive value always takes the leaf, leaving room below Hypothesis' depth limit for the leaf
# itself.
_LEAF_DEPTH = MAX_DEPTH * 3 // 5
# Below half of that depth, depth alone never selects the leaf, so deep values remain possible.
_LEAF_BIAS_START = _LEAF_DEPTH // 2
# Fraction of the size budget at which the leaf is certain; its chance grows with each choice, so wide values stay
# small.
_LEAF_SIZE = 1 / 8
# The full value is never certain, so shrinking can always replace a nested value with its leaf.
_MOST_LIKELY_FULL = 1 - 2**-20


class _LeafWhenDeep(st.SearchStrategy):
    """Values from `full`, or from `leaf`, which stops a recursive value from nesting further."""

    # Each level of a recursive value can add several more levels, so without a limit most draws hit the depth or size
    # limit and are discarded. The more depth or size a draw uses, the more likely the leaf.

    def __init__(self, full: SearchStrategy[JsonValue], leaf: SearchStrategy[JsonValue]) -> None:
        super().__init__()
        self.full = full
        self.leaf = leaf

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.full)

    def do_draw(self, data: ConjectureData) -> JsonValue:
        # Shrinking prefers `False`, so a shrunk value nests only as deep as needed.
        spent = max(
            (data.depth - _LEAF_BIAS_START) / (_LEAF_DEPTH - _LEAF_BIAS_START),
            data.length / (_LEAF_SIZE * data.max_length),
        )
        if self.leaf.is_empty or data.draw_boolean(min(_MOST_LIKELY_FULL, max(0.0, 1 - spent))):
            return data.draw(self.full)
        return data.draw(self.leaf)


def _leaf_when_deep(
    full: SearchStrategy[JsonValue], leaf: SearchStrategy[JsonValue] | None
) -> SearchStrategy[JsonValue]:
    return full if leaf is None else _LeafWhenDeep(full, leaf)


class _ExtraEntries(st.SearchStrategy):
    """Between `low` and `high` extra keys with their values."""

    # A recursive schema can reach these entries from inside them. Emptiness is checked together with the rest of the
    # cycle, not while building, which would enter the cycle again.

    def __init__(self, entries: SearchStrategy[tuple[str, JsonValue]], low: int, high: int) -> None:
        super().__init__()
        self.entries = entries
        self.low = low
        # Unique by `itemgetter(0)`, so a repeated key is rejected before its value is generated.
        self.collected = lists_of(entries, key=itemgetter(0), is_unique=True, min_size=low, max_size=high).map(dict)

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        # No key can be generated; with a minimum that is an error, otherwise there are no extra keys.
        return bool(self.low) and recur(self.entries)

    def do_draw(self, data: ConjectureData) -> dict[str, JsonValue]:
        if self.entries.is_empty:
            return {}
        return data.draw(self.collected)


def _extra_entries(
    entries: SearchStrategy[tuple[str, JsonValue]], low: int, high: int
) -> SearchStrategy[dict[str, JsonValue]]:
    if _drawable_size(low) is None:
        # No object can have that many properties.
        return st.nothing()
    return _ExtraEntries(entries, low, high)


def _extra_names(view: jsonschema_rs.canonical.ObjectView, ctx: StrategyContext) -> SearchStrategy[str]:
    """Names for keys the schema does not list."""
    alphabet = ctx.alphabet
    if view.property_names is not None:
        # Python `re` and the validator's engine disagree on constructs like `\d` (Unicode here, ASCII there),
        # so a drawn name is checked before it becomes a key.
        is_valid = _validator(view.property_names)
        return _allowed_names(from_schema(view.property_names, ctx).map(_key).filter(is_valid), alphabet)
    # Random text rarely matches a `patternProperties` regex, so the patterns also generate key names.
    sources = [_text(ctx, characters=alphabet.names_as_strategy(), min_size=alphabet.min_name_length)]
    for pattern in view.pattern_properties:
        compiled = _compiled_pattern(pattern)
        if compiled is not None:
            sources.append(
                _allowed_names(_from_pattern(pattern, compiled, ctx).filter(matches_pattern(pattern)), alphabet)
            )
    return st.one_of(sources)


def _allowed_names(names: SearchStrategy[str], alphabet: Alphabet) -> SearchStrategy[str]:
    if not alphabet.min_name_length and not alphabet.exclude_name_characters:
        return names
    return names.filter(alphabet.allows_name)


def _values_by_name(
    view: jsonschema_rs.canonical.ObjectView, unnamed: SearchStrategy[JsonValue], ctx: StrategyContext
) -> Callable[[str], SearchStrategy[JsonValue]]:
    """A function returning the value strategy for a property name, based on `patternProperties`."""
    # The validator's regex engine decides which patterns match a name; Python `re` could pick the wrong schema. Value
    # strategies are built now, so an unsupported schema fails while the caller can still use another strategy.
    patterns = [
        _PatternProperty(
            matches=make_validator_for({"type": "string", "pattern": pattern}).is_valid,
            values=from_schema(schema, ctx),
            schema=schema,
        )
        for pattern, schema in view.pattern_properties.items()
    ]
    cache: dict[tuple[int, ...], SearchStrategy[JsonValue]] = {}

    def value_for(name: str) -> SearchStrategy[JsonValue]:
        matched = tuple(index for index, pattern in enumerate(patterns) if pattern.matches(name))
        strategy = cache.get(matched)
        if strategy is None:
            strategy = cache[matched] = _pattern_values(matched, patterns, unnamed, ctx)
        return strategy

    return value_for


def _pattern_values(
    matched: tuple[int, ...],
    patterns: list[_PatternProperty],
    unnamed: SearchStrategy[JsonValue],
    ctx: StrategyContext,
) -> SearchStrategy[JsonValue]:
    # `additionalProperties` applies only to names no pattern matches.
    if not matched:
        return unnamed
    if len(matched) == 1:
        return patterns[matched[0]].values
    # A name matched by several patterns must be valid against all of their schemas.
    schemas = [patterns[index].schema for index in matched]
    try:
        return from_schema(_overlap(schemas), ctx)
    except jsonschema_rs.canonical.UnsupportedResult:
        # No schema can express the overlap: generate for one pattern and keep values the others accept.
        others = [_validator(schema) for schema in schemas[1:]]
        return patterns[matched[0]].values.filter(lambda value: all(is_valid(value) for is_valid in others))


def _fixed_object(
    required: dict[str, SearchStrategy[JsonValue]],
    optional: dict[str, SearchStrategy[JsonValue]],
    chosen: tuple[str, ...],
) -> SearchStrategy[dict[str, JsonValue]]:
    return dictionaries_of({**required, **{key: optional[key] for key in chosen}})


@st.composite
def _object_with_optional_keys(
    draw: st.DrawFn,
    object_for: Callable[[tuple[str, ...]], SearchStrategy[dict[str, JsonValue]]],
    picker: SearchStrategy[set[str]] | None,
) -> dict[str, JsonValue]:
    """Every required key, plus some optional keys."""
    chosen = draw(picker) if picker is not None else ()
    return draw(object_for(tuple(sorted(chosen))))


@st.composite
def _object_with_extra_keys(
    draw: st.DrawFn,
    object_for: Callable[[tuple[str, ...]], SearchStrategy[dict[str, JsonValue]]],
    picker: SearchStrategy[set[str]] | None,
    collect: Callable[[int, int], SearchStrategy[dict[str, JsonValue]]] | None,
    minimum: int,
    maximum: int | None,
) -> dict[str, JsonValue]:
    """Every required key, some optional keys, and extra keys when `minProperties` needs more."""
    chosen = draw(picker) if picker is not None else ()
    result = draw(object_for(tuple(sorted(chosen))))
    if collect is None:
        return result
    # The limit applies to keys above the minimum; limiting the total would force every object with a large minimum to
    # exactly that size.
    extra_low = max(0, minimum - len(result))
    extra_high = extra_low + _EXTRA_KEYS if maximum is None else min(extra_low + _EXTRA_KEYS, maximum - len(result))
    extra = draw(collect(extra_low, extra_high))
    return {**extra, **result}


def _key(name: JsonValue) -> str:
    """A generated property name, checked instead of cast."""
    # `property_names` applies to keys, so canonicalization keeps only string values.
    assert isinstance(name, str), name
    return name


def _enumerated_names(schema: jsonschema_rs.CanonicalSchema) -> set[str] | None:
    """The allowed property names when `propertyNames` lists them, or `None`."""
    view = schema.view()
    if isinstance(view, canonical.ConstView):
        names = {view.value}
    elif isinstance(view, canonical.EnumView):
        names = set(view.values)
    else:
        return None
    # Canonicalization drops listed values that are not strings.
    assert all(isinstance(name, str) for name in names)
    return cast("set[str]", names)


def _integer(view: jsonschema_rs.canonical.IntegerView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    multiple_of = _combined_multiple_of(view.multiple_of)
    excluded = _excluded_divisors(view.not_multiple_of)
    if _every_multiple_excluded(multiple_of or Fraction(1), excluded):
        return st.nothing()
    if multiple_of is None:
        strategy: SearchStrategy[JsonValue] = st.integers(min_value=view.minimum, max_value=view.maximum)
    else:
        # For `multipleOf: p/q` with `p` and `q` coprime, the integer multiples are the multiples of `p`.
        stride = multiple_of.numerator
        low = None if view.minimum is None else -(-view.minimum // stride)
        high = None if view.maximum is None else view.maximum // stride
        strategy = _steps(low, high).map(lambda step: step * stride)
    strategy = _without_divisors(strategy, excluded)
    if ctx.whole_floats:
        # `2.0` is the same integer as `2`, and a server that accepts only `2` rejects a value its schema allows. Plain
        # integers come first so failures shrink to them.
        return st.one_of(strategy, strategy.map(_as_whole_float))
    return strategy


# Above this magnitude a float cannot represent every integer, and the rounded value could fall outside the bounds.
_MAX_EXACT_FLOAT_INTEGER = 2**53


def _as_whole_float(value: JsonValue) -> JsonValue:
    assert isinstance(value, int)
    return float(value) if -_MAX_EXACT_FLOAT_INTEGER <= value <= _MAX_EXACT_FLOAT_INTEGER else value


def _excluded_divisors(values: list[Numeric]) -> list[Fraction]:
    # Exact fractions, for the same reason as in `_combined_multiple_of`.
    return [json_number(value) for value in values]


def _every_multiple_excluded(step: Fraction, excluded: list[Fraction]) -> bool:
    """Whether every multiple of `step` is also a multiple of an excluded divisor."""
    return any(step % divisor == 0 for divisor in excluded)


def _without_divisors(strategy: SearchStrategy[JsonValue], excluded: list[Fraction]) -> SearchStrategy[JsonValue]:
    if not excluded:
        return strategy

    def is_allowed(value: JsonValue) -> bool:
        exact = json_number(cast("int | float", value))
        return all(exact % divisor != 0 for divisor in excluded)

    return strategy.filter(is_allowed)


def _number(view: jsonschema_rs.canonical.NumberView) -> SearchStrategy[JsonValue]:
    excluded = _excluded_divisors(view.not_multiple_of)
    if view.excludes_integers:
        # Draft 4 can express "not an integer"; an excluded divisor of 1 means the same.
        excluded = [*excluded, Fraction(1)]
    multiple_of = _combined_multiple_of(view.multiple_of)
    if multiple_of is not None:
        if _every_multiple_excluded(multiple_of, excluded):
            return st.nothing()
        steps = _steps(
            _lower_step(view.minimum, view.exclusive_minimum, multiple_of),
            _upper_step(view.maximum, view.exclusive_maximum, multiple_of),
        )
        # A multiple that no float represents exactly rounds to a value that is not a multiple or is outside the bounds.
        is_valid = _multiple_of_check(view, multiple_of)
        strategy = steps.map(lambda step: _fraction_to_json_number(step * multiple_of)).filter(is_valid)
        return _without_divisors(strategy, excluded)

    bounds = _representable_float_bounds(view)
    if bounds is not None:
        float_low, float_high = bounds
        floats = st.floats(min_value=float_low, max_value=float_high, allow_nan=False, allow_infinity=False).map(
            lambda value: value or 0.0
        )
        return _without_divisors(floats, excluded)
    # No float fits within the bounds, so only integers remain.
    if _every_multiple_excluded(Fraction(1), excluded):
        return st.nothing()
    integers = _steps(
        _lower_step(view.minimum, view.exclusive_minimum, Fraction(1)),
        _upper_step(view.maximum, view.exclusive_maximum, Fraction(1)),
    )
    return _without_divisors(integers, excluded)


def _multiple_of_check(
    view: jsonschema_rs.canonical.NumberView, multiple_of: Fraction
) -> Callable[[int | float | _Unrepresentable], TypeGuard[int | float]]:
    """Accept a number only if every way of parsing it is valid."""
    minimum = None if view.minimum is None else json_number(view.minimum)
    maximum = None if view.maximum is None else json_number(view.maximum)
    exclusive_minimum = view.exclusive_minimum
    exclusive_maximum = view.exclusive_maximum

    def is_valid(value: int | float | _Unrepresentable) -> TypeGuard[int | float]:
        if value is _UNREPRESENTABLE:
            return False
        number = cast("int | float", value)
        exact = json_number(number)
        if exact % multiple_of != 0:
            return False
        for parsed in _parsed_values(number, exact):
            if minimum is not None and (parsed <= minimum if exclusive_minimum else parsed < minimum):
                return False
            if maximum is not None and (parsed >= maximum if exclusive_maximum else parsed > maximum):
                return False
        return True

    return is_valid


def _parsed_values(value: int | float, exact: Fraction) -> tuple[Fraction, ...]:
    # A parser either keeps the exact decimal or converts it to an `f64`, and the validator does both: `f64` for bounds
    # that fit in an `i64`, the exact decimal for larger ones.
    return (exact,) if isinstance(value, int) else (exact, Fraction(value))


def _steps(low: int | None, high: int | None) -> SearchStrategy[int]:
    if low is not None and high is not None and low > high:
        # Canonical bounds come from float arithmetic; with exact fractions the range can be empty.
        return st.nothing()
    return st.integers(min_value=low, max_value=high)


def _lower_step(bound: Numeric | None, exclusive: bool, step_size: Fraction) -> int | None:
    if bound is None:
        return None
    quotient = _quotient(bound, step_size)
    return math.floor(quotient) + 1 if exclusive else math.ceil(quotient)


def _upper_step(bound: Numeric | None, exclusive: bool, step_size: Fraction) -> int | None:
    if bound is None:
        return None
    quotient = _quotient(bound, step_size)
    return math.ceil(quotient) - 1 if exclusive else math.floor(quotient)


def _quotient(bound: Numeric, step_size: Fraction) -> Fraction:
    return json_number(bound) / step_size


def _fraction_to_json_number(value: Fraction) -> int | float | _Unrepresentable:
    if value.denominator == 1:
        return value.numerator
    try:
        return float(value)
    except OverflowError:
        # Whole multiples are returned as exact integers; fractional ones need a float, and this one is too large.
        return _UNREPRESENTABLE


def _representable_float_bounds(
    view: jsonschema_rs.canonical.NumberView,
) -> tuple[float | None, float | None] | None:
    low = None
    if view.minimum is not None:
        if view.minimum > sys.float_info.max:
            return None
        if view.minimum >= -sys.float_info.max:
            low = float(view.minimum)
            # An exclusive bound excludes its own float value; an inclusive one excludes it only when rounding put it
            # below the bound.
            minimum = json_number(view.minimum)
            if view.exclusive_minimum or any(reading < minimum for reading in _parsed_values(low, json_number(low))):
                low = math.nextafter(low, math.inf)

    high = None
    if view.maximum is not None:
        if view.maximum < -sys.float_info.max:
            return None
        if view.maximum <= sys.float_info.max:
            high = float(view.maximum)
            maximum = json_number(view.maximum)
            if view.exclusive_maximum or any(reading > maximum for reading in _parsed_values(high, json_number(high))):
                high = math.nextafter(high, -math.inf)

    if low is not None and high is not None and low > high:
        return None
    if (low is not None and math.isinf(low)) or (high is not None and math.isinf(high)):
        # Moving past the largest float leaves the range; only integers satisfy the bound.
        return None
    return low, high


def _combined_multiple_of(values: list[Numeric]) -> Fraction | None:
    # Exact fractions: with floats, `step * 0.1` is not a multiple of `0.1` two times out of five. Several `multipleOf`
    # values allow exactly the multiples of their least common multiple.
    combined = None
    for value in values:
        candidate = json_number(value)
        if combined is None:
            combined = candidate
        else:
            combined = Fraction(
                math.lcm(combined.numerator, candidate.numerator),
                math.gcd(combined.denominator, candidate.denominator),
            )
    return combined


def _string(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    strategy = _unfiltered_strings(view, ctx)
    if view.excluded:
        excluded = frozenset(view.excluded)
        strategy = strategy.filter(lambda value: value not in excluded)
    # One `anyOf` checks all excluded formats and patterns: a string is excluded if it matches any of them.
    excluded_schemas = [
        {"type": "string", keyword: value}
        for keyword, values in (("format", view.excluded_formats), ("pattern", view.excluded_patterns))
        for value in values or ()
    ]
    if excluded_schemas:
        matches_excluded = make_validator(
            {"anyOf": excluded_schemas}, _VALIDATOR_BY_CANONICALIZE_DRAFT[ctx.root.draft]
        ).is_valid
        # A binary payload holds bytes, not a JSON string, so string keywords do not apply to it.
        strategy = strategy.filter(lambda value: contains_binary(value) or not matches_excluded(value))
    return strategy


# A pattern that is a single character class, so it excludes exactly the characters it lists.
_BARE_CHARACTER_CLASS = re.compile(r"\[\^?(?:[^\\\]]|\\.)+\]")


# Characters from the categories classes usually target. An inverted class that matches none of them is empty or too
# unusual to generate from; the filter still checks every value.
_SAMPLE_CHARACTERS = "a0 _\n#\xe9中"


def _inverted_class(pattern: str) -> str | None:
    """The inverted class for a single character class pattern, or `None` for any other pattern."""
    if _BARE_CHARACTER_CLASS.fullmatch(pattern) is None:
        return None
    flipped = f"[{pattern[2:]}" if pattern.startswith("[^") else f"[^{pattern[1:]}"
    try:
        compiled = re.compile(flipped)
    except re.error:
        return None
    return flipped if any(compiled.fullmatch(character) for character in _SAMPLE_CHARACTERS) else None


def _allowed_characters(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[str]:
    """Characters that no excluded pattern matches, so generation does not rely on the filter."""
    characters = ctx.alphabet.as_strategy()
    for pattern in view.excluded_patterns:
        allowed = _inverted_class(pattern)
        if allowed is not None:
            # One class is enough to limit the alphabet; the filter in `_string` still handles the other excluded
            # patterns.
            narrowed = st.from_regex(allowed, fullmatch=True, alphabet=characters)
            try:
                narrowed.validate()
            except InvalidArgument:
                # No character in the alphabet matches this class; the filter still handles it.
                continue
            return narrowed
    return characters


def _unfiltered_strings(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    if view.min_length is not None and view.min_length > MAX_STRING_LENGTH:
        # No string can be that long.
        return st.nothing()
    if view.content_media_types or view.content_encodings or view.encoded_contents:
        return _content_string(view, ctx)
    # A format without a generator is only an annotation and does not limit the strings.
    known = [name for name in view.formats if name in ctx.formats]
    if known:
        usable_patterns = [pattern for pattern in view.patterns if _compiled_pattern(pattern) is not None]
        sources = [source for name in known if (source := _format_values(name, view, ctx)) is not None]
        # When the pattern is stricter than the format, few format values match, so the pattern generates when they
        # fail. This works only for formats the validator checks, so it can confirm pattern values.
        if usable_patterns and sources and all(name in _CHECKED_FORMATS for name in known):
            return _format_or_pattern(
                st.one_of(sources),
                _string_check(known, view),
                st.one_of([_filtered_pattern_values(pattern, known, view, ctx) for pattern in usable_patterns]),
            )
        # One format generates and the others filter. Which pair works depends on the value, so each format gets a
        # branch, and branches that never pass reject their values.
        return st.one_of(
            [_filtered_format_values(name, [other for other in known if other != name], view, ctx) for name in known]
        )
    if not view.patterns:
        # No pattern limits the characters, so a long value can be padded.
        max_length = _size_bound(view.max_length)
        characters = _allowed_characters(view, ctx)
        if view.min_length is not None and view.min_length >= _PADDED_TEXT_THRESHOLD:
            return _padded_text(ctx, view.min_length, max_length, characters)
        kwargs: dict[str, int] = {}
        if view.min_length is not None:
            kwargs["min_size"] = view.min_length
        if max_length is not None:
            kwargs["max_size"] = max_length
        return _text(ctx, characters=characters, **kwargs)
    if view.max_length is not None and any(
        pattern_length_bounds(python_pattern(pattern) or pattern)[0] > view.max_length for pattern in view.patterns
    ):
        # Every value must contain a match of each pattern, and one match is longer than `maxLength`. Returning nothing
        # now avoids a filter that never passes.
        return st.nothing()
    usable_patterns = [pattern for pattern in view.patterns if _compiled_pattern(pattern) is not None]
    if not usable_patterns:
        # No pattern can be translated to Python `re`, for example a Unicode script with no known ranges. Report the
        # pattern so the user can change it.
        raise UnsupportedRegexPattern.from_pattern(view.patterns[0])
    strategies = [
        _from_one_pattern(pattern, [other for other in view.patterns if other != pattern], view, ctx)
        for pattern in usable_patterns
    ]
    if len(usable_patterns) > 1:
        strategies.append(_all_patterns_joined(usable_patterns, view, ctx))
    return st.one_of(strategies)


# Hypothesis indexes every generated value, and for a string the index has one digit per character. With `minLength` in
# the thousands, this costs more than generating the string.
_PADDED_TEXT_THRESHOLD = 256
_PADDED_TEXT_HEAD = 16
# How many characters a padded value may have above `minLength`; `minLength` itself is the interesting length.
_PADDED_TEXT_EXTRA_LENGTH = 8


def _padded_text(
    ctx: StrategyContext, min_length: int, max_length: int | None, characters: SearchStrategy[str]
) -> SearchStrategy[str]:
    """A short random start followed by one repeated character, cut to the generated length."""
    maximum = min_length + _PADDED_TEXT_EXTRA_LENGTH
    if max_length is not None:
        maximum = min(maximum, max_length)
    strategy = st.tuples(
        st.integers(min_length, maximum), _text(ctx, characters=characters, max_size=_PADDED_TEXT_HEAD), characters
    ).map(lambda parts: (parts[1] + parts[2] * parts[0])[: parts[0]])
    # The padding character ends the value, and also starts it when the random start is empty.
    return _surrounding_whitespace_check(strategy, ctx.alphabet)


def _content_string(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """Generate the decoded value, encode it, then check every content keyword on the result."""
    if view.encoded_contents:
        media_types = [view.encoded_contents[0].media_type]
        encodings = [view.encoded_contents[0].encoding]
    else:
        media_types = view.content_media_types
        # Both lists apply to the string as written, so JSON text is not encoded.
        encodings = [] if "application/json" in media_types else view.content_encodings
    strategy = _anything(ctx).map(json.dumps) if "application/json" in media_types else _text(ctx)
    if "base64" in encodings:
        strategy = strategy.map(_base64_text)
    checks = [{"contentMediaType": media_type} for media_type in view.content_media_types]
    checks.extend({"contentEncoding": encoding} for encoding in view.content_encodings)
    checks.extend(
        {"contentEncoding": content.encoding, "contentMediaType": content.media_type}
        for content in view.encoded_contents
    )
    for keywords in checks:
        strategy = strategy.filter(_content_check(ctx, keywords))
    for pattern in view.patterns:
        strategy = strategy.filter(_keyword_check("pattern", pattern))
    return _within_length(strategy, view)


def _base64_text(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _content_check(ctx: StrategyContext, keywords: dict[str, str]) -> Callable[[JsonValue], bool]:
    # Only some drafts validate content keywords, so the check uses the document's draft.
    return make_validator({"type": "string", **keywords}, _VALIDATOR_BY_CANONICALIZE_DRAFT[ctx.root.draft]).is_valid


def _from_pattern(pattern: str, compiled: re.Pattern[str], ctx: StrategyContext) -> SearchStrategy[str]:
    """Values the pattern matches, using as much of the alphabet as the pattern allows."""
    shortened = shorten_long_repeats(compiled)
    if shortened.missing:
        return _from_pattern(pattern, shortened.compiled, ctx).map(shortened.lengthen)
    negated = negated_properties(pattern)
    if negated is not None:
        narrowed = replace(ctx.alphabet, negated=negated).as_strategy()
        strategy = st.from_regex(compiled, alphabet=unwrap_strategies(narrowed))  # type: ignore[no-untyped-call]
        try:
            strategy.validate()
            return unwrap_strategies(strategy)  # type: ignore[no-untyped-call]
        except InvalidArgument:
            # The pattern needs one of these characters elsewhere, as in `^\p{Hiragana}\P{L}$`.
            pass
    # Unwrap the lazy alphabet, which builds Unicode-wide regex classes twice; Hypothesis leaves this helper untyped.
    characters = unwrap_strategies(ctx.alphabet.as_strategy())  # type: ignore[no-untyped-call]
    # A pattern is a search, so the value may have anything around the match. With full matches only, `^x` would give
    # one string and `propertyNames` would get no distinct keys.
    strategy = st.from_regex(compiled, alphabet=characters)
    try:
        strategy.validate()
        # Return the built strategy, so filters added on top reuse its regex instead of building it again.
        return unwrap_strategies(strategy)  # type: ignore[no-untyped-call]
    except InvalidArgument:
        pass
    # The validator reads the pattern as ASCII, which makes characters above that range impossible to generate. A
    # Unicode reading of the same pattern generates them, and the ASCII one still filters.
    wider = re.compile(compiled.pattern)
    strategy = st.from_regex(wider, alphabet=characters)
    try:
        strategy.validate()
        return unwrap_strategies(strategy).filter(compiled.search)  # type: ignore[no-untyped-call]
    except InvalidArgument:
        pass
    # The alphabet excludes every character a class in the pattern lists. The schema is more important than the
    # alphabet, so generate without it; later steps report values they cannot send.
    strategy = st.from_regex(wider)
    try:
        strategy.validate()
    except InvalidArgument:
        # Every match needs a character nothing can be, such as `[]` or a surrogate escape, so no string matches.
        return st.nothing()
    return unwrap_strategies(strategy).filter(compiled.search)  # type: ignore[no-untyped-call]


def _from_one_pattern(
    pattern: str, others: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values generated from one pattern and filtered by the others."""
    compiled = _compiled_pattern(pattern)
    assert compiled is not None
    # Filtering by `minLength` would reject most short matches, especially inside arrays; adding the length to the
    # pattern generates valid lengths directly.
    bounded_pattern = update_quantifier(compiled.pattern, view.min_length, view.max_length)
    if bounded_pattern != compiled.pattern:
        compiled = _compiled_pattern(bounded_pattern)
        assert compiled is not None
    # Python `re` reads the pattern differently from the validator, so the validator decides which values are valid.
    strategy = _from_pattern(pattern, compiled, ctx).filter(_keyword_check("pattern", pattern))
    for other in others:
        strategy = strategy.filter(_keyword_check("pattern", other))
    # The length is already in the pattern where possible; this filter guarantees it.
    return _within_length(strategy, view)


def _all_patterns_joined(
    usable_patterns: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """One match of every pattern, joined in any order, so the value contains all of them."""
    # Values from a pattern anchored at the start rarely match one anchored at the end, so filtering would use the whole
    # draw budget.
    parts = []
    for pattern in usable_patterns:
        compiled = _compiled_pattern(pattern)
        assert compiled is not None
        parts.append(_from_pattern(pattern, compiled, ctx))
    strategy = st.tuples(*parts).flatmap(st.permutations).map("".join)
    for pattern in view.patterns:
        strategy = strategy.filter(_keyword_check("pattern", pattern))
    return _within_length(strategy, view)


_CHECKED_FORMATS = VALIDATED_FORMATS_BY_DRAFT[jsonschema_rs.Draft202012Validator]
# As many tries as a filtered format value gets before its draw is rejected.
_FORMAT_ATTEMPTS = 3


@st.composite
def _format_or_pattern(
    draw: st.DrawFn,
    formatted: SearchStrategy[JsonValue],
    accepts: Callable[[JsonValue], bool],
    pattern_driven: SearchStrategy[JsonValue],
) -> JsonValue:
    """A format value if one passes every check within a few tries, otherwise a value from a pattern."""
    # A loose pattern accepts most format values, a strict one almost none. Falling back, instead of splitting draws
    # between the two, avoids rejecting draws on the side that never works.
    for _ in range(_FORMAT_ATTEMPTS):
        value = draw(formatted)
        if accepts(value):
            return value
    return draw(pattern_driven)


def _string_check(formats: list[str], view: jsonschema_rs.canonical.StringView) -> Callable[[JsonValue], bool]:
    checks = [_keyword_check("format", name) for name in formats]
    checks.extend(_keyword_check("pattern", pattern) for pattern in view.patterns)
    within = _length_check(view)
    if within is not None:
        checks.append(within)
    return lambda value: all(check(value) for check in checks)


def _filtered_pattern_values(
    pattern: str, formats: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values generated from one pattern and filtered by the other patterns and every format."""
    strategy = _from_one_pattern(pattern, [other for other in view.patterns if other != pattern], view, ctx)
    for name in formats:
        strategy = strategy.filter(_keyword_check("format", name))
    return strategy


def _filtered_format_values(
    name: str, others: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values from the generator for format `name`, filtered by the other string keywords."""
    strategy = _format_values(name, view, ctx)
    if strategy is None:
        return st.nothing()
    for other in others:
        strategy = strategy.filter(_keyword_check("format", other))
    for pattern in view.patterns:
        # A format generator cannot target a pattern, so filter by it.
        strategy = strategy.filter(_keyword_check("pattern", pattern))
    return _within_length(strategy, view)


def _format_values(
    name: str, view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[str] | None:
    """The generator for format `name`, limited to the length range when possible; `None` means no value fits."""
    lengths = ctx.format_lengths.get(name)
    if lengths is None or (view.min_length is None and view.max_length is None):
        return ctx.formats[name]
    low = view.min_length or 0
    high = math.inf if view.max_length is None else view.max_length
    # Every value it generates is already within the length range.
    if low <= lengths.shortest and lengths.longest <= high:
        return ctx.formats[name]
    # The length-limited generator handles the range, including when no value fits.
    if lengths.within is not None:
        return lengths.within(low, high)
    return ctx.formats[name] if lengths.allows(low, high) else None


# The validator checks the keyword, so `\p{L}` patterns and formats filter exactly; a format without a checker accepts
# everything, as in the validator.
@lru_cache(maxsize=512)
def _keyword_check(keyword: str, value: str) -> Callable[[JsonValue], bool]:
    matcher = pattern_matcher(value) if keyword == "pattern" else None
    is_valid: Callable[[JsonValue], bool]
    if matcher is not None:
        # Reuses the compiled pattern instead of compiling another validator.
        def matches(drawn: JsonValue) -> bool:
            return isinstance(drawn, str) and matcher(drawn)

        is_valid = matches
    else:
        is_valid = make_validator_for({"type": "string", keyword: value}).is_valid

    def check(drawn: JsonValue) -> bool:
        # A binary payload holds bytes, not a JSON string, so the keyword does not apply.
        return contains_binary(drawn) or is_valid(drawn)

    return check


def _within_length(
    strategy: SearchStrategy[JsonValue], view: jsonschema_rs.canonical.StringView
) -> SearchStrategy[JsonValue]:
    check = _length_check(view)
    if check is None:
        return strategy
    return strategy.filter(check)


def _length_check(view: jsonschema_rs.canonical.StringView) -> Callable[[JsonValue], bool] | None:
    if view.min_length is None and view.max_length is None:
        return None
    low = view.min_length or 0
    high = math.inf if view.max_length is None else view.max_length

    def check(value: JsonValue) -> bool:
        # A binary payload stores its bytes outside the string, so its length is the byte count.
        if isinstance(value, Binary):
            return low <= len(value.data) <= high
        return contains_binary(value) or low <= len(cast("str", value)) <= high

    return check


def _anything(ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    return _anything_for(ctx.alphabet)


@lru_cache
def _anything_for(alphabet: Alphabet) -> SearchStrategy[JsonValue]:
    # Depends only on the alphabet, so it is cached.
    text = _surrounding_whitespace_check(st.text(alphabet=alphabet.as_strategy()), alphabet)
    scalar = (
        st.none()
        | st.booleans()
        | st.integers()
        | st.floats(allow_nan=False, allow_infinity=False).map(lambda x: x or 0.0)
        | text
    )
    return _SmallJson(scalar, text)


# Scalars in one value for an unconstrained schema.
_SMALL_JSON_LEAVES = 5
# Items in one array or object.
_SMALL_JSON_ITEMS = 3
# Nesting levels below the top value.
_SMALL_JSON_LEVELS = 3
# Chance to add one more item: an average of 1.5 items per container.
_SMALL_JSON_MORE = 0.69


class _SmallJson(st.SearchStrategy):
    """Any JSON value with small containers and at most `_SMALL_JSON_LEAVES` scalars, to keep draws cheap."""

    # Containers stop growing once the scalar budget is spent, so no draw is discarded for being too large.

    def __init__(self, scalar: SearchStrategy[JsonValue], key: SearchStrategy[str]) -> None:
        super().__init__()
        self.scalar = scalar
        self.key = key

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return False

    def do_draw(self, data: ConjectureData) -> JsonValue:
        return self._draw(data, _SMALL_JSON_LEVELS, [_SMALL_JSON_LEAVES])

    def _draw(self, data: ConjectureData, levels: int, budget: list[int]) -> JsonValue:
        # A scalar, or an array or an object at one of `levels` levels, all equally likely; items take a lower level.
        choice = data.draw_integer(0, 2 * levels) if levels else 0
        if choice == 0:
            budget[0] -= 1
            return data.draw(self.scalar)
        level = (choice + 1) // 2
        if choice % 2:
            items: list[JsonValue] = []
            while len(items) < _SMALL_JSON_ITEMS and budget[0] > 0 and data.draw_boolean(_SMALL_JSON_MORE):
                items.append(self._draw(data, level - 1, budget))
            return items
        entries: dict[str, JsonValue] = {}
        # A repeated key adds nothing; each item gets one try.
        for _ in range(_SMALL_JSON_ITEMS):
            if budget[0] == 0 or not data.draw_boolean(_SMALL_JSON_MORE):
                break
            key = data.draw(self.key)
            if key not in entries:
                entries[key] = self._draw(data, level - 1, budget)
        return entries


def _text(ctx: StrategyContext, *, characters: SearchStrategy[str] | None = None, **kwargs: int) -> SearchStrategy[str]:
    strategy = st.text(alphabet=characters if characters is not None else ctx.alphabet.as_strategy(), **kwargs)
    return _surrounding_whitespace_check(strategy, ctx.alphabet)


def _surrounding_whitespace_check(strategy: SearchStrategy[str], alphabet: Alphabet) -> SearchStrategy[str]:
    """Reject strings that start or end with whitespace, right where they are generated."""
    if alphabet.allow_surrounding_whitespace:
        return strategy
    return strategy.filter(lambda value: not has_surrounding_whitespace(value))


# Checks for each JSON type name. `True == 1` in Python, but `true` is not a JSON number. A `TypedGroupView` over
# `integer` comes from Draft 4, where `1.0` is not an integer either.
_TYPE_CHECKS: dict[str, Callable[[JsonValue], bool]] = {
    "null": lambda value: value is None,
    "boolean": lambda value: isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "string": lambda value: isinstance(value, str),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


def _any_value_of_type(name: str, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    match name:
        case "null":
            return st.none()
        case "boolean":
            return st.booleans()
        case "integer":
            return st.integers()
        case "number":
            return st.floats(allow_nan=False, allow_infinity=False).map(lambda x: x or 0.0)
        case "string":
            return _text(ctx)
        case "array":
            return st.lists(_anything(ctx))
        case _:
            return st.dictionaries(_text(ctx), _anything(ctx))
