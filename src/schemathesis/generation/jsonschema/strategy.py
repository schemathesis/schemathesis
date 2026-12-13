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
from typing import TYPE_CHECKING, NamedTuple, TypedDict, TypeGuard, TypeVar, cast

import jsonschema_rs
from hypothesis import strategies as st
from hypothesis.errors import InvalidArgument
from hypothesis.internal.conjecture.data import MAX_DEPTH
from hypothesis.strategies._internal.deferred import DeferredStrategy
from hypothesis.strategies._internal.lazy import unwrap_strategies
from jsonschema_rs import canonical

from schemathesis.config import OutputConfig
from schemathesis.core import INTERNAL_BUFFER_SIZE, MAX_DRAWN_ARRAY_ITEMS, MAX_STRING_LENGTH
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
    normalize_regex,
    pattern_length_bounds,
    update_quantifier,
)
from schemathesis.core.output import truncate_json
from schemathesis.core.transforms import deepclone
from schemathesis.core.validation import has_surrounding_whitespace
from schemathesis.generation.jsonschema.context import Alphabet, StrategyContext
from schemathesis.transport.serialization import Binary, contains_binary

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from decimal import Decimal

    from hypothesis.internal.conjecture.data import ConjectureData
    from hypothesis.strategies import SearchStrategy

    from schemathesis.core.jsonschema.types import JsonSchema, JsonValue

    # A bound arrives as `Decimal` when no float spells it back.
    Numeric = int | float | Decimal

    # Values a position or demand can draw from, and how many distinct ones it needs. `None` where
    # they cannot be counted, and so can never run out.
    Need = tuple[frozenset[object] | None, int]


# Any JSON value, kept as the narrower type a caller passes in.
JsonT = TypeVar("JsonT", bound="JsonValue")
T = TypeVar("T")

# Upper bound on properties drawn beyond the ones the schema names.
_EXTRA_KEYS = 5


class _SizeBounds(TypedDict, total=False):
    min_size: int
    max_size: int


_VALIDATOR_BY_CANONICALIZE_DRAFT = {draft: cls for cls, draft in CANONICALIZE_DRAFT_BY_VALIDATOR.items()}


def _compiled_pattern(pattern: str) -> re.Pattern[str] | None:
    """The pattern as Python reads it, translating property escapes the validator alone understands."""
    compiled = compile_ecma_pattern(pattern)
    if compiled is not None:
        return compiled
    translated = normalize_regex(pattern)
    if translated is None:
        return None
    # No `re.ASCII`: the translation spells properties out as ranges, and the flag would refuse every
    # non-ASCII one of them. The translation only comes back once it has compiled, so this cannot fail.
    return re.compile(anchor_end_of_string(translated))


def _countable(bound: int | None) -> int | None:
    """A size bound Hypothesis can be handed, or `None` when it runs past what a size can count."""
    # Sizes are averaged as floats, so a bound past this range fails the conversion before any check.
    return bound if bound is None or bound <= sys.maxsize else None


def _floor(bound: int | None) -> int | None:
    """A size floor a draw can reach, or `None` past the buffer one draw fits in."""
    return bound if bound is None or bound <= INTERNAL_BUFFER_SIZE else None


# What a builder raises when it cannot draw for a node, and a caller may route around it.
DECLINED = (UnsupportedSchema, UnsupportedRegexPattern)


class _Unrepresentable:
    """A grid point with no JSON number to carry it; the caller filters it out."""


# Not `None`: that is a JSON value in its own right, so a leak would read as a valid `null`.
_UNREPRESENTABLE = _Unrepresentable()


class _PatternProperty(NamedTuple):
    """One `patternProperties` entry: the names it claims, and the values it admits."""

    claims: Callable[[str], bool]
    values: SearchStrategy[JsonValue]
    schema: jsonschema_rs.CanonicalSchema


class _Node(DeferredStrategy):
    """One schema, named rather than spelled out."""

    # A schema reached from many places, or from itself, would otherwise spell out the same subtree at
    # every mention, growing what Hypothesis prints - a rejected filter, a failed draw - past any use.

    def __init__(self, strategy: SearchStrategy[JsonValue], kind: canonical.CanonicalKind, recursive: bool) -> None:
        super().__init__(lambda: strategy)
        self.kind = kind
        # Whether a value drawn here can lead back into a value still being built, and so nest without end.
        self.recursive = recursive

    def __repr__(self) -> str:
        return f"schema({self.kind.value})"


def from_schema(schema: jsonschema_rs.CanonicalSchema, ctx: StrategyContext) -> _Node:
    cached = ctx.cache.get(schema)
    if cached is None:
        strategy, recursive = _tracked(partial(_build, schema, ctx), ctx)
        cached = _Node(strategy, schema.kind, recursive)
        ctx.cache[schema] = cached
    elif cached.recursive:
        ctx.cyclic = True
    return cached


def _tracked(build: Callable[[], T], ctx: StrategyContext) -> tuple[T, bool]:
    """What `build` returns, and whether it led back into a value still being built."""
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
        return st.one_of([_bare_type(name, ctx) for name in view.types])
    if isinstance(view, canonical.TypedGroupView):
        # The node means "type is `type_name` *and* body"; canonicalization folds the type in, so the filter is a net.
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
    raise UnsupportedSchema.from_reason(f"this schema:\n\n{_displayed(schema)}")


def _displayed(schema: jsonschema_rs.CanonicalSchema) -> str:
    """The node as the user wrote it, short enough to read in an error."""
    raw = schema.to_json_schema()
    if isinstance(raw, dict):
        # Bundle scaffolding the user never wrote.
        raw = {key: value for key, value in raw.items() if key not in ("$schema", "$defs", "definitions")}
    return truncate_json(raw, config=OutputConfig())


def _any_of(view: jsonschema_rs.canonical.AnyOfView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """Values any of the branches admits."""
    strategies: list[_Node] = []
    declined: Exception | None = None
    for branch in view.branches:
        try:
            strategies.append(from_schema(branch, ctx))
        except DECLINED as exc:
            # A branch nothing can be drawn from is one alternative short, not a schema to give up on.
            declined = exc
    if not strategies:
        # Every alternative declined, so the last reason is the one worth reporting.
        assert declined is not None
        raise declined
    return _damped(st.one_of(strategies), _leaves(strategies, [strategy.recursive for strategy in strategies]))


def _leaves(
    strategies: Sequence[SearchStrategy[JsonValue]], recursive: Sequence[bool]
) -> SearchStrategy[JsonValue] | None:
    """The alternatives that end a recursive value, where some do and some do not."""
    leaves = [strategy for strategy, nests in zip(strategies, recursive, strict=True) if not nests]
    if not leaves or len(leaves) == len(strategies):
        return None
    return st.one_of(leaves)


def _target(schema: jsonschema_rs.CanonicalSchema, uri: str, ctx: StrategyContext) -> jsonschema_rs.CanonicalSchema:
    """The schema a pointer names."""
    # `#` is the one pointer with no definition behind it: it names the document itself.
    if uri == "#":
        return ctx.root
    target = schema.definition(uri)
    # Canonicalization refuses a pointer it cannot resolve, so the target is here.
    assert target is not None
    return target


def _reference(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ReferenceView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values admitted by the schema the pointer names."""
    target = _target(schema, view.uri, ctx)
    pending = ctx.pending.get(view.uri)
    if pending is not None:
        # A pointer back into what is still being built: a lazy placeholder lets a draw stop descending,
        # and every pointer to this target shares it, so Hypothesis sees the schema's cycle.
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
    """Values the barred schema rejects."""
    # A bar is left standing where what it bars is a pointer; following it gives something to complement.
    barred = view.schema
    barred_view = barred.view()
    if isinstance(barred_view, canonical.ReferenceView):
        barred = _target(barred, barred_view.uri, ctx)
    complement = _negated(barred)
    if complement is None:
        # No schema describes the rejected values, so the barred schema filters the draw instead. Only the
        # document can be filtered that way: below it, a pointer to `#` names something else.
        if schema != ctx.root:
            raise UnsupportedSchema.from_reason(
                f"`not` of this schema inside a property or array item:\n\n{_displayed(barred)}"
            )
        return _anything(ctx).filter(_validator(schema))
    complement_json = complement.to_json_schema()
    if _points_on(complement_json):
        # A pointer naming a carried definition reads against the complement; one naming the document
        # still means where the bar appeared, which the complement is not.
        if _names_document(complement_json):
            raise UnsupportedSchema.from_reason('`not` of a schema containing `"$ref": "#"`')
        # A bar reached back through its own complement names a value no finite draw settles on.
        if barred in ctx.complementing:
            raise UnsupportedSchema.from_reason("`not` of a recursive schema that refers back to itself")
        nested = StrategyContext(
            root=complement,
            alphabet=ctx.alphabet,
            formats=ctx.formats,
            format_lengths=ctx.format_lengths,
            complementing=ctx.complementing,
            whole_floats=ctx.whole_floats,
        )
        ctx.complementing.add(barred)
        try:
            strategy = from_schema(complement, nested)
        finally:
            ctx.complementing.discard(barred)
        ctx.cyclic = ctx.cyclic or nested.cyclic
        return strategy
    return from_schema(complement, ctx)


def _bars_its_input(complement: jsonschema_rs.CanonicalSchema, barred: jsonschema_rs.CanonicalSchema) -> bool:
    """Whether negation declined, handing back a bar over the very schema it was asked to complement."""
    view = complement.view()
    return isinstance(view, canonical.NotView) and view.schema == barred


def _points_on(schema: object) -> bool:
    """Whether the schema names a pointer outside the definitions it carries."""
    if isinstance(schema, dict):
        return "$ref" in schema or any(
            _points_on(value) for key, value in schema.items() if key not in ("$defs", "definitions")
        )
    return isinstance(schema, list) and any(_points_on(item) for item in schema)


def _names_document(schema: object) -> bool:
    """Whether the schema names the document itself, rather than a definition it carries."""
    if isinstance(schema, dict):
        return schema.get("$ref") == "#" or any(_names_document(value) for value in schema.values())
    return isinstance(schema, list) and any(_names_document(item) for item in schema)


def _all_of(view: jsonschema_rs.canonical.AllOfView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """Values every branch admits.

    Canonicalization leaves an `allOf` standing where a branch is a pointer, since folding would unroll its target.
    Following the pointers rebuilds the intersection branch by branch, until only pointers back into the value remain.
    """
    followed = []
    opened = []
    for branch in view.branches:
        branch_view = branch.view()
        if isinstance(branch_view, canonical.ReferenceView) and branch_view.uri not in ctx.following:
            ctx.following.add(branch_view.uri)
            opened.append(branch_view.uri)
            followed.append(_target(branch, branch_view.uri, ctx))
        else:
            followed.append(branch)
    try:
        if opened:
            try:
                intersection = _intersection(followed)
            except canonical.UnsupportedResult:
                pass
            else:
                # Still an `allOf` where a followed branch pointed on; the next round follows those.
                return from_schema(intersection, ctx)
        for index, branch in enumerate(followed):
            branch_view = branch.view()
            if isinstance(branch_view, canonical.OneOfView):
                # `allOf[X, oneOf[A, B]]` admits what `oneOf[allOf[X, A], allOf[X, B]]` admits; with X carried
                # into each branch, a draw need not land inside a branch by chance.
                rest = followed[:index] + followed[index + 1 :]
                try:
                    carried = [_intersection([*rest, sub]) for sub in branch_view.branches]
                except canonical.UnsupportedResult:
                    # No schema spells a branch with the rest carried in; the branches judge a draw below instead.
                    break
                return _exclusive(branch, [from_schema(sub, ctx) for sub in carried])
        # Every branch is a pointer back into the value being built, so the value comes from what they
        # name together. Meeting the same intersection again is the cycle, and a placeholder ends it.
        resolved = []
        for branch in followed:
            branch_view = branch.view()
            if isinstance(branch_view, canonical.ReferenceView):
                resolved.append(_target(branch, branch_view.uri, ctx))
            else:
                resolved.append(branch)
        try:
            merged: jsonschema_rs.CanonicalSchema | None = _intersection(resolved)
        except canonical.UnsupportedResult:
            merged = None
        if merged is not None and not isinstance(merged.view(), canonical.AllOfView):
            placeholder = ctx.folding.get(merged)
            if placeholder is not None:
                ctx.cyclic = True
                return placeholder
            ctx.folding[merged] = st.deferred(lambda: from_schema(merged, ctx))
            try:
                return from_schema(merged, ctx)
            finally:
                del ctx.folding[merged]
        # Nothing folded, or the intersection has no canonical form, so the value is only spelled by
        # the draw one branch drives and the rest judge.
        driver, *rest = followed
        strategy: SearchStrategy[JsonValue] = from_schema(driver, ctx)
        for other in rest:
            strategy = strategy.filter(_validator(other))
        return strategy
    finally:
        ctx.following.difference_update(opened)


def _one_of(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.OneOfView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values exactly one branch admits."""
    return _exclusive(schema, [from_schema(branch, ctx) for branch in view.branches])


def _exclusive(node: jsonschema_rs.CanonicalSchema, strategies: list[_Node]) -> SearchStrategy[JsonValue]:
    """Values from each strategy that no branch other than its own admits."""
    # A value its own branch drew already clears that branch, so "no other branch admits it" and
    # "exactly one branch admits it" are the same test - one validator for the node, not one per branch.
    exactly_one = _validator(node)
    filtered = [strategy.filter(exactly_one) for strategy in strategies]
    return _damped(st.one_of(filtered), _leaves(filtered, [strategy.recursive for strategy in strategies]))


def _intersection(branches: list[jsonschema_rs.CanonicalSchema]) -> jsonschema_rs.CanonicalSchema:
    """One schema admitting what every branch admits."""
    result = branches[0]
    for branch in branches[1:]:
        result = result.intersect(branch)
    return result


@dataclass(frozen=True, slots=True)
class _Demand:
    """One `contains` demand, together with what an array can draw to meet it."""

    schema: jsonschema_rs.CanonicalSchema
    minimum: int
    ceiling: int | None
    # Values meeting both the demand and `items`, or `None` when nothing appended can meet it.
    element: SearchStrategy[JsonValue] | None = None
    # The distinct values it can draw from, when they can be counted.
    supply: frozenset[object] | None = None
    # Whether the element provably stays off every other bounded demand.
    counted: bool = True


@dataclass(slots=True)
class _Placement:
    """How one demand's matches are spread over an array's positions."""

    demand: _Demand
    # Opening positions narrowed to meet the demand.
    carried: int = 0
    # Positions appended past the opening ones to meet the rest of it.
    placed: int = 0
    # Further appended positions it may take on where nothing else can fill them.
    slack: int = 0


@dataclass(slots=True)
class _Layout:
    """One assignment of every demand's matches to an array's positions."""

    # The opening positions, each narrowed towards or away from the demands.
    entries: list[jsonschema_rs.CanonicalSchema]
    placements: list[_Placement]
    # Whether every position's match count is one this steered rather than guessed.
    counted: bool
    # Whether the opening positions are the whole array, with nothing able to follow them.
    closed: bool


def _array(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ArrayView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    if view.min_items is not None and _floor(view.min_items) is None:
        # No array can be that long.
        return st.nothing()
    if view.prefix_items or view.contains:
        if view.distinctness is not canonical.Distinctness.SOME_REPEATED:
            return _with_fixed_elements(schema, view, ctx)
        if not _can_repeat(view):
            return st.nothing()
        return _with_fixed_elements(schema, view, ctx).map(_repeat_valid(schema)).filter(_is_drawn)
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    try:
        element = _element(view.items, ctx)
    except DECLINED:
        # Nothing fills a position, but an array that needs none of them is still a value.
        if view.min_items:
            raise
        return st.builds(list)
    kwargs: _SizeBounds = {}
    if view.min_items is not None:
        kwargs["min_size"] = view.min_items
    max_items = _countable(view.max_items)
    if max_items is not None:
        kwargs["max_size"] = max_items
    # `st.lists` refuses either bound over an element strategy drawing nothing, so the bounds are answered here;
    # skipped while a pointer target is still being built, where `is_empty` would force a strategy not there yet.
    if kwargs and not ctx.building_cycle and element.is_empty:
        # No position can be filled, so the empty array is the only value the bounds may allow.
        return st.nothing() if kwargs.get("min_size") else st.builds(list)
    floor = view.min_items or 0
    leaf = None
    if isinstance(element, _Node) and element.recursive and floor != max_items:
        # Every element past the floor nests another level.
        leaf = _sized_list(element, view.distinctness, {"min_size": floor, "max_size": floor})
    drawn = _damped(_sized_list(element, view.distinctness, kwargs), leaf)
    if all_distinct:
        return drawn
    if floor > MAX_DRAWN_ARRAY_ITEMS and (max_items is None or max_items >= floor):
        # Every element spends several choices, so a long floor can outgrow one draw; one element repeated never does.
        return st.one_of(element.map(lambda item: _tiled(item, floor)), drawn)
    return drawn


def _sized_list(
    element: SearchStrategy[JsonValue], distinctness: canonical.Distinctness, bounds: _SizeBounds
) -> SearchStrategy[JsonValue]:
    if distinctness is canonical.Distinctness.ALL_DISTINCT:
        return st.lists(element, unique_by=json_identity, **bounds)
    if distinctness is canonical.Distinctness.SOME_REPEATED:
        return st.lists(element, **bounds).map(_repeat_one)
    return st.lists(element, **bounds)


def _with_fixed_elements(
    schema: jsonschema_rs.CanonicalSchema, view: jsonschema_rs.canonical.ArrayView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """An array whose opening positions the schema names or demands, followed by free ones."""
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    max_items = _countable(view.max_items)
    # A schema past the length ceiling pins a position no array can have.
    entries = list(view.prefix_items if max_items is None else view.prefix_items[:max_items])
    demands = [_Demand(item.schema, _minimum_contains(item), item.max_contains) for item in view.contains]
    if all_distinct:
        # One element can meet several demands at once; folding those spares a unique array a repeat.
        demands = _merged(demands, view.items)
    # Placing the demanded elements beats filtering: `items` on its own may match rarely, or never.
    bounded = [demand.schema for demand in demands if demand.ceiling is not None]
    resolved = []
    for demand in demands:
        avoid = [other for other in bounded if other is not demand.schema]
        element, counted = _matching(view.items, demand.schema, avoid, ctx)
        supply = _supply(view.items, demand.schema) if all_distinct else None
        resolved.append(replace(demand, element=element, supply=supply, counted=counted))
    demands = resolved

    closed = False
    if all_distinct:
        # One element can count for several demands, and matches can always be appended, so a demand
        # only needs its own domain to hold enough distinct values.
        if any(demand.supply is not None and len(demand.supply) < demand.minimum for demand in demands):
            return st.nothing()
        limit = _distinct_limit(entries, demands)
        if limit < len(entries):
            # The prefix runs out of distinct values there, and the next position could take none.
            entries = entries[:limit]
            closed = True

    # Carrying a demand reaches the shortest array; appending keeps positions free to draw what they
    # admit. Neither dominates; `one_of` shrinks toward the first.
    candidates = [_laid_out(entries, demands, closed=closed, carry=True)]
    if entries:
        candidates.append(_laid_out(entries, demands, closed=closed, carry=False))
    layouts = [layout for layout in candidates if layout is not None]
    if len(layouts) == 2 and _carried(layouts[0]) == _carried(layouts[1]):
        # Nothing was carried that would otherwise have been appended, so the two coincide.
        layouts.pop()
    # Arrays shorter than the prefix are instances too whenever the truncation still carries every demand,
    # and the only ones when a position admits nothing.
    shorter = [
        layout
        for length in range(view.min_items or 0, len(entries))
        if (layout := _laid_out(entries[:length], demands, closed=True, carry=True)) is not None
    ]
    strategies, recursive = _tracked(
        lambda: [_from_layout(schema, view, layout, ctx) for layout in [*shorter, *layouts]], ctx
    )
    # The shortest array nests least.
    return _damped(st.one_of(strategies), strategies[0] if recursive and shorter else None)


def _laid_out(
    entries: list[jsonschema_rs.CanonicalSchema], demands: list[_Demand], *, closed: bool, carry: bool
) -> _Layout | None:
    """Assign each demand's matches to positions, or `None` when no array clears the schema this way."""
    entries = list(entries)
    placements = []
    counted = all(demand.counted for demand in demands)
    for demand in demands:
        placement = _Placement(demand)
        appendable = demand.element is not None and not closed
        covered = [_covers(demand.schema, entry) for entry in entries]
        for index, entry in enumerate(entries):
            if covered[index]:
                # Every value this position admits meets the demand, so it carries one.
                entries[index] = _narrowed(entry, demand.schema) or entry
                placement.carried += 1
                continue
            # Later positions meet the demand anyway; narrowing this one too may repeat a value a unique array has once.
            ahead = sum(covered[index + 1 :])
            if placement.carried + ahead < demand.minimum and (carry or not appendable):
                # The only way to meet it when nothing can be appended, the shortest array otherwise.
                narrowed = _narrowed(entry, demand.schema)
                if narrowed is not None:
                    entries[index] = narrowed
                    placement.carried += 1
                    continue
            if demand.ceiling is not None:
                # A position matching by chance would push the count past the ceiling.
                without = _narrowed(entry, demand.schema, negate=True)
                if without is None:
                    counted = False
                else:
                    entries[index] = without
        placement.placed = max(0, demand.minimum - placement.carried)
        if demand.ceiling is not None and placement.carried + placement.placed > demand.ceiling:
            # More positions meet the demand than it admits: no array clears this schema.
            return None
        if placement.placed and not appendable:
            return None
        placements.append(placement)
    return _Layout(entries, placements, counted=counted, closed=closed)


def _from_layout(
    schema: jsonschema_rs.CanonicalSchema,
    view: jsonschema_rs.canonical.ArrayView,
    layout: _Layout,
    ctx: StrategyContext,
) -> SearchStrategy[JsonValue]:
    """The arrays one layout admits, drawn as its parts laid end to end."""
    all_distinct = view.distinctness is canonical.Distinctness.ALL_DISTINCT
    minimum = view.min_items or 0
    max_items = _countable(view.max_items)
    fixed = _spelled_out(layout)
    if max_items is not None and max_items < fixed:
        # The spelled-out elements alone overflow the length ceiling.
        return st.nothing()
    # What the positions past the spelled-out ones draw from, or `None` when no value can follow them.
    tail: SearchStrategy[JsonValue] | None = None
    free_values = None
    nests = False
    if not layout.closed and max_items != fixed:
        (free, free_values), nests = _tracked(partial(_free, view, layout.placements, ctx), ctx)
        # Skipped while a pointer target is still being built, where `is_empty` would force a strategy not there yet.
        if free is not st.nothing() and (ctx.building_cycle or not free.is_empty):
            tail = free
    if layout.closed:
        # The opening positions are the whole array, so the lower size bound has to fall within them.
        if minimum > fixed:
            return st.nothing()
    elif tail is None:
        # The demanded elements carry the length: the shortfall first, then slack under the ceilings.
        if not _carry(layout.placements, minimum - fixed, unique=all_distinct):
            return st.nothing()
        fixed = _spelled_out(layout)
        headroom = None if max_items is None else max_items - fixed
        for placement in layout.placements:
            room = _room(placement, unique=all_distinct)
            if placement.demand.element is None or not room:
                continue
            placement.slack = room if headroom is None else min(room, headroom)
            if headroom is not None:
                headroom -= placement.slack
    elif all_distinct and free_values is not None and minimum - fixed > len(free_values):
        # The tail holds fewer distinct values than the floor asks; the demanded elements carry the rest.
        if not _carry(layout.placements, minimum - fixed - len(free_values), unique=all_distinct):
            return st.nothing()
        fixed = _spelled_out(layout)

    # No part for absent opening positions: an empty `st.tuples` still costs a draw.
    parts: list[SearchStrategy[Sequence[JsonValue]]] = []
    if layout.entries:
        parts.append(st.tuples(*[from_schema(entry, ctx) for entry in layout.entries]))
    parts.extend(
        _repeated(placement, ctx, unique=all_distinct)
        for placement in layout.placements
        if placement.placed or placement.slack
    )
    if tail is None:
        # No tail part: `st.lists` refuses a positive ceiling over an element strategy drawing nothing.
        return _joined(parts, unique=all_distinct, checked=layout.counted, schema=schema)
    floor = max(0, minimum - fixed)
    kwargs: _SizeBounds = {"min_size": floor}
    if max_items is not None:
        kwargs["max_size"] = max_items - fixed
    # `unique_by` settles the free positions; collisions across parts are left to the joined filter.
    unique_by = json_identity if all_distinct else None
    drawn = st.lists(tail, unique_by=unique_by, **kwargs)
    if nests and floor != kwargs.get("max_size"):
        # Every free position past the floor nests another level.
        drawn = _Damped(drawn, st.lists(tail, unique_by=unique_by, min_size=floor, max_size=floor))
    parts.append(drawn)
    return _joined(parts, unique=all_distinct, checked=layout.counted, schema=schema)


def _spelled_out(layout: _Layout) -> int:
    """How many positions the layout names outright, before any free ones follow."""
    return len(layout.entries) + sum(placement.placed for placement in layout.placements)


def _carried(layout: _Layout) -> list[int]:
    """How many opening positions each demand took on, in demand order."""
    return [placement.carried for placement in layout.placements]


def _joined(
    parts: list[SearchStrategy[Sequence[JsonValue]]],
    *,
    unique: bool,
    checked: bool,
    schema: jsonschema_rs.CanonicalSchema,
) -> SearchStrategy[JsonValue]:
    """The parts of an array, drawn together and laid end to end."""
    drawn: SearchStrategy = st.tuples(*parts)
    if unique:
        drawn = drawn.filter(_parts_unique)
    strategy: SearchStrategy[JsonValue] = drawn.map(_concat)
    if not checked:
        # A position could not be steered clear of a bounded demand, so its final match count is
        # confirmed against the schema itself; the draw is built to clear it, so this rejects rarely.
        strategy = strategy.filter(_validator(schema))
    return strategy


def _merged(demands: list[_Demand], items: jsonschema_rs.CanonicalSchema | None) -> list[_Demand]:
    """Demands that one element could meet together, folded into one."""
    merged: list[_Demand] = []
    for demand in demands:
        for position, other in enumerate(merged):
            # A ceiling counts matches of the original demand, which the fold would stop tracking.
            if demand.minimum == other.minimum == 1 and demand.ceiling is None and other.ceiling is None:
                joint = _narrowed(other.schema, demand.schema)
                # Within `items` the two may share nothing even when the joint stands on its own.
                if joint is not None and (items is None or _narrowed(items, joint) is not None):
                    merged[position] = replace(other, schema=joint)
                    break
            # A wider demand with no ceiling and no greater floor is met by the stricter one's elements.
            if demand.ceiling is None and demand.minimum <= other.minimum and _covers(demand.schema, other.schema):
                break
            if other.ceiling is None and other.minimum <= demand.minimum and _covers(other.schema, demand.schema):
                merged[position] = demand
                break
        else:
            merged.append(demand)
    return merged


def _distinct_limit(entries: list[jsonschema_rs.CanonicalSchema], demands: list[_Demand]) -> int:
    """How many opening positions can hold values distinct from one another."""
    limit = len(entries)
    values = [_finite_values(entry) for entry in entries]
    while limit and not _feasible([(entry, 1) for entry in values[:limit]] + _appended_needs(values[:limit], demands)):
        limit -= 1
    return limit


def _appended_needs(values: list[frozenset[object] | None], demands: list[_Demand]) -> list[Need]:
    """What each demand needs of its own, past the opening positions already meeting it."""
    needs: list[Need] = []
    for demand in demands:
        if demand.supply is None:
            needs.append((None, demand.minimum))
            continue
        # A position admitting nothing outside the demand meets it without a value of its own.
        # Sufficient, not complete: undercounting only shortens the array.
        carried = sum(1 for entry in values if entry is not None and entry <= demand.supply)
        needs.append((demand.supply, max(0, demand.minimum - carried)))
    return needs


def _feasible(needs: list[Need]) -> bool:
    """Whether every position can be handed a value of its own."""
    # Only a finite value set can force a repeat. Exact bipartite matching: counting the union misses
    # shapes like `{1} {1} {2,3}`, where the whole set fits but a subset of it does not.
    units = [values for values, count in needs if values is not None for _ in range(count)]
    universe = {value for values in units for value in values}
    if len(units) > 16 or len(universe) > 64:
        # Too wide to force a repeat cheaply; the draws settle it.
        return True
    owner: dict[object, int] = {}

    def claim(unit: int, seen: set[object]) -> bool:
        for value in sorted(units[unit] - seen, key=repr):
            seen.add(value)
            if value not in owner or claim(owner[value], seen):
                owner[value] = unit
                return True
        return False

    return all(claim(unit, set()) for unit in range(len(units)))


def _carry(placements: list[_Placement], shortfall: int, *, unique: bool) -> bool:
    """Place more demanded elements to reach the lower size bound, as far as the ceilings allow."""
    for placement in placements:
        if shortfall <= 0:
            break
        # A demand nothing appended can meet still leaves the rest to absorb the shortfall.
        if placement.demand.element is None:
            continue
        room = _room(placement, unique=unique)
        take = shortfall if room is None else min(shortfall, room)
        placement.placed += take
        shortfall -= take
    return shortfall <= 0


def _room(placement: _Placement, *, unique: bool) -> int | None:
    """How many more of this demand's elements fit, or `None` when nothing bounds them."""
    demand = placement.demand
    taken = placement.carried + placement.placed
    room = None if demand.ceiling is None else demand.ceiling - taken
    if unique and demand.supply is not None:
        # Distinct values also run out where the domain does, whatever the ceiling says.
        left = len(demand.supply) - taken
        room = left if room is None else min(room, left)
    return room


def _matching(
    items: jsonschema_rs.CanonicalSchema | None,
    demand: jsonschema_rs.CanonicalSchema,
    avoid: list[jsonschema_rs.CanonicalSchema],
    ctx: StrategyContext,
) -> tuple[SearchStrategy[JsonValue] | None, bool]:
    """Values clearing the element schema and the demand, and whether they provably stay off `avoid`."""
    counted = not avoid
    try:
        schema = _intersected(items, demand)
    except canonical.UnsupportedResult:
        # No schema spells the intersection, so the demand narrows the elements by filter.
        return _element(items, ctx).filter(_validator(demand)), counted
    if schema.satisfiability() is canonical.Satisfiability.NO:
        return None, True
    steered: jsonschema_rs.CanonicalSchema | None = schema
    for other in avoid:
        steered = None if steered is None else _narrowed(steered, other, negate=True)
    declined: UnsupportedRegexPattern | None = None
    if steered is not None:
        try:
            return from_schema(steered, ctx), True
        except UnsupportedRegexPattern as exc:
            declined = exc
        except DECLINED:
            pass
    try:
        return from_schema(schema, ctx), counted
    except UnsupportedRegexPattern as exc:
        declined = exc
    except DECLINED:
        pass
    if declined is not None:
        # The demand names no value a draw can produce, so a filter against it could never pass.
        raise declined
    # The intersection is not one this builds from, so the demand narrows the elements by filter.
    return _element(items, ctx).filter(_validator(demand)), counted


def _free(
    view: jsonschema_rs.canonical.ArrayView, placements: list[_Placement], ctx: StrategyContext
) -> tuple[SearchStrategy[JsonValue], frozenset[object] | None]:
    """What `items` admits minus every bounded demand, with its distinct values when countable."""
    bounded = [placement.demand.schema for placement in placements if placement.demand.ceiling is not None]
    if not bounded:
        values = None if view.items is None else _finite_values(view.items)
        return _element(view.items, ctx), values
    # Filler that cannot match holds the ceiling without a counting filter.
    remaining = view.items
    for demand in bounded:
        subtracted = _subtracted(remaining, demand)
        if subtracted is None:
            break
        remaining = subtracted
    else:
        # At least one demand is bounded, so the loop left a schema behind.
        assert remaining is not None
        if isinstance(remaining.view(), canonical.FalseView):
            # The demands take every value `items` admits, so no filler is left to follow them.
            return st.nothing(), None
        return from_schema(remaining, ctx), _finite_values(remaining)
    if any(_covers(demand, view.items) for demand in bounded):
        # A demand admits everything `items` does; the matches carry the array on their own.
        return st.nothing(), None
    # What is left of `items` is not one this builds from, so the demands become a filter.
    checks = [_validator(demand) for demand in bounded]
    return _element(view.items, ctx).filter(lambda value: not any(check(value) for check in checks)), None


# Bounded, small: the layouts revisit few pairs; equality carries the definition maps, so a hit is exact.
@lru_cache(maxsize=512)
def _covers(demand: jsonschema_rs.CanonicalSchema, items: jsonschema_rs.CanonicalSchema | None) -> bool:
    """Whether the demand admits every value the element schema does."""
    if items is None:
        return isinstance(demand.view(), canonical.TrueView)
    # Undecided reads as "not covered", the same conservative answer the layouts already expect.
    return demand.covers(items) is canonical.Containment.YES


@lru_cache(maxsize=512)
def _narrowed(
    left: jsonschema_rs.CanonicalSchema, right: jsonschema_rs.CanonicalSchema, *, negate: bool = False
) -> jsonschema_rs.CanonicalSchema | None:
    """`left` narrowed to `right`, or away from it with `negate`; `None` when nothing usable is left."""
    try:
        schema = _subtracted(left, right) if negate else _intersected(left, right)
    except canonical.UnsupportedResult:
        # No schema spells the result, so the caller keeps `left` as it is.
        return None
    if schema is None or schema.satisfiability() is canonical.Satisfiability.NO:
        return None
    return schema


def _repeated(placement: _Placement, ctx: StrategyContext, *, unique: bool) -> SearchStrategy[list[JsonValue]]:
    """One demand's matches, drawn together rather than as a strategy per position."""
    element = placement.demand.element
    # A placement only ever takes positions the demand can fill; `_laid_out` gives up otherwise.
    assert element is not None
    count = placement.placed
    # Skipped while a pointer target is still being built, where `is_empty` would force a strategy not there yet.
    if not ctx.building_cycle and element.is_empty:
        # A contradiction canonicalization could not see: nothing meets the demand, so no array clears
        # the schema this way. Other layouts, and the schema's other branches, may still.
        return st.nothing()
    repeated = st.lists(
        element, min_size=count, max_size=count + placement.slack, unique_by=json_identity if unique else None
    )
    try:
        repeated.validate()
    except InvalidArgument as exc:
        if unique and "distinct elements" in str(exc):
            # The demand admits fewer distinct values than `uniqueItems` needs, so this layout admits nothing.
            return st.nothing()
        # No looser strategy to filter here: the demand is for more elements than Hypothesis draws
        # in one value, and an array shorter than `minContains` would not clear the schema.
        raise InvalidSchema(f"Cannot generate an array with {count} demanded elements") from exc
    return repeated


def _element(items: jsonschema_rs.CanonicalSchema | None, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    return _anything(ctx) if items is None else from_schema(items, ctx)


# The shared factory applies project-wide format assertions and the fancy-regex engine,
# so the filter judges a value the way conformance checks do.
@lru_cache(maxsize=4096)
def _validator(schema: jsonschema_rs.CanonicalSchema) -> Callable[[JsonValue], bool]:
    return build_validator_for(cast("JsonSchema", schema.to_json_schema())).is_valid


def _supply(
    items: jsonschema_rs.CanonicalSchema | None, demand: jsonschema_rs.CanonicalSchema
) -> frozenset[object] | None:
    """The distinct values an element meeting the demand can take, when they can be counted."""
    view = demand.view()
    if isinstance(view, canonical.ConstView):
        raw = [cast("JsonValue", view.value)]
    elif isinstance(view, canonical.EnumView):
        raw = cast("list[JsonValue]", list(view.values))
    else:
        return None
    if items is not None:
        # An element also answers to `items`; a demanded value it rejects is not drawable.
        admits = _validator(items)
        raw = [value for value in raw if admits(value)]
    return frozenset(json_identity(value) for value in raw)


@lru_cache(maxsize=512)
def _finite_values(schema: jsonschema_rs.CanonicalSchema) -> frozenset[object] | None:
    """The values this schema admits, as uniqueness keys, or `None` when they are not enumerable."""
    view = schema.view()
    if isinstance(view, canonical.ConstView):
        return frozenset({json_identity(cast("JsonValue", view.value))})
    if isinstance(view, canonical.EnumView):
        return frozenset(json_identity(value) for value in cast("list[JsonValue]", view.values))
    return None


def _minimum_contains(demand: jsonschema_rs.canonical.ContainsView) -> int:
    return 1 if demand.min_contains is None else demand.min_contains


def _intersected(
    left: jsonschema_rs.CanonicalSchema | None, right: jsonschema_rs.CanonicalSchema
) -> jsonschema_rs.CanonicalSchema:
    """Both sides as one schema."""
    return right if left is None else left.intersect(right)


def _negated(schema: jsonschema_rs.CanonicalSchema) -> jsonschema_rs.CanonicalSchema | None:
    """Every value the schema rejects, or `None` when that cannot be expressed as a schema."""
    try:
        negated = schema.negate()
    except canonical.CanonicalizationError:
        return None
    if _bars_its_input(negated, schema):
        return None
    return negated


def _subtracted(
    left: jsonschema_rs.CanonicalSchema | None, right: jsonschema_rs.CanonicalSchema
) -> jsonschema_rs.CanonicalSchema | None:
    """`left` without what `right` admits, or `None` when no schema describes that."""
    negated = _negated(right)
    if negated is None:
        return None
    try:
        return _intersected(left, negated)
    except canonical.UnsupportedResult:
        return None


def _concat(parts: tuple[Sequence[JsonValue], ...]) -> JsonValue:
    return [value for part in parts for value in part]


def _parts_unique(parts: tuple[Sequence[JsonValue], ...]) -> bool:
    # `unique_by` settled each part on its own; only collisions across them are left to catch.
    seen: set[object] = set()
    for part in parts:
        keys = {json_identity(value) for value in part}
        if len(keys) != len(part) or keys & seen:
            return False
        seen |= keys
    return True


def _tiled(item: JsonValue, length: int) -> list[JsonValue]:
    # A shared container would let an edit at one index show up at every other.
    if isinstance(item, (dict, list)):
        return [deepclone(item) for _ in range(length)]
    return [item] * length


def _can_repeat(view: jsonschema_rs.canonical.ArrayView) -> bool:
    """Whether two positions admit a common value, which a repeated element needs."""
    max_items = _countable(view.max_items)
    positions: list[jsonschema_rs.CanonicalSchema | None] = list(
        view.prefix_items if max_items is None else view.prefix_items[:max_items]
    )
    # Two positions past the named ones are enough to hold a repeat between themselves.
    tail = 2 if max_items is None else min(2, max_items - len(positions))
    positions.extend([view.items] * tail)
    for index, left in enumerate(positions):
        for right in positions[index + 1 :]:
            # A position admitting anything takes a copy of whatever the other one holds.
            if left is None or right is None or _may_share(left, right):
                return True
    return False


def _may_share(left: jsonschema_rs.CanonicalSchema, right: jsonschema_rs.CanonicalSchema) -> bool:
    """Whether both schemas may admit a common value."""
    try:
        return left.intersect(right).satisfiability() is not canonical.Satisfiability.NO
    except canonical.UnsupportedResult:
        # No schema spells the intersection; the repeat filter settles it.
        return True


def _repeat_valid(schema: jsonschema_rs.CanonicalSchema) -> Callable[[JsonValue], list[JsonValue] | None]:
    """Make an earlier element repeat in a drawn array, or `None` when no such repeat clears the schema."""
    is_valid = _validator(schema)

    def repeat(value: JsonValue) -> list[JsonValue] | None:
        assert isinstance(value, list)
        if len({json_identity(item) for item in value}) < len(value):
            return value
        # A copy overwriting a later position keeps the length; an appended copy covers positions no copy fits.
        overwritten = (
            [*value[:position], value[source], *value[position + 1 :]]
            for position in reversed(range(1, len(value)))
            for source in range(position)
        )
        appended = ([*value, item] for item in value)
        return next((candidate for candidate in chain(overwritten, appended) if is_valid(candidate)), None)

    return repeat


def _is_drawn(value: list[JsonValue] | None) -> bool:
    return value is not None


def _repeat_one(value: list[JsonValue]) -> list[JsonValue]:
    """One drawn array, with an element repeated where every one of them differs."""
    # A repeat needs two positions to sit in, and the demand carries that floor with it.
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
    # A binary payload keeps its bytes outside the string, and every one of them compares equal as a `str`.
    if isinstance(value, Binary):
        return ("binary", value.data)
    try:
        return ("json", canonical.json.to_string(value))
    except ValueError:
        # Containers holding binary payloads cannot be spelled as JSON, so they are keyed member by member.
        if isinstance(value, dict):
            return ("object", frozenset((key, json_identity(item)) for key, item in value.items()))
        if isinstance(value, list):
            return ("array", tuple(json_identity(item) for item in value))
        raise


def _object(view: jsonschema_rs.canonical.ObjectView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    if view.min_properties is not None and _countable(view.min_properties) is None:
        # No object can carry that many properties.
        return st.nothing()
    entries = {key: from_schema(entry, ctx) for key, entry in view.properties.items()}
    # Whatever `properties` does not name answers to `additionalProperties`, and is otherwise free.
    unnamed = _anything(ctx) if view.additional_properties is None else from_schema(view.additional_properties, ctx)
    value_for = _value_source(view, unnamed, ctx)
    # A key can be required without `properties` saying anything about its value.
    required = {key: entries[key] if key in entries else value_for(key) for key in view.required}
    # A property no value satisfies can only be absent, so it is never picked.
    optional: dict[str, SearchStrategy[JsonValue]] = {
        key: entry
        for key, entry in entries.items()
        if key not in view.required and view.properties[key].kind is not canonical.CanonicalKind.FALSE
    }
    known = set(view.properties) | set(view.required)
    names = None if view.property_names is None else _closed_names(view.property_names)
    if names is not None:
        # A closed name set admits nothing else, so its names are the only optional keys.
        # Sorted: set iteration order is not stable across processes, and draw order decides replays.
        optional.update({name: value_for(name) for name in sorted(names - set(required) - set(entries))})
        extra = None
    else:
        free_names = _free_names(view, ctx).filter(lambda key: key not in known)
        if view.pattern_properties:
            # Which schemas a key answers to is decided by its own name, so name and value are one draw.
            extra = free_names.flatmap(lambda name: st.tuples(st.just(name), value_for(name)))
        else:
            extra = st.tuples(free_names, unnamed)
    max_properties = _countable(view.max_properties)
    minimum = view.min_properties or 0
    if view.violations:
        # Injected violation entries land on top of the base draw, each with a key of its own, so the
        # base answers to the leaf's own bounds with that many keys already spoken for.
        minimum = max(0, minimum - len(view.violations))
        if max_properties is not None:
            max_properties -= len(view.violations)
            if max_properties < len(required):
                # A fresh violation key never coincides with a required one, so the ceiling has to fit both;
                # canonical `maxProperties` satisfiability does not account for that.
                return st.nothing()
    base = _keyed_object(required, optional, extra, minimum, max_properties)
    recursive = {key for key, entry in entries.items() if key in optional and entry.recursive}
    free = [*view.pattern_properties.values()]
    if view.additional_properties is not None:
        free.append(view.additional_properties)
    # Free keys are left out only where none has to fill a floor.
    free_recursive = extra is not None and minimum == 0 and any(from_schema(schema, ctx).recursive for schema in free)
    if recursive or free_recursive:
        shallow: dict[str, SearchStrategy[JsonValue]] = {
            key: entry for key, entry in optional.items() if key not in recursive
        }
        shallow_extra = None if free_recursive else extra
        # Without the keys that nest, the rest still has to reach the floor.
        if shallow_extra is not None or len(required) + len(shallow) >= minimum:
            base = _Damped(base, _keyed_object(required, shallow, shallow_extra, minimum, max_properties))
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
    """Every required key, a pick of the optional ones, and free keys drawn from `extra`."""
    # Sorted: set iteration order is not stable across processes, and draw order decides replays.
    keys = sorted(optional)
    # Documented keys fill the floor first; names drawn out of nowhere only cover what they cannot.
    low = min(len(keys), max(0, minimum - len(required)))
    high = len(keys) if max_properties is None else min(len(keys), max_properties - len(required))
    # A coin per optional key lands on half of them, which compounds at every nesting level. Built
    # here rather than per draw, where it would be one strategy per generated value.
    picker = st.sets(st.sampled_from(keys), min_size=low, max_size=high) if keys else None
    # One strategy per chosen key set, reused across draws: building it per value redoes Hypothesis' validation.
    object_for = lru_cache(maxsize=64)(partial(_fixed_object, required, optional))
    if extra is not None and minimum == 0 and max_properties is None:
        # Nothing here moves with the drawn key count, so the free keys are one strategy built once
        # instead of a lookup and a fresh draw on every value. This is the common shape by far.
        return st.tuples(_named_object(object_for, picker), _collect(extra, 0, _EXTRA_KEYS)).map(
            lambda parts: {**parts[1], **parts[0]}
        )
    # Past a floor or under a ceiling the bounds do move with it, so the draws are memoized per
    # object rather than rebuilt every value. Bound to this strategy, so nothing outlives it.
    collect = None if extra is None else lru_cache(maxsize=8)(partial(_collect, extra))
    return _drawn_object(object_for, picker, collect, minimum, max_properties)


@lru_cache
def _string_domain(draft: int, pattern: str | None = None) -> jsonschema_rs.CanonicalSchema:
    """The canonical string schema for one draft, narrowed to a pattern where one is given."""
    # Matches the kwargs `builder.py` canonicalizes the document with - `intersect` refuses operands
    # that disagree on whether `format` asserts.
    schema = {"type": "string"} if pattern is None else {"type": "string", "pattern": pattern}
    return jsonschema_rs.canonicalize(schema, draft=draft, pattern_options=FANCY_REGEX_OPTIONS, validate_formats=True)


def _violation_entry(
    violation: canonical.NameFailsView | canonical.UndeclaredValueFailsView | canonical.PatternValueFailsView,
    view: jsonschema_rs.canonical.ObjectView,
    value_for: Callable[[str], SearchStrategy[JsonValue]],
    known: set[str],
    ctx: StrategyContext,
) -> SearchStrategy[tuple[str, JsonValue]]:
    """One demand from `ObjectView.violations`, as a key/value pair the object injects last."""
    if isinstance(violation, canonical.NameFailsView):
        complement = _negated(violation.schema)
        if complement is not None:
            key_schema = complement.intersect(_string_domain(ctx.root.draft))
            # The key still lands in this object, so the names it admits bound the barred one too.
            if view.property_names is not None:
                key_schema = key_schema.intersect(view.property_names)
            key = from_schema(key_schema, ctx).map(_key)
        else:
            admitted_key = (
                _text(ctx) if view.property_names is None else from_schema(view.property_names, ctx).map(_key)
            )
            key = _rejected_by(admitted_key, violation.schema)
        # A name equal to a declared property would need that property's schema intersected in too;
        # a fresh key sidesteps that at the cost of never reusing a declared name for the injected key.
        key = key.filter(lambda candidate: candidate not in known)
        # The leaf's own per-key schema (`patternProperties`/`additionalProperties`) still applies to
        # whatever key lands here, so key and value are one draw.
        return key.flatmap(lambda name: st.tuples(st.just(name), value_for(name)))
    if isinstance(violation, canonical.PatternValueFailsView):
        key_schema = _string_domain(ctx.root.draft, violation.pattern)
        # The key still lands in this object, so `propertyNames` bounds it too.
        if view.property_names is not None:
            key_schema = key_schema.intersect(view.property_names)
        key = from_schema(key_schema, ctx).map(_key).filter(lambda candidate: candidate not in known)
        # Whatever else this object says about the key still holds, so the value comes from there,
        # with the negated schema filtered out.
        return key.flatmap(lambda name: st.tuples(st.just(name), _rejected_by(value_for(name), violation.schema)))
    names = frozenset(violation.names)
    # The per-key validator judges pattern membership, so Python `re` and the validator's regex cannot diverge here.
    claims = [_facet_check("pattern", pattern) for pattern in (*violation.patterns, *view.pattern_properties)]
    # The key still lands in this object, so the names it admits bound the undeclared one too.
    drawn = _text(ctx) if view.property_names is None else from_schema(view.property_names, ctx).map(_key)
    key = drawn.filter(
        lambda candidate: (
            candidate not in names and candidate not in known and not any(claim(candidate) for claim in claims)
        )
    )
    complement = _negated(violation.additional)
    if complement is None:
        admitted = (
            _anything(ctx) if view.additional_properties is None else from_schema(view.additional_properties, ctx)
        )
        return st.tuples(key, _rejected_by(admitted, violation.additional))
    if view.additional_properties is not None:
        complement = complement.intersect(view.additional_properties)
    return st.tuples(key, st.deferred(lambda: from_schema(complement, ctx)))


def _rejected_by(admitted: SearchStrategy[JsonT], schema: jsonschema_rs.CanonicalSchema) -> SearchStrategy[JsonT]:
    """A demand met by filtering, for a schema whose rejected values no schema describes."""
    # `to_json_schema` carries the draft the node was canonicalized under, so the facets that only
    # assert on some drafts - `contentEncoding` and friends - are judged the same way here.
    admits = _validator(schema)
    return admitted.filter(lambda value: not admits(value))


@st.composite
def _with_violations(
    draw: st.DrawFn, base: SearchStrategy[JsonValue], entries: list[SearchStrategy[tuple[str, JsonValue]]]
) -> JsonValue:
    """The base object plus one entry per violation demand, each injected last so it always lands."""
    drawn = draw(base)
    assert isinstance(drawn, dict), drawn
    result = dict(drawn)
    for entry in entries:
        # A key of its own per violation, which is what the size bounds were computed against.
        key, value = draw(entry.filter(lambda pair: pair[0] not in result))
        result[key] = value
    return result


# Draw depth from which a recursive value always takes its leaf, leaving room below Hypothesis's limit for the leaf itself.
_LEAF_DEPTH = MAX_DEPTH * 3 // 5
# Below half of that depth, depth alone never picks the leaf, so deep values stay reachable.
_DAMPING_START = _LEAF_DEPTH // 2
# Share of the size budget where the leaf is certain; its odds grow with every choice, so wide values stay small.
_LEAF_SIZE = 1 / 8
# The full value is never certain, so the shrinker can always swap a nested value for its leaf.
_MOST_LIKELY_FULL = 1 - 2**-20


class _Damped(st.SearchStrategy):
    """Values from `full`, or from `leaf`, which stops a recursive value from nesting further."""

    # Every level of a recursive value can open several more, so without a brake most draws run
    # into the depth or size limit and are thrown away. The more of either is spent, the likelier the leaf.

    def __init__(self, full: SearchStrategy[JsonValue], leaf: SearchStrategy[JsonValue]) -> None:
        super().__init__()
        self.full = full
        self.leaf = leaf

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        return recur(self.full)

    def do_draw(self, data: ConjectureData) -> JsonValue:
        # Shrinking settles on `False`, so a shrunk value nests no deeper than it has to.
        spent = max(
            (data.depth - _DAMPING_START) / (_LEAF_DEPTH - _DAMPING_START), data.length / (_LEAF_SIZE * data.max_length)
        )
        if self.leaf.is_empty or data.draw_boolean(min(_MOST_LIKELY_FULL, max(0.0, 1 - spent))):
            return data.draw(self.full)
        return data.draw(self.leaf)


def _damped(full: SearchStrategy[JsonValue], leaf: SearchStrategy[JsonValue] | None) -> SearchStrategy[JsonValue]:
    return full if leaf is None else _Damped(full, leaf)


class _Collected(st.SearchStrategy):
    """Free keys and their values, between `low` and `high` of them."""

    # A self-referential schema reaches these entries from inside them. Emptiness is answered with
    # the rest of the cycle rather than forced while building, which would enter the cycle again.

    def __init__(self, entries: SearchStrategy[tuple[str, JsonValue]], low: int, high: int) -> None:
        super().__init__()
        self.entries = entries
        self.low = low
        self.collected = st.lists(entries, unique_by=lambda entry: entry[0], min_size=low, max_size=high).map(dict)

    def calc_is_empty(self, recur: Callable[[SearchStrategy], bool]) -> bool:
        # No key can be spelled; the floor decides whether that is fatal or only means no extras.
        return bool(self.low) and recur(self.entries)

    def do_draw(self, data: ConjectureData) -> dict[str, JsonValue]:
        if self.entries.is_empty:
            return {}
        return data.draw(self.collected)


def _collect(
    entries: SearchStrategy[tuple[str, JsonValue]], low: int, high: int
) -> SearchStrategy[dict[str, JsonValue]]:
    if _floor(low) is None:
        # No object can be that wide.
        return st.nothing()
    return _Collected(entries, low, high)


def _free_names(view: jsonschema_rs.canonical.ObjectView, ctx: StrategyContext) -> SearchStrategy[str]:
    """Names for keys the schema does not spell out."""
    minimum = ctx.alphabet.min_name_length
    if view.property_names is not None:
        # Python `re` and the validator's engine disagree on constructs like `\d` (Unicode here, ASCII there),
        # so a drawn name is checked before it becomes a key.
        is_valid = _validator(view.property_names)
        named = from_schema(view.property_names, ctx).map(_key).filter(is_valid)
        return named if not minimum else named.filter(lambda name: len(name) >= minimum)
    # Arbitrary text almost never matches a `patternProperties` regex, so the patterns name keys too.
    sources = [_text(ctx, characters=ctx.alphabet.names_as_strategy(), min_size=minimum)]
    for pattern in view.pattern_properties:
        compiled = _compiled_pattern(pattern)
        if compiled is not None:
            drawn = _from_pattern(compiled, ctx).filter(matches_pattern(pattern))
            sources.append(drawn if not minimum else drawn.filter(lambda name: len(name) >= minimum))
    return st.one_of(sources)


def _value_source(
    view: jsonschema_rs.canonical.ObjectView, unnamed: SearchStrategy[JsonValue], ctx: StrategyContext
) -> Callable[[str], SearchStrategy[JsonValue]]:
    """The value strategy a property name answers to under `patternProperties`."""
    # The validator's regex engine decides what a pattern claims; Python `re` would hand the key the wrong schema.
    # Values build eagerly, so a declined schema is refused while the caller can still fall back.
    patterns = [
        _PatternProperty(
            claims=make_validator_for({"type": "string", "pattern": pattern}).is_valid,
            values=from_schema(schema, ctx),
            schema=schema,
        )
        for pattern, schema in view.pattern_properties.items()
    ]
    cache: dict[tuple[int, ...], SearchStrategy[JsonValue]] = {}

    def value_for(name: str) -> SearchStrategy[JsonValue]:
        matched = tuple(index for index, pattern in enumerate(patterns) if pattern.claims(name))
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
    # `additionalProperties` only reaches names no pattern claims.
    if not matched:
        return unnamed
    if len(matched) == 1:
        return patterns[matched[0]].values
    # A name several patterns claim answers to all of them at once.
    schemas = [patterns[index].schema for index in matched]
    try:
        return from_schema(_intersection(schemas), ctx)
    except jsonschema_rs.canonical.UnsupportedResult:
        # Inexpressible intersection: draw for one pattern, keep what the others accept.
        others = [_validator(schema) for schema in schemas[1:]]
        return patterns[matched[0]].values.filter(lambda value: all(is_valid(value) for is_valid in others))


def _fixed_object(
    required: dict[str, SearchStrategy[JsonValue]],
    optional: dict[str, SearchStrategy[JsonValue]],
    chosen: tuple[str, ...],
) -> SearchStrategy[dict[str, JsonValue]]:
    return st.fixed_dictionaries({**required, **{key: optional[key] for key in chosen}})


@st.composite
def _named_object(
    draw: st.DrawFn,
    object_for: Callable[[tuple[str, ...]], SearchStrategy[dict[str, JsonValue]]],
    picker: SearchStrategy[set[str]] | None,
) -> dict[str, JsonValue]:
    """Every required key, plus a size-biased pick of the optional ones."""
    chosen = draw(picker) if picker is not None else ()
    return draw(object_for(tuple(sorted(chosen))))


@st.composite
def _drawn_object(
    draw: st.DrawFn,
    object_for: Callable[[tuple[str, ...]], SearchStrategy[dict[str, JsonValue]]],
    picker: SearchStrategy[set[str]] | None,
    collect: Callable[[int, int], SearchStrategy[dict[str, JsonValue]]] | None,
    minimum: int,
    maximum: int | None,
) -> dict[str, JsonValue]:
    """Every required key, a pick of the optional ones, and free keys where the floor asks for more."""
    chosen = draw(picker) if picker is not None else ()
    result = draw(object_for(tuple(sorted(chosen))))
    if collect is None:
        return result
    # The cap bounds the distance past the floor: a capped total would pin any object whose floor reaches it there.
    extra_low = max(0, minimum - len(result))
    extra_high = extra_low + _EXTRA_KEYS if maximum is None else min(extra_low + _EXTRA_KEYS, maximum - len(result))
    extra = draw(collect(extra_low, extra_high))
    return {**extra, **result}


def _key(name: JsonValue) -> str:
    """A drawn property name, checked rather than cast."""
    # `property_names` constrains keys, so canonicalization keeps only what a key could spell.
    assert isinstance(name, str), name
    return name


def _closed_names(schema: jsonschema_rs.CanonicalSchema) -> set[str] | None:
    """The finite set of admitted property names, or `None` when names are not enumerable."""
    view = schema.view()
    if isinstance(view, canonical.ConstView):
        names = {view.value}
    elif isinstance(view, canonical.EnumView):
        names = set(view.values)
    else:
        return None
    # Canonicalization drops admitted values no property name could equal.
    assert all(isinstance(name, str) for name in names)
    return cast("set[str]", names)


def _integer(view: jsonschema_rs.canonical.IntegerView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    multiple_of = _combined_multiple_of(view.multiple_of)
    barred = _barred_divisors(view.not_multiple_of)
    if _every_step_is_barred(multiple_of or Fraction(1), barred):
        return st.nothing()
    if multiple_of is None:
        strategy: SearchStrategy[JsonValue] = st.integers(min_value=view.minimum, max_value=view.maximum)
    else:
        # On a `p/q` grid only multiples of `p` are whole, `q` being coprime to it.
        stride = multiple_of.numerator
        low = None if view.minimum is None else -(-view.minimum // stride)
        high = None if view.maximum is None else view.maximum // stride
        strategy = _steps(low, high).map(lambda step: step * stride)
    strategy = _outside_divisors(strategy, barred)
    if ctx.whole_floats:
        # `2.0` is the same integer as `2`, and a reader that takes only the second rejects a value
        # its own schema admits. The plain spelling comes first so a failure shrinks back to it.
        return st.one_of(strategy, strategy.map(_as_whole_float))
    return strategy


# Past this magnitude no float spells the integer back, and the shifted value could leave the bounds.
_EXACTLY_SPELLED = 2**53


def _as_whole_float(value: JsonValue) -> JsonValue:
    assert isinstance(value, int)
    return float(value) if -_EXACTLY_SPELLED <= value <= _EXACTLY_SPELLED else value


def _barred_divisors(values: list[Numeric]) -> list[Fraction]:
    # Exact rationals, for the reason `_combined_multiple_of` needs them.
    return [json_number(value) for value in values]


def _every_step_is_barred(step: Fraction, barred: list[Fraction]) -> bool:
    """Whether the grid the schema admits lands on a barred divisor at every point."""
    return any(step % divisor == 0 for divisor in barred)


def _outside_divisors(strategy: SearchStrategy[JsonValue], barred: list[Fraction]) -> SearchStrategy[JsonValue]:
    if not barred:
        return strategy

    def is_admitted(value: JsonValue) -> bool:
        spelled = json_number(cast("int | float", value))
        return all(spelled % divisor != 0 for divisor in barred)

    return strategy.filter(is_admitted)


def _number(view: jsonschema_rs.canonical.NumberView) -> SearchStrategy[JsonValue]:
    barred = _barred_divisors(view.not_multiple_of)
    if view.excludes_integers:
        # Draft 4 spells "not an integer" on the leaf; a barred divisor of one says the same thing.
        barred = [*barred, Fraction(1)]
    multiple_of = _combined_multiple_of(view.multiple_of)
    if multiple_of is not None:
        if _every_step_is_barred(multiple_of, barred):
            return st.nothing()
        steps = _steps(
            _lower_step(view.minimum, view.exclusive_minimum, multiple_of),
            _upper_step(view.maximum, view.exclusive_maximum, multiple_of),
        )
        # Grid points that no float represents round to a neighbour off the grid or outside the bounds.
        is_valid = _grid_check(view, multiple_of)
        strategy = steps.map(lambda step: _fraction_to_json_number(step * multiple_of)).filter(is_valid)
        return _outside_divisors(strategy, barred)

    bounds = _representable_float_bounds(view)
    if bounds is not None:
        float_low, float_high = bounds
        floats = st.floats(min_value=float_low, max_value=float_high, allow_nan=False, allow_infinity=False).map(
            lambda value: value or 0.0
        )
        return _outside_divisors(floats, barred)
    # No float lies within the bounds, leaving the integers that do.
    if _every_step_is_barred(Fraction(1), barred):
        return st.nothing()
    return _steps(
        _lower_step(view.minimum, view.exclusive_minimum, Fraction(1)),
        _upper_step(view.maximum, view.exclusive_maximum, Fraction(1)),
    )


def _grid_check(
    view: jsonschema_rs.canonical.NumberView, multiple_of: Fraction
) -> Callable[[int | float | _Unrepresentable], TypeGuard[int | float]]:
    """Accept only what every reading of the emitted number clears."""
    minimum = None if view.minimum is None else json_number(view.minimum)
    maximum = None if view.maximum is None else json_number(view.maximum)
    exclusive_minimum = view.exclusive_minimum
    exclusive_maximum = view.exclusive_maximum

    def is_valid(value: int | float | _Unrepresentable) -> TypeGuard[int | float]:
        if value is _UNREPRESENTABLE:
            return False
        number = cast("int | float", value)
        spelled = json_number(number)
        if spelled % multiple_of != 0:
            return False
        for reading in _readings(number, spelled):
            if minimum is not None and (reading <= minimum if exclusive_minimum else reading < minimum):
                return False
            if maximum is not None and (reading >= maximum if exclusive_maximum else reading > maximum):
                return False
        return True

    return is_valid


def _readings(value: int | float, spelled: Fraction) -> tuple[Fraction, ...]:
    # A reader either keeps the decimal spelled here or parses it into an `f64`, and `jsonschema-rs`
    # itself does both: the `f64` for a bound fitting an `i64`, the decimal for anything wider.
    return (spelled,) if isinstance(value, int) else (spelled, Fraction(value))


def _steps(low: int | None, high: int | None) -> SearchStrategy[int]:
    if low is not None and high is not None and low > high:
        # Canonical bounds come from binary float arithmetic; exact rationals can find the range empty.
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
        # Whole grid points ride out as exact integers, fractional ones need a float to land in.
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
            # An exclusive bound rules out its own rounding; an inclusive one only rules out a float
            # landing under it.
            minimum = json_number(view.minimum)
            if view.exclusive_minimum or any(reading < minimum for reading in _readings(low, json_number(low))):
                low = math.nextafter(low, math.inf)

    high = None
    if view.maximum is not None:
        if view.maximum < -sys.float_info.max:
            return None
        if view.maximum <= sys.float_info.max:
            high = float(view.maximum)
            maximum = json_number(view.maximum)
            if view.exclusive_maximum or any(reading > maximum for reading in _readings(high, json_number(high))):
                high = math.nextafter(high, -math.inf)

    if low is not None and high is not None and low > high:
        return None
    if (low is not None and math.isinf(low)) or (high is not None and math.isinf(high)):
        # Stepping off the last float leaves the range; only integers clear the bound.
        return None
    return low, high


def _combined_multiple_of(values: list[Numeric]) -> Fraction | None:
    # Exact rationals: `step * 0.1` in binary floats lands off the grid two times out of five. Several
    # divisors admit exactly the multiples of their least common multiple.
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
    strategy = _admitted_strings(view, ctx)
    if view.excluded:
        barred = frozenset(view.excluded)
        strategy = strategy.filter(lambda value: value not in barred)
    # One `anyOf` covers both runs: a string is barred as soon as it satisfies any of them.
    barred_by = [
        {"type": "string", keyword: value}
        for keyword, values in (("format", view.excluded_formats), ("pattern", view.excluded_patterns))
        for value in values or ()
    ]
    if barred_by:
        matches_barred = make_validator({"anyOf": barred_by}, _VALIDATOR_BY_CANONICALIZE_DRAFT[ctx.root.draft]).is_valid
        # A binary payload carries bytes rather than a JSON string, so no text facet bars it.
        strategy = strategy.filter(lambda value: contains_binary(value) or not matches_barred(value))
    return strategy


# A pattern that is one character class and nothing else, so the characters it bars are the ones it names.
_BARE_CHARACTER_CLASS = re.compile(r"\[\^?(?:[^\\\]]|\\.)+\]")


# Characters spanning the categories a class is usually written against. A flip naming none of them
# is empty or too exotic to drive a draw, and the filter on the node still has the last word.
_CLASS_PROBE = "a0 _\n#\xe9中"


def _outside_class(pattern: str) -> str | None:
    """A class naming what a bare character class does not, or `None` when the pattern is not one."""
    if _BARE_CHARACTER_CLASS.fullmatch(pattern) is None:
        return None
    flipped = f"[{pattern[2:]}" if pattern.startswith("[^") else f"[^{pattern[1:]}"
    try:
        compiled = re.compile(flipped)
    except re.error:
        return None
    return flipped if any(compiled.fullmatch(character) for character in _CLASS_PROBE) else None


def _characters_outside(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[str]:
    """Characters no barred pattern names, so drawing does not lean on the filter to choose."""
    characters = ctx.alphabet.as_strategy()
    for pattern in view.excluded_patterns:
        admitted = _outside_class(pattern)
        if admitted is not None:
            # One class can drive the alphabet; anything else the barred run names still filters above.
            narrowed = st.from_regex(admitted, fullmatch=True, alphabet=characters)
            try:
                narrowed.validate()
            except InvalidArgument:
                # Nothing this class admits is in the alphabet; the filter above still has the say.
                continue
            return narrowed
    return characters


def _admitted_strings(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    if view.min_length is not None and view.min_length > MAX_STRING_LENGTH:
        # No string can be that long.
        return st.nothing()
    if view.content_media_types or view.content_encodings:
        return _content_string(view, ctx)
    # A name with no generator behind it is an annotation and leaves the strings unconstrained.
    known = [name for name in view.formats if name in ctx.formats]
    if known:
        drivers = [pattern for pattern in view.patterns if _compiled_pattern(pattern) is not None]
        sources = [source for name in known if (source := _format_source(name, view, ctx)) is not None]
        # A pattern stricter than the format admits few generator values, so it drives when they miss; only a
        # format the facet check asserts can vouch for what the pattern draws.
        if drivers and sources and all(name in _CHECKED_FORMATS for name in known):
            return _format_or_pattern(
                st.one_of(sources),
                _string_check(known, view),
                st.one_of([_pattern_formatted(pattern, known, view, ctx) for pattern in drivers]),
            )
        # One generator drives, the rest filter; which pair flows depends on the value, so every
        # driver gets a branch and the dead ones reject their draws.
        return st.one_of([_formatted(name, [other for other in known if other != name], view, ctx) for name in known])
    if not view.patterns:
        # Nothing here spells out what the characters have to be, so a value this long can be padded.
        max_length = _countable(view.max_length)
        characters = _characters_outside(view, ctx)
        if view.min_length is not None and view.min_length >= _PADDED_TEXT_THRESHOLD:
            return _padded_text(ctx, view.min_length, max_length, characters)
        kwargs: dict[str, int] = {}
        if view.min_length is not None:
            kwargs["min_size"] = view.min_length
        if max_length is not None:
            kwargs["max_size"] = max_length
        return _text(ctx, characters=characters, **kwargs)
    if view.max_length is not None and any(
        pattern_length_bounds(pattern)[0] > view.max_length for pattern in view.patterns
    ):
        # Every value has to carry a match of each pattern, and one of them cannot fit under the
        # ceiling. Saying so up front spares the caller a filter that never passes.
        return st.nothing()
    drivers = [pattern for pattern in view.patterns if _compiled_pattern(pattern) is not None]
    if not drivers:
        # Every pattern here names something with no spelling in codepoints - a script this build
        # carries no ranges for. Naming the pattern is what the caller can act on.
        raise UnsupportedRegexPattern.from_pattern(view.patterns[0])
    strategies = [
        _pattern_driven(pattern, [other for other in view.patterns if other != pattern], view, ctx)
        for pattern in drivers
    ]
    if len(drivers) > 1:
        strategies.append(_pattern_joined(drivers, view, ctx))
    return st.one_of(strategies)


# Hypothesis indexes every drawn value, and for a string that index is a number with a digit per
# character - work that outgrows the draw itself once a length floor runs into the thousands.
_PADDED_TEXT_THRESHOLD = 256
_PADDED_TEXT_HEAD = 16
# How far past the floor a padded value may run; the floor is the interesting length.
_PADDED_TEXT_SLACK = 8


def _padded_text(
    ctx: StrategyContext, min_length: int, max_length: int | None, characters: SearchStrategy[str]
) -> SearchStrategy[str]:
    """A short head followed by one repeated character, cut to the drawn length."""
    ceiling = min_length + _PADDED_TEXT_SLACK
    if max_length is not None:
        ceiling = min(ceiling, max_length)
    strategy = st.tuples(
        st.integers(min_length, ceiling), _text(ctx, characters=characters, max_size=_PADDED_TEXT_HEAD), characters
    ).map(lambda parts: (parts[1] + parts[2] * parts[0])[: parts[0]])
    # The padding character closes the value, and opens it after an empty head.
    return _surrounding_whitespace_check(strategy, ctx.alphabet)


def _content_string(view: jsonschema_rs.canonical.StringView, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    """A decoded value first, with each encoding mapped over it."""
    if "application/json" in view.content_media_types:
        strategy = _anything(ctx).map(json.dumps)
    else:
        strategy = _text(ctx)
    for media_type in view.content_media_types:
        if media_type != "application/json":
            # No builder for this media type; the draft-aware check mirrors what the validator
            # asserts, and passes everything for a type the validator does not know either.
            strategy = strategy.filter(_content_check(ctx, "contentMediaType", media_type))
    for encoding in view.content_encodings:
        if encoding == "base64":
            strategy = strategy.map(_base64_text)
        else:
            strategy = strategy.filter(_content_check(ctx, "contentEncoding", encoding))
    for pattern in view.patterns:
        strategy = strategy.filter(_facet_check("pattern", pattern))
    return _within_length(strategy, view)


def _base64_text(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _content_check(ctx: StrategyContext, keyword: str, value: str) -> Callable[[JsonValue], bool]:
    # Content facets assert only in the drafts where the validator says so; the check has to be
    # built for the document's own draft to agree with it.
    return make_validator({"type": "string", keyword: value}, _VALIDATOR_BY_CANONICALIZE_DRAFT[ctx.root.draft]).is_valid


def _from_pattern(compiled: re.Pattern[str], ctx: StrategyContext) -> SearchStrategy[str]:
    """Values a pattern matches, drawn from as much of the alphabet as the pattern leaves."""
    # Unwrap the lazy alphabet, which builds Unicode-wide regex classes twice; Hypothesis leaves this helper untyped.
    characters = unwrap_strategies(ctx.alphabet.as_strategy())  # type: ignore[no-untyped-call]
    # A pattern is a search, so the value may carry anything around the match; full matches only
    # would leave `^x` spelling a single string, starving `propertyNames` of distinct keys.
    strategy = st.from_regex(compiled, alphabet=characters)
    try:
        strategy.validate()
        # Return the built strategy, so filters added on top reuse its regex instead of building it again.
        return unwrap_strategies(strategy)  # type: ignore[no-untyped-call]
    except InvalidArgument:
        pass
    # ASCII is the validator's reading, but it leaves characters spelled above that range
    # unreachable; the wider reading of the same source draws those, the narrow one still decides.
    wider = re.compile(compiled.pattern)
    strategy = st.from_regex(wider, alphabet=characters)
    try:
        strategy.validate()
        return unwrap_strategies(strategy).filter(compiled.search)  # type: ignore[no-untyped-call]
    except InvalidArgument:
        pass
    # The alphabet bars every character a class in the pattern names. The schema outranks the
    # alphabet, so the value is drawn without it, and whoever cannot carry it says so downstream.
    return st.from_regex(wider).filter(compiled.search)


def _pattern_driven(
    pattern: str, others: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values drawn from one pattern and filtered by the remaining ones."""
    compiled = _compiled_pattern(pattern)
    assert compiled is not None
    # A length floor left to the filter rejects the short matches drawn, which are most matches inside an array;
    # spelled into the pattern, it is drawn to.
    folded = update_quantifier(compiled.pattern, view.min_length, view.max_length)
    if folded != compiled.pattern:
        compiled = _compiled_pattern(folded)
        assert compiled is not None
    # Python `re` reads the pattern differently from the validator, so the validator decides what the draw is worth.
    strategy = _from_pattern(compiled, ctx).filter(_facet_check("pattern", pattern))
    for other in others:
        strategy = strategy.filter(_facet_check("pattern", other))
    # Upstream folds length into the pattern where it can; this filter is the soundness net.
    return _within_length(strategy, view)


def _pattern_joined(
    drivers: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """One match of every pattern, joined in any order, so a value carries them all at once."""
    # A pattern anchored to the start and one anchored to the end meet in no value either draws on
    # its own, and waiting for the other one's filter to land spends the whole draw budget.
    parts = []
    for pattern in drivers:
        compiled = _compiled_pattern(pattern)
        assert compiled is not None
        parts.append(_from_pattern(compiled, ctx))
    strategy = st.tuples(*parts).flatmap(st.permutations).map("".join)
    for pattern in view.patterns:
        strategy = strategy.filter(_facet_check("pattern", pattern))
    return _within_length(strategy, view)


_CHECKED_FORMATS = VALIDATED_FORMATS_BY_DRAFT[jsonschema_rs.Draft202012Validator]
# As many tries as a filtered format value gets before its draw is rejected.
_FORMAT_ATTEMPTS = 3


@st.composite
def _format_or_pattern(
    draw: st.DrawFn,
    formatted: SearchStrategy[JsonValue],
    admits: Callable[[JsonValue], bool],
    pattern_driven: SearchStrategy[JsonValue],
) -> JsonValue:
    """A format value when one meets every facet within a few tries, a pattern-driven one otherwise."""
    # A loose pattern admits most format values, a strict one nearly none; falling back rather than
    # splitting draws between the two keeps the dead side from rejecting its share of them.
    for _ in range(_FORMAT_ATTEMPTS):
        value = draw(formatted)
        if admits(value):
            return value
    return draw(pattern_driven)


def _string_check(formats: list[str], view: jsonschema_rs.canonical.StringView) -> Callable[[JsonValue], bool]:
    checks = [_facet_check("format", name) for name in formats]
    checks.extend(_facet_check("pattern", pattern) for pattern in view.patterns)
    within = _length_check(view)
    if within is not None:
        checks.append(within)
    return lambda value: all(check(value) for check in checks)


def _pattern_formatted(
    pattern: str, formats: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values drawn from one pattern and filtered by the remaining patterns and every format."""
    strategy = _pattern_driven(pattern, [other for other in view.patterns if other != pattern], view, ctx)
    for name in formats:
        strategy = strategy.filter(_facet_check("format", name))
    return strategy


def _formatted(
    name: str, others: list[str], view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[JsonValue]:
    """Values from the generator registered for `name`, narrowed to the facets around it."""
    strategy = _format_source(name, view, ctx)
    if strategy is None:
        return st.nothing()
    for other in others:
        strategy = strategy.filter(_facet_check("format", other))
    for pattern in view.patterns:
        # A format generator cannot be steered, so the pattern can only be filtered for.
        strategy = strategy.filter(_facet_check("pattern", pattern))
    return _within_length(strategy, view)


def _format_source(
    name: str, view: jsonschema_rs.canonical.StringView, ctx: StrategyContext
) -> SearchStrategy[str] | None:
    """The generator to draw `name` from, pointed at the length window where it can be; `None` admits nothing."""
    lengths = ctx.format_lengths.get(name)
    if lengths is None or (view.min_length is None and view.max_length is None):
        return ctx.formats[name]
    low = view.min_length or 0
    high = math.inf if view.max_length is None else view.max_length
    # Every value it reaches already lands inside, so the window has nothing left to say.
    if low <= lengths.shortest and lengths.longest <= high:
        return ctx.formats[name]
    # Pointing it somewhere is what settles the window, including whether anything fits at all.
    if lengths.within is not None:
        narrowed = lengths.within(low, high)
        if narrowed is None or low == high:
            return narrowed
        # More than one length is admitted, so the lengths it reaches on its own are worth drawing too.
        if low <= lengths.longest and high >= lengths.shortest:
            return st.one_of([ctx.formats[name], narrowed])
        return narrowed
    if low > lengths.longest or high < lengths.shortest:
        return None
    return ctx.formats[name]


# The validator's own engine judges the facet, so `\p{L}` patterns and format assertions filter
# exactly; a name without a checker behind it passes everything, like the validator itself.
@lru_cache(maxsize=512)
def _facet_check(keyword: str, value: str) -> Callable[[JsonValue], bool]:
    matcher = pattern_matcher(value) if keyword == "pattern" else None
    is_valid: Callable[[JsonValue], bool]
    if matcher is not None:
        # Shares the compiled pattern with every other check of it instead of compiling another validator.
        def matches(drawn: JsonValue) -> bool:
            return isinstance(drawn, str) and matcher(drawn)

        is_valid = matches
    else:
        is_valid = make_validator_for({"type": "string", keyword: value}).is_valid

    def check(drawn: JsonValue) -> bool:
        # A binary payload carries bytes rather than a JSON string, so the facet has no say over it.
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
        # A binary payload spells its bytes outside the string, so its byte count is the length.
        if isinstance(value, Binary):
            return low <= len(value.data) <= high
        return contains_binary(value) or low <= len(cast("str", value)) <= high

    return check


def _anything(ctx: StrategyContext) -> SearchStrategy[JsonValue]:
    return _anything_for(ctx.alphabet)


@lru_cache
def _anything_for(alphabet: Alphabet) -> SearchStrategy[JsonValue]:
    # Arbitrary JSON value; containers bounded to keep draws cheap. Assembling the recursive strategy
    # costs far more than every other lifter combined, and it depends only on the alphabet.
    text = _surrounding_whitespace_check(st.text(alphabet=alphabet.as_strategy()), alphabet)
    return st.recursive(
        st.none()
        | st.booleans()
        | st.integers()
        | st.floats(allow_nan=False, allow_infinity=False).map(lambda x: x or 0.0)
        | text,
        lambda children: st.lists(children, max_size=3) | st.dictionaries(text, children, max_size=3),
        max_leaves=5,
    )


def _text(ctx: StrategyContext, *, characters: SearchStrategy[str] | None = None, **kwargs: int) -> SearchStrategy[str]:
    strategy = st.text(alphabet=characters if characters is not None else ctx.alphabet.as_strategy(), **kwargs)
    return _surrounding_whitespace_check(strategy, ctx.alphabet)


def _surrounding_whitespace_check(strategy: SearchStrategy[str], alphabet: Alphabet) -> SearchStrategy[str]:
    """Reject an opening or closing whitespace character, close to the draw that produced it."""
    if alphabet.allow_surrounding_whitespace:
        return strategy
    return strategy.filter(lambda value: not has_surrounding_whitespace(value))


# What each JSON type name admits. `True == 1` in Python, but `true` is not a JSON number, and a
# `TypedGroupView` over `integer` comes from Draft 4, where a fractional spelling is not one either.
_TYPE_CHECKS: dict[str, Callable[[JsonValue], bool]] = {
    "null": lambda value: value is None,
    "boolean": lambda value: isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "string": lambda value: isinstance(value, str),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


def _bare_type(name: str, ctx: StrategyContext) -> SearchStrategy[JsonValue]:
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
